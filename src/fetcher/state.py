"""
SQLite state store for idempotent fetch.

Stores (scoped by account_id):
- uid_validity per mailbox (to detect server resets)
- last_processed_uid per (account_id, mailbox, uid_validity)
- message_hash -> gmail_message_id (legacy aggregate record)
- message_hash + destination_key -> gmail_message_id (per-destination delivery)
- uid -> gmail_message_id (optional, for quick lookup)
"""

from __future__ import annotations

import ctypes
import hashlib
import logging
import sqlite3
import sys
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

logger = logging.getLogger(__name__)

DEFAULT_ACCOUNT_ID = "default"

try:
    import fcntl
except ImportError:  # pragma: no cover - non-Unix
    fcntl = None  # type: ignore[assignment]

# --- Inter-process file locking -----------------------------------------------------
#
# Serializing the CLI (rejections clear) with fetching depends on a real OS lock, so
# there is no silent fallback: Unix uses flock, Windows uses LockFileEx (shared and
# exclusive, like flock), and any other platform raises instead of running unlocked.

_WIN_LOCKFILE_FAIL_IMMEDIATELY = 0x1
_WIN_LOCKFILE_EXCLUSIVE_LOCK = 0x2


def _locking_backend() -> str | None:
    if fcntl is not None:
        return "fcntl"
    if sys.platform == "win32":
        return "windows"
    return None


class _WinOverlapped(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("Offset", ctypes.c_uint32),
        ("OffsetHigh", ctypes.c_uint32),
        ("hEvent", ctypes.c_void_p),
    ]


_win_kernel32_cache: Any = None


def _win_kernel32() -> Any:  # pragma: no cover - Windows only
    global _win_kernel32_cache
    if _win_kernel32_cache is None:
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.LockFileEx.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(_WinOverlapped),
        ]
        k32.LockFileEx.restype = wintypes.BOOL
        k32.UnlockFileEx.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(_WinOverlapped),
        ]
        k32.UnlockFileEx.restype = wintypes.BOOL
        _win_kernel32_cache = k32
    return _win_kernel32_cache


def _win_osfhandle(fd: int) -> int:  # pragma: no cover - Windows only
    import msvcrt

    return msvcrt.get_osfhandle(fd)


def _win_lock(fh: Any, exclusive: bool) -> None:
    """Blocking LockFileEx on byte 0 of the lock file (shared unless exclusive)."""
    flags = _WIN_LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0
    handle = _win_osfhandle(fh.fileno())
    overlapped = _WinOverlapped()
    if not _win_kernel32().LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(overlapped)):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]


def _win_unlock(fh: Any) -> None:
    handle = _win_osfhandle(fh.fileno())
    overlapped = _WinOverlapped()
    if not _win_kernel32().UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlapped)):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]


@contextmanager
def _flock_file(lock_path: Path, *, exclusive: bool) -> Iterator[None]:
    """
    Hold an OS advisory file lock across processes (shared or exclusive).

    Raises RuntimeError when the platform has no supported lock. Proceeding without
    one would let a CLI clear and a fetch overwrite each other's watermark.
    """
    backend = _locking_backend()
    if backend is None:
        raise RuntimeError(
            "Inter-process file locking is not available on this platform "
            f"({sys.platform}); refusing to run without it so state.db watermarks "
            "and rejection records cannot be corrupted by concurrent processes."
        )
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as fh:
        if backend == "fcntl":
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        else:
            _win_lock(fh, exclusive)
        try:
            yield
        finally:
            if backend == "fcntl":
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            else:
                _win_unlock(fh)


@contextmanager
def _schema_lock(db_path: Path) -> Iterator[None]:
    """Exclusive lock for schema create/migrate (SQLite DDL cannot hold a write txn)."""
    with _flock_file(Path(str(db_path) + ".schema.lock"), exclusive=True):
        yield


class _InProcessRWLock:
    """Writer-preferring reader/writer lock for threads in one process."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    @contextmanager
    def shared(self) -> Iterator[None]:
        with self._cond:
            while self._writer or self._waiting_writers > 0:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1
                if self._waiting_writers == 0 and not self._writer:
                    self._cond.notify_all()
        try:
            yield
        finally:
            with self._cond:
                self._writer = False
                self._cond.notify_all()


_proc_locks_guard = threading.Lock()
_db_rw_locks: dict[Path, _InProcessRWLock] = {}
_acct_thread_locks: dict[tuple[Path, str], threading.Lock] = {}
_held_processing_locks = threading.local()


def _get_db_rw_lock(db_key: Path) -> _InProcessRWLock:
    with _proc_locks_guard:
        lock = _db_rw_locks.get(db_key)
        if lock is None:
            lock = _InProcessRWLock()
            _db_rw_locks[db_key] = lock
        return lock


def _get_acct_thread_lock(db_key: Path, account_id: str) -> threading.Lock:
    key = (db_key, account_id)
    with _proc_locks_guard:
        lock = _acct_thread_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _acct_thread_locks[key] = lock
        return lock


class StateStore:
    """Thread-safe SQLite state for UID tracking and hash-based deduplication."""

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        self._conn: Optional[sqlite3.Connection] = None

    @contextmanager
    def processing_lock(self, account_id: str | None = None) -> Iterator[None]:
        """
        Serialize mailbox processing and rejection clearing across threads and processes.

        - When ``account_id`` is given (fetching one account, or clearing one account),
          acquires a shared DB-level lock plus an exclusive per-account lock, so
          distinct IMAP accounts can still fetch in parallel.
        - When ``account_id`` is ``None`` (``clear_rejections`` across all accounts),
          acquires the DB-level lock exclusively so no account is mid-fetch while
          watermarks are rewound.
        """
        db_key = self._path.resolve()
        held_all: set[Path] = getattr(_held_processing_locks, "held_all", None)  # type: ignore[assignment]
        if held_all is None:
            held_all = set()
            _held_processing_locks.held_all = held_all
        held_accts: set[tuple[Path, str]] = getattr(  # type: ignore[assignment]
            _held_processing_locks, "held_accts", None
        )
        if held_accts is None:
            held_accts = set()
            _held_processing_locks.held_accts = held_accts

        if db_key in held_all:
            yield
            return
        if account_id is not None and (db_key, account_id) in held_accts:
            yield
            return
        if any(p == db_key for p, _ in held_accts):
            raise RuntimeError(
                "Cannot nest a different or all-accounts processing_lock while holding "
                "a per-account processing_lock on the same thread"
            )

        all_lock_path = Path(f"{db_key}.processing.lock")
        rw_lock = _get_db_rw_lock(db_key)

        with ExitStack() as stack:
            if account_id is None:
                stack.enter_context(rw_lock.exclusive())
                stack.enter_context(_flock_file(all_lock_path, exclusive=True))
                held_all.add(db_key)
                try:
                    yield
                finally:
                    held_all.discard(db_key)
            else:
                acct_digest = hashlib.sha256(account_id.encode("utf-8")).hexdigest()[:16]
                acct_lock_path = Path(f"{db_key}.account.{acct_digest}.lock")
                stack.enter_context(rw_lock.shared())
                stack.enter_context(_flock_file(all_lock_path, exclusive=False))
                stack.enter_context(_get_acct_thread_lock(db_key, account_id))
                stack.enter_context(_flock_file(acct_lock_path, exclusive=True))
                held_accts.add((db_key, account_id))
                try:
                    yield
                finally:
                    held_accts.discard((db_key, account_id))

    def connect(self) -> None:
        if self._conn is not None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._path), timeout=30)
        # Serialize pragma + schema setup: concurrent connects can otherwise race on
        # journal_mode/CREATE before either holds a schema lock.
        with _schema_lock(self._path):
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA busy_timeout = 30000")
            self._conn.commit()
            self._create_tables()
    def _table_columns(self, table: str) -> set[str]:
        assert self._conn is not None
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r[1]) for r in rows}

    def _needs_account_id_migration(self) -> bool:
        assert self._conn is not None
        tables = self._list_tables()
        if "uid_state" not in tables:
            return False
        return "account_id" not in self._table_columns("uid_state")
    def _list_tables(self) -> set[str]:
        assert self._conn is not None
        return {
            str(r[0])
            for r in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

    def _migrate_add_account_id(self) -> None:
        """Rebuild tables to include account_id; existing rows become account_id='default'.

        Caller must hold the schema file lock, recheck that migration is still
        needed, and keep an open write transaction (BEGIN IMMEDIATE) so a mid-
        rebuild failure can roll back — including DROP of uid_state_new etc.
        Avoids executescript() (it auto-COMMITs before running).
        """
        assert self._conn is not None
        logger.info("Migrating state.db to add account_id column (default=%r)", DEFAULT_ACCOUNT_ID)
        stmts = [
            """
            CREATE TABLE uid_state_new (
                account_id TEXT NOT NULL,
                mailbox TEXT NOT NULL,
                uid_validity INTEGER NOT NULL,
                last_processed_uid INTEGER NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                PRIMARY KEY (account_id, mailbox, uid_validity)
            )
            """,
            f"""
            INSERT INTO uid_state_new (account_id, mailbox, uid_validity, last_processed_uid, updated_at)
            SELECT '{DEFAULT_ACCOUNT_ID}', mailbox, uid_validity, last_processed_uid, updated_at
            FROM uid_state
            """,
            """
            CREATE TABLE message_hashes_new (
                account_id TEXT NOT NULL,
                message_hash TEXT NOT NULL,
                gmail_message_id TEXT,
                uid_validity INTEGER NOT NULL,
                mailbox TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                PRIMARY KEY (account_id, message_hash)
            )
            """,
            f"""
            INSERT INTO message_hashes_new (account_id, message_hash, gmail_message_id, uid_validity, mailbox, created_at)
            SELECT '{DEFAULT_ACCOUNT_ID}', message_hash, gmail_message_id, uid_validity, mailbox, created_at
            FROM message_hashes
            """,
            """
            CREATE TABLE uid_to_gmail_new (
                account_id TEXT NOT NULL,
                mailbox TEXT NOT NULL,
                uid_validity INTEGER NOT NULL,
                uid INTEGER NOT NULL,
                gmail_message_id TEXT NOT NULL,
                message_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                PRIMARY KEY (account_id, mailbox, uid_validity, uid),
                FOREIGN KEY (account_id, message_hash)
                    REFERENCES message_hashes_new(account_id, message_hash)
            )
            """,
            f"""
            INSERT INTO uid_to_gmail_new (
                account_id, mailbox, uid_validity, uid, gmail_message_id, message_hash, created_at
            )
            SELECT '{DEFAULT_ACCOUNT_ID}', mailbox, uid_validity, uid, gmail_message_id, message_hash, created_at
            FROM uid_to_gmail
            """,
            "DROP TABLE uid_to_gmail",
            "DROP TABLE message_hashes",
            "DROP TABLE uid_state",
            "ALTER TABLE uid_state_new RENAME TO uid_state",
            "ALTER TABLE message_hashes_new RENAME TO message_hashes",
            "ALTER TABLE uid_to_gmail_new RENAME TO uid_to_gmail",
            "CREATE INDEX IF NOT EXISTS idx_uid_to_gmail_hash ON uid_to_gmail(message_hash)",
        ]
        for sql in stmts:
            self._conn.execute(sql)

    def _create_fresh_schema(self) -> None:
        """Create modern schema tables (IF NOT EXISTS for defense in depth)."""
        assert self._conn is not None
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS uid_state (
                account_id TEXT NOT NULL,
                mailbox TEXT NOT NULL,
                uid_validity INTEGER NOT NULL,
                last_processed_uid INTEGER NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                PRIMARY KEY (account_id, mailbox, uid_validity)
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS message_hashes (
                account_id TEXT NOT NULL,
                message_hash TEXT NOT NULL,
                gmail_message_id TEXT,
                uid_validity INTEGER NOT NULL,
                mailbox TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                PRIMARY KEY (account_id, message_hash)
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS uid_to_gmail (
                account_id TEXT NOT NULL,
                mailbox TEXT NOT NULL,
                uid_validity INTEGER NOT NULL,
                uid INTEGER NOT NULL,
                gmail_message_id TEXT NOT NULL,
                message_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                PRIMARY KEY (account_id, mailbox, uid_validity, uid),
                FOREIGN KEY (account_id, message_hash)
                    REFERENCES message_hashes(account_id, message_hash)
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_uid_to_gmail_hash ON uid_to_gmail(message_hash)"
        )
        self._ensure_hash_deliveries_table()

    def _ensure_hash_deliveries_table(self) -> None:
        """Per-(hash, destination) delivery records; additive for existing DBs."""
        assert self._conn is not None
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS hash_deliveries (
                account_id TEXT NOT NULL,
                message_hash TEXT NOT NULL,
                destination_key TEXT NOT NULL,
                gmail_message_id TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                PRIMARY KEY (account_id, message_hash, destination_key)
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_hash_deliveries_hash "
            "ON hash_deliveries(account_id, message_hash)"
        )

    def _ensure_rejected_messages_table(self) -> None:
        """
        Permanent Gmail rejections left on the ISP (no usable failed folder).

        Additive: CREATE IF NOT EXISTS, so older DBs upgrade in place and a rollback
        to a release without this table keeps working (it simply ignores it).
        """
        assert self._conn is not None
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rejected_messages (
                account_id TEXT NOT NULL,
                mailbox TEXT NOT NULL,
                uid_validity INTEGER NOT NULL,
                uid INTEGER NOT NULL,
                message_hash TEXT,
                reason TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                PRIMARY KEY (account_id, mailbox, uid_validity, uid)
            )
            """
        )

    def _create_tables(self) -> None:
        """Inspect schema and create/migrate. Caller must hold `_schema_lock`.

        Recheck after the lock is acquired so concurrent workers do not both create
        or migrate. The file lock serializes schema work across processes; the open
        BEGIN IMMEDIATE transaction lets a failed account_id rebuild roll back
        completely (no leftover uid_state_new).
        """
        assert self._conn is not None
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            tables = self._list_tables()
            needs_fresh = "uid_state" not in tables
            needs_migrate = (not needs_fresh) and self._needs_account_id_migration()
            if needs_fresh:
                # Fresh create: commit inspection txn, then create tables.
                self._conn.commit()
                self._create_fresh_schema()
                self._conn.commit()
            elif needs_migrate:
                # Recheck: another worker may have migrated while we waited for the lock.
                if self._needs_account_id_migration():
                    # Keep BEGIN IMMEDIATE open through the rebuild; commit only on success.
                    self._migrate_add_account_id()
                    self._conn.commit()
                else:
                    self._conn.commit()
            else:
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_uid_to_gmail_hash "
                    "ON uid_to_gmail(message_hash)"
                )
                self._conn.commit()
            # Always ensure additive tables exist (fresh or upgraded DB).
            self._ensure_hash_deliveries_table()
            self._ensure_rejected_messages_table()
            self._conn.commit()
        except Exception:
            try:
                self._conn.rollback()
            except sqlite3.Error:
                pass
            raise

    def close(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    def get_last_processed_uid(
        self,
        mailbox: str,
        uid_validity: int,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> Optional[int]:
        """Return last processed UID for this account/mailbox/UIDVALIDITY, or None."""
        self.connect()
        assert self._conn is not None
        row = self._conn.execute(
            """
            SELECT last_processed_uid FROM uid_state
            WHERE account_id = ? AND mailbox = ? AND uid_validity = ?
            """,
            (account_id, mailbox, uid_validity),
        ).fetchone()
        return int(row[0]) if row else None

    def set_last_processed_uid(
        self,
        mailbox: str,
        uid_validity: int,
        uid: int,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> None:
        """Update last processed UID (call after successful Gmail import and ISP delete)."""
        self.connect()
        assert self._conn is not None
        self._conn.execute(
            """
            INSERT INTO uid_state (account_id, mailbox, uid_validity, last_processed_uid, updated_at)
            VALUES (?, ?, ?, ?, datetime('now', 'localtime'))
            ON CONFLICT (account_id, mailbox, uid_validity) DO UPDATE SET
                last_processed_uid = excluded.last_processed_uid,
                updated_at = datetime('now', 'localtime')
            """,
            (account_id, mailbox, uid_validity, uid),
        )
        self._conn.commit()

    def seen_hash(
        self,
        message_hash: str,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> bool:
        """Return True if we have a legacy aggregate hash record for this account."""
        self.connect()
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT 1 FROM message_hashes WHERE account_id = ? AND message_hash = ?",
            (account_id, message_hash),
        ).fetchone()
        return row is not None

    def has_delivered_hash_to(
        self,
        message_hash: str,
        destination_key: str,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> bool:
        """True if this source hash was successfully delivered to this Gmail destination."""
        return self.has_delivered_hash_to_any(
            message_hash, [destination_key], account_id=account_id
        )

    def has_delivered_hash_to_any(
        self,
        message_hash: str,
        destination_keys: list[str] | set[str],
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> bool:
        """True if any alias identity already has a delivery record for this hash."""
        return self.get_delivered_gmail_id(
            message_hash, destination_keys, account_id=account_id
        ) is not None

    def get_delivered_gmail_id(
        self,
        message_hash: str,
        destination_keys: list[str] | set[str],
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> str | None:
        """
        Return a stored Gmail message ID for this hash at any alias, if known.

        Prefers a real Gmail ID over the placeholder 'already-present', then the
        most recently written row among aliases for this mailbox.
        """
        keys = [str(k).strip() for k in destination_keys if str(k).strip()]
        if not keys:
            return None
        self.connect()
        assert self._conn is not None
        placeholders = ",".join("?" * len(keys))
        row = self._conn.execute(
            f"""
            SELECT gmail_message_id FROM hash_deliveries
            WHERE account_id = ? AND message_hash = ? AND destination_key IN ({placeholders})
            ORDER BY
                CASE WHEN gmail_message_id = 'already-present' THEN 1 ELSE 0 END,
                datetime(created_at) DESC
            LIMIT 1
            """,
            (account_id, message_hash, *keys),
        ).fetchone()
        if row is None:
            return None
        return str(row[0]) if row[0] is not None else None

    def record_hash_delivery(
        self,
        message_hash: str,
        destination_key: str,
        gmail_message_id: str,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> None:
        """Persist successful (or already-present) delivery of a hash to one destination."""
        self.record_hash_delivery_aliases(
            message_hash, [destination_key], gmail_message_id, account_id=account_id
        )

    def record_hash_delivery_aliases(
        self,
        message_hash: str,
        destination_keys: list[str] | set[str],
        gmail_message_id: str,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> None:
        """Persist delivery under every identity alias for one Gmail mailbox."""
        keys = [str(k).strip() for k in destination_keys if str(k).strip()]
        if not keys:
            return
        self.connect()
        assert self._conn is not None
        for destination_key in keys:
            # Never downgrade a real Gmail ID to the "already-present" placeholder.
            # Only refresh created_at when the stored ID is accepted/updated so
            # get_delivered_gmail_id's "most recent real ID" ordering stays meaningful.
            self._conn.execute(
                """
                INSERT INTO hash_deliveries
                    (account_id, message_hash, destination_key, gmail_message_id, created_at)
                VALUES (?, ?, ?, ?, datetime('now', 'localtime'))
                ON CONFLICT (account_id, message_hash, destination_key) DO UPDATE SET
                    gmail_message_id = CASE
                        WHEN excluded.gmail_message_id = 'already-present'
                             AND hash_deliveries.gmail_message_id IS NOT NULL
                             AND hash_deliveries.gmail_message_id != 'already-present'
                        THEN hash_deliveries.gmail_message_id
                        ELSE excluded.gmail_message_id
                    END,
                    created_at = CASE
                        WHEN excluded.gmail_message_id = 'already-present'
                             AND hash_deliveries.gmail_message_id IS NOT NULL
                             AND hash_deliveries.gmail_message_id != 'already-present'
                        THEN hash_deliveries.created_at
                        ELSE excluded.created_at
                    END
                """,
                (account_id, message_hash, destination_key, gmail_message_id),
            )
        self._conn.commit()

    def clear_hash_deliveries_for_destinations(self, destination_keys: list[str] | set[str]) -> int:
        """
        Remove delivery history for the given Gmail destination identities.

        Used when a Gmail account/token is removed or replaced so a reused token
        filename cannot inherit the previous account's skip history.
        """
        keys = [str(k).strip() for k in destination_keys if str(k).strip()]
        if not keys:
            return 0
        self.connect()
        assert self._conn is not None
        placeholders = ",".join("?" * len(keys))
        cur = self._conn.execute(
            f"DELETE FROM hash_deliveries WHERE destination_key IN ({placeholders})",
            keys,
        )
        self._conn.commit()
        return int(cur.rowcount or 0)

    def record_import(
        self,
        message_hash: str,
        gmail_message_id: str,
        mailbox: str,
        uid_validity: int,
        uid: int,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> None:
        """Record a successful import: hash -> Gmail ID and UID -> Gmail ID."""
        self.connect()
        assert self._conn is not None
        self._conn.execute(
            """
            INSERT OR IGNORE INTO message_hashes
                (account_id, message_hash, gmail_message_id, uid_validity, mailbox, created_at)
            VALUES (?, ?, ?, ?, ?, datetime('now', 'localtime'))
            """,
            (account_id, message_hash, gmail_message_id, uid_validity, mailbox),
        )
        self._conn.execute(
            """
            INSERT OR REPLACE INTO uid_to_gmail
                (account_id, mailbox, uid_validity, uid, gmail_message_id, message_hash, created_at)
            VALUES (?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
            """,
            (account_id, mailbox, uid_validity, uid, gmail_message_id, message_hash),
        )
        self._conn.commit()

    def get_last_fetch_time(
        self,
        mailbox: str,
        uid_validity: int,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> Optional[str]:
        """Return last updated_at for this account/mailbox/uid_validity (for UI)."""
        self.connect()
        assert self._conn is not None
        row = self._conn.execute(
            """
            SELECT updated_at FROM uid_state
            WHERE account_id = ? AND mailbox = ? AND uid_validity = ?
            """,
            (account_id, mailbox, uid_validity),
        ).fetchone()
        return row[0] if row else None

    def record_rejection(
        self,
        mailbox: str,
        uid_validity: int,
        uid: int,
        *,
        message_hash: str | None = None,
        reason: str | None = None,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> None:
        """Remember a permanently rejected UID so later runs skip it (message stays on ISP)."""
        self.connect()
        assert self._conn is not None
        self._conn.execute(
            """
            INSERT OR REPLACE INTO rejected_messages
                (account_id, mailbox, uid_validity, uid, message_hash, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
            """,
            (account_id, mailbox, uid_validity, uid, message_hash, reason),
        )
        self._conn.commit()

    def rejected_uids(
        self,
        mailbox: str,
        uid_validity: int,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> set[int]:
        """UIDs previously recorded as permanently rejected for this mailbox/UIDVALIDITY."""
        self.connect()
        assert self._conn is not None
        rows = self._conn.execute(
            """
            SELECT uid FROM rejected_messages
            WHERE account_id = ? AND mailbox = ? AND uid_validity = ?
            """,
            (account_id, mailbox, uid_validity),
        ).fetchall()
        return {int(r[0]) for r in rows}

    def count_rejections(self, account_id: str | None = None) -> int:
        """Number of persisted rejections (optionally for one account)."""
        self.connect()
        assert self._conn is not None
        if account_id is None:
            row = self._conn.execute("SELECT COUNT(*) FROM rejected_messages").fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM rejected_messages WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        return int(row[0]) if row else 0

    def list_rejections(
        self,
        account_id: str | None = None,
        mailbox: str | None = None,
    ) -> list[dict[str, object]]:
        """Persisted rejections, oldest-UID first, optionally filtered."""
        self.connect()
        assert self._conn is not None
        clauses, params = self._rejection_filter(account_id, mailbox, None, None)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"""
            SELECT account_id, mailbox, uid_validity, uid, message_hash, reason, created_at
            FROM rejected_messages {where}
            ORDER BY account_id, mailbox, uid_validity, uid
            """,
            params,
        ).fetchall()
        return [
            {
                "account_id": r[0],
                "mailbox": r[1],
                "uid_validity": r[2],
                "uid": r[3],
                "message_hash": r[4],
                "reason": r[5],
                "created_at": r[6],
            }
            for r in rows
        ]

    @staticmethod
    def _rejection_filter(
        account_id: str | None,
        mailbox: str | None,
        uid: int | None,
        uid_validity: int | None,
    ) -> tuple[list[str], list[object]]:
        clauses: list[str] = []
        params: list[object] = []
        if account_id is not None:
            clauses.append("account_id = ?")
            params.append(account_id)
        if mailbox is not None:
            clauses.append("mailbox = ?")
            params.append(mailbox)
        if uid is not None:
            clauses.append("uid = ?")
            params.append(uid)
        if uid_validity is not None:
            clauses.append("uid_validity = ?")
            params.append(uid_validity)
        return clauses, params

    def clear_rejections(
        self,
        *,
        account_id: str | None = None,
        mailbox: str | None = None,
        uid: int | None = None,
        uid_validity: int | None = None,
        rewind_watermark: bool = True,
    ) -> int:
        """
        Forget matching persisted rejections so the next fetch retries them.

        With rewind_watermark (default), each affected account/mailbox/UIDVALIDITY
        watermark is moved back to just below its lowest cleared UID. Messages
        already imported after that point are re-checked and deduplicated by
        hash and Message-ID, so they are not imported twice.
        Returns the number of rejection rows removed.
        """
        self.connect()
        assert self._conn is not None
        clauses, params = self._rejection_filter(account_id, mailbox, uid, uid_validity)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.processing_lock(account_id):
            if not self._conn.in_transaction:
                self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    f"""
                    SELECT account_id, mailbox, uid_validity, MIN(uid), COUNT(*)
                    FROM rejected_messages {where}
                    GROUP BY account_id, mailbox, uid_validity
                    """,
                    params,
                ).fetchall()
                if not rows:
                    self._conn.commit()
                    return 0
                removed = 0
                for acct, mb, uv, min_uid, count in rows:
                    if rewind_watermark:
                        state_row = self._conn.execute(
                            """
                            SELECT last_processed_uid FROM uid_state
                            WHERE account_id = ? AND mailbox = ? AND uid_validity = ?
                            """,
                            (acct, mb, uv),
                        ).fetchone()
                        if state_row is not None and int(state_row[0]) >= int(min_uid):
                            self._conn.execute(
                                """
                                UPDATE uid_state
                                SET last_processed_uid = ?, updated_at = datetime('now', 'localtime')
                                WHERE account_id = ? AND mailbox = ? AND uid_validity = ?
                                """,
                                (max(0, int(min_uid) - 1), acct, mb, uv),
                            )
                    removed += int(count)
                cur = self._conn.execute(f"DELETE FROM rejected_messages {where}", params)
                self._conn.commit()
                return int(cur.rowcount or removed)
            except Exception:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def undo_rejection_streak(
        self,
        mailbox: str,
        uid_validity: int,
        uids: list[int],
        restore_to: int,
        *,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> int:
        """
        Undo a run of skip-mode rejections: delete their records and restore the
        watermark in ONE transaction.

        Deleting the records without lowering the watermark (or the reverse, in
        separate commits) could leave messages below the watermark with no
        rejection record, so neither incremental fetching nor ``clear_rejections``
        would retry them. On any error the whole change is rolled back.
        Returns the number of rejection rows removed.
        """
        self.connect()
        assert self._conn is not None
        try:
            removed = 0
            for uid in uids:
                cur = self._conn.execute(
                    """
                    DELETE FROM rejected_messages
                    WHERE account_id = ? AND mailbox = ? AND uid_validity = ? AND uid = ?
                    """,
                    (account_id, mailbox, uid_validity, int(uid)),
                )
                removed += int(cur.rowcount or 0)
            self._conn.execute(
                """
                INSERT INTO uid_state
                    (account_id, mailbox, uid_validity, last_processed_uid, updated_at)
                VALUES (?, ?, ?, ?, datetime('now', 'localtime'))
                ON CONFLICT (account_id, mailbox, uid_validity) DO UPDATE SET
                    last_processed_uid = excluded.last_processed_uid,
                    updated_at = datetime('now', 'localtime')
                """,
                (account_id, mailbox, uid_validity, int(restore_to)),
            )
            self._conn.commit()
            return removed
        except Exception:
            self._conn.rollback()
            raise

    def get_last_fetch_time_any(
        self,
        mailbox: str,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> Optional[tuple[str, int]]:
        """Return (updated_at, uid_validity) for the most recent row for this account/mailbox."""
        self.connect()
        assert self._conn is not None
        row = self._conn.execute(
            """
            SELECT updated_at, uid_validity FROM uid_state
            WHERE account_id = ? AND mailbox = ?
            ORDER BY updated_at DESC LIMIT 1
            """,
            (account_id, mailbox),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def get_all_last_fetch_times(self) -> list[dict[str, object]]:
        """Return latest fetch row per account_id for status UI."""
        self.connect()
        assert self._conn is not None
        rows = self._conn.execute(
            """
            SELECT account_id, mailbox, updated_at, uid_validity
            FROM uid_state
            ORDER BY updated_at DESC
            """
        ).fetchall()
        seen: set[str] = set()
        out: list[dict[str, object]] = []
        for account_id, mailbox, updated_at, uid_validity in rows:
            if account_id in seen:
                continue
            seen.add(str(account_id))
            out.append(
                {
                    "account_id": account_id,
                    "mailbox": mailbox,
                    "last_fetch_time": updated_at,
                    "uid_validity": uid_validity,
                }
            )
        return out

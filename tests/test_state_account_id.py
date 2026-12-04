"""Tests for StateStore account_id schema and migration."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from fetcher.state import DEFAULT_ACCOUNT_ID, StateStore


def _write_legacy_schema(db: Path) -> None:
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE uid_state (
            mailbox TEXT NOT NULL,
            uid_validity INTEGER NOT NULL,
            last_processed_uid INTEGER NOT NULL,
            updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            PRIMARY KEY (mailbox, uid_validity)
        );
        CREATE TABLE message_hashes (
            message_hash TEXT NOT NULL PRIMARY KEY,
            gmail_message_id TEXT,
            uid_validity INTEGER NOT NULL,
            mailbox TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE uid_to_gmail (
            mailbox TEXT NOT NULL,
            uid_validity INTEGER NOT NULL,
            uid INTEGER NOT NULL,
            gmail_message_id TEXT NOT NULL,
            message_hash TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            PRIMARY KEY (mailbox, uid_validity, uid),
            FOREIGN KEY (message_hash) REFERENCES message_hashes(message_hash)
        );
        INSERT INTO uid_state (mailbox, uid_validity, last_processed_uid)
        VALUES ('INBOX', 42, 99);
        INSERT INTO message_hashes (message_hash, gmail_message_id, uid_validity, mailbox)
        VALUES ('abc', 'g1', 42, 'INBOX');
        INSERT INTO uid_to_gmail (mailbox, uid_validity, uid, gmail_message_id, message_hash)
        VALUES ('INBOX', 42, 99, 'g1', 'abc');
        """
    )
    conn.commit()
    conn.close()


def test_fresh_db_has_account_id(tmp_path: Path):
    db = tmp_path / "state.db"
    store = StateStore(db)
    store.connect()
    store.set_last_processed_uid("INBOX", 1, 10, account_id="isp1")
    assert store.get_last_processed_uid("INBOX", 1, account_id="isp1") == 10
    assert store.get_last_processed_uid("INBOX", 1, account_id="isp2") is None
    store.record_import("hash1", "gid", "INBOX", 1, 10, account_id="isp1")
    assert store.seen_hash("hash1", account_id="isp1") is True
    assert store.seen_hash("hash1", account_id="isp2") is False
    store.record_hash_delivery("hash1", "token.json", "gid", account_id="isp1")
    assert store.has_delivered_hash_to("hash1", "token.json", account_id="isp1")
    assert not store.has_delivered_hash_to("hash1", "token2.json", account_id="isp1")
    assert "hash_deliveries" in store._list_tables()
    store.close()


def test_concurrent_connect_creates_schema_once(tmp_path: Path):
    """Two connections must not race on CREATE TABLE uid_state."""
    db = tmp_path / "concurrent.db"
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            store = StateStore(db)
            store.connect()
            store.set_last_processed_uid("INBOX", 1, 1, account_id="a")
            store.close()
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors, errors
    store = StateStore(db)
    store.connect()
    assert "account_id" in store._table_columns("uid_state")
    store.close()


def test_migrate_legacy_schema(tmp_path: Path):
    db = tmp_path / "legacy.db"
    _write_legacy_schema(db)

    store = StateStore(db)
    store.connect()
    assert store.get_last_processed_uid("INBOX", 42, account_id=DEFAULT_ACCOUNT_ID) == 99
    assert store.seen_hash("abc", account_id=DEFAULT_ACCOUNT_ID) is True
    # New account_id namespace is separate
    assert store.seen_hash("abc", account_id="other") is False
    store.close()


def test_failed_migration_rolls_back_uid_state_new(tmp_path: Path):
    """Mid-rebuild failure must not leave uid_state_new for the next connect."""
    db = tmp_path / "legacy_fail.db"
    _write_legacy_schema(db)

    def failing_migrate(self: StateStore) -> None:
        assert self._conn is not None
        # Create the first *_new table, then fail — previously this survived rollback
        # because the migration txn had already been committed.
        self._conn.execute(
            """
            CREATE TABLE uid_state_new (
                account_id TEXT NOT NULL,
                mailbox TEXT NOT NULL,
                uid_validity INTEGER NOT NULL,
                last_processed_uid INTEGER NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                PRIMARY KEY (account_id, mailbox, uid_validity)
            )
            """
        )
        raise sqlite3.OperationalError("simulated migration failure")

    store = StateStore(db)
    with patch.object(StateStore, "_migrate_add_account_id", failing_migrate):
        with pytest.raises(sqlite3.OperationalError, match="simulated migration failure"):
            store.connect()
    store.close()

    # Leftover *_new tables would make the next migration fail.
    probe = sqlite3.connect(str(db))
    tables = {
        r[0]
        for r in probe.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    probe.close()
    assert "uid_state_new" not in tables
    assert "message_hashes_new" not in tables
    assert "uid_to_gmail_new" not in tables
    assert "uid_state" in tables  # legacy table still present

    # Retry migration successfully.
    store2 = StateStore(db)
    store2.connect()
    assert store2.get_last_processed_uid("INBOX", 42, account_id=DEFAULT_ACCOUNT_ID) == 99
    assert "account_id" in store2._table_columns("uid_state")
    store2.close()


def test_get_delivered_gmail_id_prefers_real_over_already_present(tmp_path: Path):
    db = tmp_path / "state.db"
    store = StateStore(db)
    store.connect()
    assert store._conn is not None
    store._conn.execute(
        """
        INSERT INTO hash_deliveries
            (account_id, message_hash, destination_key, gmail_message_id, created_at)
        VALUES
            ('isp1', 'h1', 'gmail:a@example.com', 'already-present', '2024-01-02 12:00:00'),
            ('isp1', 'h1', 'oauth:fp', 'gid-real', '2024-01-01 12:00:00')
        """
    )
    store._conn.commit()
    assert (
        store.get_delivered_gmail_id(
            "h1",
            ["gmail:a@example.com", "oauth:fp"],
            account_id="isp1",
        )
        == "gid-real"
    )
    store.close()


def test_get_delivered_gmail_id_prefers_most_recent_real_id(tmp_path: Path):
    db = tmp_path / "state.db"
    store = StateStore(db)
    store.connect()
    assert store._conn is not None
    store._conn.execute(
        """
        INSERT INTO hash_deliveries
            (account_id, message_hash, destination_key, gmail_message_id, created_at)
        VALUES
            ('isp1', 'h1', 'gmail:a@example.com', 'gid-old', '2024-01-01 12:00:00'),
            ('isp1', 'h1', 'oauth:fp', 'gid-new', '2024-01-02 12:00:00')
        """
    )
    store._conn.commit()
    assert (
        store.get_delivered_gmail_id(
            "h1",
            ["gmail:a@example.com", "oauth:fp"],
            account_id="isp1",
        )
        == "gid-new"
    )
    store.close()


def test_record_hash_delivery_aliases_bumps_created_at(tmp_path: Path):
    db = tmp_path / "state.db"
    store = StateStore(db)
    store.record_hash_delivery("h1", "gmail:a@example.com", "gid-old", account_id="isp1")
    store.connect()
    assert store._conn is not None
    store._conn.execute(
        """
        UPDATE hash_deliveries
        SET created_at = '2024-01-01 12:00:00'
        WHERE account_id = 'isp1' AND message_hash = 'h1'
        """
    )
    store._conn.commit()
    store.record_hash_delivery("h1", "gmail:a@example.com", "gid-new", account_id="isp1")
    row = store._conn.execute(
        """
        SELECT gmail_message_id, created_at FROM hash_deliveries
        WHERE account_id = 'isp1' AND message_hash = 'h1'
          AND destination_key = 'gmail:a@example.com'
        """
    ).fetchone()
    assert row is not None
    assert row[0] == "gid-new"
    assert row[1] != "2024-01-01 12:00:00"
    store.close()


def test_record_hash_delivery_does_not_downgrade_real_id_to_already_present(
    tmp_path: Path,
):
    """Placeholder upserts must not erase a stored real Gmail ID (or its timestamp)."""
    db = tmp_path / "state.db"
    store = StateStore(db)
    store.record_hash_delivery_aliases(
        "h1",
        ["gmail:a@example.com", "oauth:fp"],
        "gid-real",
        account_id="isp1",
    )
    store.connect()
    assert store._conn is not None
    store._conn.execute(
        """
        UPDATE hash_deliveries
        SET created_at = '2024-01-01 12:00:00'
        WHERE account_id = 'isp1' AND message_hash = 'h1'
        """
    )
    store._conn.commit()
    store.record_hash_delivery_aliases(
        "h1",
        ["gmail:a@example.com", "oauth:fp"],
        "already-present",
        account_id="isp1",
    )
    assert (
        store.get_delivered_gmail_id(
            "h1",
            ["gmail:a@example.com", "oauth:fp"],
            account_id="isp1",
        )
        == "gid-real"
    )
    rows = store._conn.execute(
        """
        SELECT gmail_message_id, created_at FROM hash_deliveries
        WHERE account_id = 'isp1' AND message_hash = 'h1'
        ORDER BY destination_key
        """
    ).fetchall()
    assert rows == [
        ("gid-real", "2024-01-01 12:00:00"),
        ("gid-real", "2024-01-01 12:00:00"),
    ]
    store.close()


# --- 1.5.0: persisted permanent rejections ---


def _table_names(db: Path) -> set[str]:
    probe = sqlite3.connect(str(db))
    try:
        return {
            r[0]
            for r in probe.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        probe.close()


def test_fresh_db_creates_rejected_messages_table(tmp_path: Path):
    db = tmp_path / "fresh.db"
    store = StateStore(db)
    store.connect()
    assert "rejected_messages" in store._list_tables()
    store.close()


def test_legacy_db_gains_rejected_messages_and_keeps_watermark(tmp_path: Path):
    db = tmp_path / "legacy_rej.db"
    _write_legacy_schema(db)
    assert "rejected_messages" not in _table_names(db)

    store = StateStore(db)
    store.connect()
    assert "rejected_messages" in store._list_tables()
    assert store.get_last_processed_uid("INBOX", 42, account_id=DEFAULT_ACCOUNT_ID) == 99
    assert store.rejected_uids("INBOX", 42, account_id=DEFAULT_ACCOUNT_ID) == set()
    store.close()


def test_rejection_persists_across_new_state_store(tmp_path: Path):
    db = tmp_path / "persist.db"
    first = StateStore(db)
    first.connect()
    first.record_rejection(
        "INBOX", 7, 12, message_hash="h12", reason="400", account_id="isp1"
    )
    first.close()

    second = StateStore(db)
    second.connect()
    assert second.rejected_uids("INBOX", 7, account_id="isp1") == {12}
    assert second.count_rejections("isp1") == 1
    rows = second.list_rejections(account_id="isp1")
    assert rows[0]["uid"] == 12
    assert rows[0]["message_hash"] == "h12"
    assert rows[0]["reason"] == "400"
    second.close()


def test_rejections_are_scoped_per_account_mailbox_and_uidvalidity(tmp_path: Path):
    store = StateStore(tmp_path / "scope.db")
    store.connect()
    store.record_rejection("INBOX", 1, 5, account_id="isp1")
    assert store.rejected_uids("INBOX", 1, account_id="isp2") == set()
    assert store.rejected_uids("Work", 1, account_id="isp1") == set()
    assert store.rejected_uids("INBOX", 2, account_id="isp1") == set()
    assert store.count_rejections() == 1
    assert store.count_rejections("isp2") == 0
    store.close()


def test_clear_rejections_rewinds_watermark_below_lowest_cleared_uid(tmp_path: Path):
    store = StateStore(tmp_path / "clear.db")
    store.connect()
    store.set_last_processed_uid("INBOX", 1, 20, account_id="isp1")
    store.record_rejection("INBOX", 1, 8, account_id="isp1")
    store.record_rejection("INBOX", 1, 12, account_id="isp1")

    removed = store.clear_rejections(account_id="isp1", mailbox="INBOX")

    assert removed == 2
    assert store.rejected_uids("INBOX", 1, account_id="isp1") == set()
    assert store.get_last_processed_uid("INBOX", 1, account_id="isp1") == 7
    store.close()


def test_clear_single_uid_only_touches_that_uid(tmp_path: Path):
    store = StateStore(tmp_path / "clear_one.db")
    store.connect()
    store.set_last_processed_uid("INBOX", 1, 20, account_id="isp1")
    store.record_rejection("INBOX", 1, 8, account_id="isp1")
    store.record_rejection("INBOX", 1, 12, account_id="isp1")

    assert store.clear_rejections(account_id="isp1", uid=12) == 1
    assert store.rejected_uids("INBOX", 1, account_id="isp1") == {8}
    assert store.get_last_processed_uid("INBOX", 1, account_id="isp1") == 11
    store.close()


def test_clear_without_rewind_leaves_watermark_alone(tmp_path: Path):
    store = StateStore(tmp_path / "clear_norewind.db")
    store.connect()
    store.set_last_processed_uid("INBOX", 1, 20, account_id="isp1")
    store.record_rejection("INBOX", 1, 8, account_id="isp1")

    store.clear_rejections(account_id="isp1", rewind_watermark=False)

    assert store.get_last_processed_uid("INBOX", 1, account_id="isp1") == 20
    store.close()


def test_clear_with_no_matches_is_a_noop(tmp_path: Path):
    store = StateStore(tmp_path / "clear_none.db")
    store.connect()
    store.set_last_processed_uid("INBOX", 1, 20, account_id="isp1")
    assert store.clear_rejections(account_id="isp1") == 0
    assert store.get_last_processed_uid("INBOX", 1, account_id="isp1") == 20
    store.close()


def _seed_streak(store: StateStore) -> None:
    for uid in (4, 5, 6):
        store.record_rejection("INBOX", 7, uid, account_id="a", reason="bad")
    store.record_rejection("INBOX", 7, 2, account_id="a", reason="earlier")
    store.record_rejection("INBOX", 7, 5, account_id="b", reason="other account")
    store.set_last_processed_uid("INBOX", 7, 6, account_id="a")


def test_undo_rejection_streak_removes_records_and_restores_watermark(tmp_path: Path):
    store = StateStore(tmp_path / "state.db")
    store.connect()
    _seed_streak(store)

    removed = store.undo_rejection_streak("INBOX", 7, [4, 5, 6], 3, account_id="a")

    assert removed == 3
    assert store.rejected_uids("INBOX", 7, account_id="a") == {2}
    assert store.get_last_processed_uid("INBOX", 7, account_id="a") == 3
    # Other accounts are untouched.
    assert store.rejected_uids("INBOX", 7, account_id="b") == {5}
    store.close()


def test_undo_rejection_streak_is_all_or_nothing(tmp_path: Path):
    """A failure while restoring the watermark must not leave the records deleted."""
    store = StateStore(tmp_path / "state.db")
    store.connect()
    _seed_streak(store)
    real = store._conn

    class FailOnWatermark:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args, **kwargs):
            if "INTO uid_state" in sql:
                raise sqlite3.OperationalError("simulated interruption")
            return self._conn.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    store._conn = FailOnWatermark(real)
    with pytest.raises(sqlite3.OperationalError):
        store.undo_rejection_streak("INBOX", 7, [4, 5, 6], 3, account_id="a")
    store._conn = real

    # Nothing changed: records are back and the watermark is where it was.
    assert store.rejected_uids("INBOX", 7, account_id="a") == {2, 4, 5, 6}
    assert store.get_last_processed_uid("INBOX", 7, account_id="a") == 6
    store.close()


def test_processing_lock_serializes_clear_across_processes_and_allows_other_accounts(
    tmp_path: Path,
):
    """
    CLI clear_rejections in another process waits for an active account lock on the
    same account (or --all), while a different account is not blocked.
    """
    import os
    import subprocess
    import sys

    src_dir = str(Path(__file__).resolve().parents[1] / "src")

    db_path = tmp_path / "state.db"
    store = StateStore(db_path)
    store.connect()
    store.record_rejection("INBOX", 1, 9, account_id="isp1", reason="bad")
    store.set_last_processed_uid("INBOX", 1, 11, account_id="isp1")
    store.record_rejection("INBOX", 1, 5, account_id="isp2", reason="bad")
    store.set_last_processed_uid("INBOX", 1, 7, account_id="isp2")

    helper = (
        "import sys\n"
        "from fetcher.state import StateStore\n"
        "s = StateStore(sys.argv[1])\n"
        "s.connect()\n"
        "with s.processing_lock('isp1'):\n"
        "    sys.stdout.write('LOCKED\\n')\n"
        "    sys.stdout.flush()\n"
        "    sys.stdin.readline()\n"
        "    s.set_last_processed_uid('INBOX', 1, 12, account_id='isp1')\n"
        "s.close()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", helper, str(db_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": src_dir},
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        assert proc.stdout.readline().strip() == "LOCKED"

        # Another account ("isp2") does NOT block while "isp1" is mid-fetch.
        assert store.clear_rejections(account_id="isp2") == 1
        assert store.get_last_processed_uid("INBOX", 1, account_id="isp2") == 4

        # Clearing "isp1" AND clearing all accounts both block until child finishes UID 12.
        done_isp1 = threading.Event()
        done_all = threading.Event()

        def _clear_isp1():
            s1 = StateStore(db_path)
            s1.connect()
            try:
                s1.clear_rejections(account_id="isp1", uid=999)  # no-op, still acquires isp1 lock
                done_isp1.set()
            finally:
                s1.close()

        def _clear_all():
            s2 = StateStore(db_path)
            s2.connect()
            try:
                s2.clear_rejections()
                done_all.set()
            finally:
                s2.close()

        t_isp1 = threading.Thread(target=_clear_isp1)
        t_all = threading.Thread(target=_clear_all)
        t_isp1.start()
        assert not done_isp1.wait(timeout=0.08)
        t_all.start()
        assert not done_all.wait(timeout=0.08)

        # Let the child process write UID 12 and release the lock.
        proc.stdin.write("go\n")
        proc.stdin.flush()
        assert proc.wait(timeout=5) == 0
        t_isp1.join(timeout=5)
        t_all.join(timeout=5)
        assert done_isp1.is_set()
        assert done_all.is_set()

        # Child wrote 12 first, THEN clear_rejections rewound isp1's watermark to 8!
        assert store.get_last_processed_uid("INBOX", 1, account_id="isp1") == 8
        assert store.rejected_uids("INBOX", 1, account_id="isp1") == set()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        store.close()


def test_processing_lock_reentrant_for_same_account_and_forbids_cross_account_nesting(
    tmp_path: Path,
):
    store = StateStore(tmp_path / "state.db")
    store.connect()
    try:
        with store.processing_lock("isp1"):
            with store.processing_lock("isp1"):
                store.record_rejection("INBOX", 1, 9, account_id="isp1")
                assert store.clear_rejections(account_id="isp1") == 1
            with pytest.raises(RuntimeError, match="Cannot nest"):
                with store.processing_lock("isp2"):
                    pass
            with pytest.raises(RuntimeError, match="Cannot nest"):
                with store.processing_lock(None):
                    pass
        with store.processing_lock(None):
            with store.processing_lock("isp1"):
                pass
    finally:
        store.close()



# --- inter-process lock backends ----------------------------------------------------


def test_processing_lock_fails_when_no_file_locking_is_available(tmp_path, monkeypatch):
    """No silent fallback: running unserialized could lose a rewound watermark."""
    from fetcher import state as state_mod

    store = StateStore(tmp_path / "state.db")
    store.connect()
    monkeypatch.setattr(state_mod, "_locking_backend", lambda: None)
    with pytest.raises(RuntimeError, match="Inter-process file locking is not available"):
        with store.processing_lock("a"):
            pytest.fail("must not run without a lock")
    with pytest.raises(RuntimeError, match="Inter-process file locking is not available"):
        with store.processing_lock():
            pytest.fail("must not run without a lock")
    store.close()


def test_connect_fails_when_no_file_locking_is_available(tmp_path, monkeypatch):
    from fetcher import state as state_mod

    monkeypatch.setattr(state_mod, "_locking_backend", lambda: None)
    with pytest.raises(RuntimeError, match="Inter-process file locking is not available"):
        StateStore(tmp_path / "state.db").connect()


class _FakeKernel32:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.calls: list[tuple] = []

    def LockFileEx(self, handle, flags, reserved, low, high, overlapped):  # noqa: N802
        self.calls.append(("lock", handle, flags, low, high))
        return 1 if self.ok else 0

    def UnlockFileEx(self, handle, reserved, low, high, overlapped):  # noqa: N802
        self.calls.append(("unlock", handle, low, high))
        return 1


@pytest.fixture
def windows_locking(monkeypatch):
    """Exercise the Windows backend on any OS by faking kernel32."""
    from fetcher import state as state_mod

    fake = _FakeKernel32()
    monkeypatch.setattr(state_mod, "_locking_backend", lambda: "windows")
    monkeypatch.setattr(state_mod, "_win_kernel32", lambda: fake)
    monkeypatch.setattr(state_mod, "_win_osfhandle", lambda fd: 4242)
    monkeypatch.setattr(state_mod.ctypes, "WinError", lambda code=0: OSError(code), raising=False)
    monkeypatch.setattr(state_mod.ctypes, "get_last_error", lambda: 33, raising=False)
    return fake


def test_windows_backend_takes_exclusive_and_shared_locks_and_unlocks(tmp_path, windows_locking):
    from fetcher.state import _flock_file

    path = tmp_path / "x.lock"
    with _flock_file(path, exclusive=True):
        assert windows_locking.calls == [("lock", 4242, 0x2, 1, 0)]
    with _flock_file(path, exclusive=False):
        pass
    assert windows_locking.calls == [
        ("lock", 4242, 0x2, 1, 0),
        ("unlock", 4242, 1, 0),
        ("lock", 4242, 0, 1, 0),  # shared: no EXCLUSIVE flag
        ("unlock", 4242, 1, 0),
    ]


def test_windows_backend_unlocks_when_the_body_raises(tmp_path, windows_locking):
    from fetcher.state import _flock_file

    with pytest.raises(ValueError):
        with _flock_file(tmp_path / "x.lock", exclusive=True):
            raise ValueError("boom")
    assert windows_locking.calls[-1][0] == "unlock"


def test_windows_backend_raises_when_lock_cannot_be_taken(tmp_path, windows_locking):
    from fetcher.state import _flock_file

    windows_locking.ok = False
    with pytest.raises(OSError):
        with _flock_file(tmp_path / "x.lock", exclusive=True):
            pytest.fail("must not run unlocked")


def test_processing_lock_and_connect_work_through_windows_backend(tmp_path, windows_locking):
    store = StateStore(tmp_path / "state.db")
    store.connect()  # schema lock
    with store.processing_lock("a"):
        pass
    with store.processing_lock():
        pass
    store.close()
    kinds = [c[0] for c in windows_locking.calls]
    # schema + (shared DB-level, per-account) + (exclusive DB-level), all released.
    assert kinds.count("lock") == kinds.count("unlock") == 4

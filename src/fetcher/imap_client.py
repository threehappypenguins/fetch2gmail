"""
IMAP over TLS (IMAPS) client.

- Uses UID, not sequence numbers or UNSEEN.
- Fetches raw RFC822 for import.
- Handles UIDVALIDITY; caller must use it for state.
"""

import hashlib
import imaplib
import logging
import re
import ssl
import datetime
from dataclasses import dataclass
from typing import Iterator

logger = logging.getLogger(__name__)

# IMAP ATOM-CHAR (RFC 3501): CHAR except atom-specials.
# Exclude list-wildcards (% *) and "{" so SELECT/STATUS/COPY/MOVE get a quoted string.
_IMAP_ATOM_RE = re.compile(r"^[\w.!#$&'+\-/=?^`}|~]+$", re.ASCII)
# UIDPLUS COPYUID response code: [COPYUID uidvalidity from-set to-set]
_COPYUID_RE = re.compile(
    rb"\[COPYUID\s+(\d+)\s+([0-9:,]+)\s+([0-9:,]+)\]",
    re.IGNORECASE,
)


def quote_mailbox(mailbox: str, *, utf8: bool = False) -> str:
    """
    Quote an IMAP mailbox name when required (e.g. \"Junk E-mail\").

    Unquoted names with spaces make STATUS parse the second word as a status
    item (servers return BAD \"Invalid status list\").

    When utf8 is False (default IMAP), non-ASCII names are encoded as modified
    UTF-7 before quoting. When utf8 is True (UTF8=ACCEPT), Unicode is quoted
    as UTF-8.
    """
    from .imap_utf7_mailboxes import encode_mailbox_for_wire

    name = (mailbox or "").strip()
    if not name:
        return '""'
    if name.startswith('"') and name.endswith('"') and len(name) >= 2:
        # Already quoted: assume caller supplied a wire-ready token.
        return name
    name = encode_mailbox_for_wire(name, utf8=utf8)
    if not name:
        return '""'
    if _IMAP_ATOM_RE.fullmatch(name):
        return name
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _response_text(data: list | None) -> str:
    """Flatten an imaplib response payload to text for error messages."""
    parts: list[str] = []
    for item in data or []:
        if isinstance(item, bytes):
            parts.append(item.decode("utf-8", errors="replace"))
        elif item is not None:
            parts.append(str(item))
    return " ".join(parts).strip()


def _extract_rfc822(parts: list | None) -> bytes:
    """Extract raw RFC822 message bytes from IMAP FETCH response parts."""
    if not parts:
        return b""
    # parts can be [(b'1 (RFC822 {N}', b'...literal...')] or [b'...', b'...']
    part = parts[0]
    if isinstance(part, tuple):
        if len(part) >= 2 and isinstance(part[1], bytes):
            return part[1]
        return b""
    if isinstance(part, bytes):
        # Single chunk: server may send response and literal in one
        if b"From " in part or b"Return-Path" in part:
            return part
        # Literal may be second element
        if len(parts) >= 2 and isinstance(parts[1], bytes):
            return parts[1]
    return b""


def _extract_flags_seen(parts: list | None) -> bool:
    """Extract FLAGS from IMAP FETCH response; return True if \\Seen is set."""
    if not parts:
        return False
    first = parts[0]
    if isinstance(first, tuple):
        first = first[0] if first else b""
    if isinstance(first, bytes):
        return b"\\Seen" in first
    return "\\Seen" in str(first)


@dataclass
class FetchedMessage:
    """A message fetched by UID with its raw bytes and hash for deduplication."""

    uid: int
    uid_validity: int
    raw: bytes
    message_hash: str
    is_seen: bool = False

    @classmethod
    def from_raw(
        cls,
        uid: int,
        uid_validity: int,
        raw: bytes,
        is_seen: bool = False,
    ) -> "FetchedMessage":
        h = hashlib.sha256(raw).hexdigest()
        return cls(
            uid=uid,
            uid_validity=uid_validity,
            raw=raw,
            message_hash=h,
            is_seen=is_seen,
        )


def get_uid_validity(
    host: str,
    port: int,
    username: str,
    password: str,
    mailbox: str = "INBOX",
    use_ssl: bool = True,
) -> int:
    """Connect, login, and return UIDVALIDITY for the mailbox (without selecting)."""
    ssl_context = ssl.create_default_context() if use_ssl else None
    if use_ssl:
        conn = imaplib.IMAP4_SSL(host, port=port, ssl_context=ssl_context)
    else:
        conn = imaplib.IMAP4(host, port=port)
    try:
        conn.login(username, password)
        from .imap_utf7_mailboxes import enable_utf8_mailboxes

        utf8 = enable_utf8_mailboxes(conn)
        status = conn.status(quote_mailbox(mailbox, utf8=utf8), "(UIDVALIDITY)")
        uid_validity = int(status[1][0].decode().split("UIDVALIDITY")[1].strip(" ()"))
        return uid_validity
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass


# IMAP date-month names must be English (RFC 3501); do not use locale-dependent %b.
_IMAP_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


def _format_imap_date(date_val: str | datetime.date) -> str:
    """Convert an ISO date string or date object to IMAP DD-MMM-YYYY (English months)."""
    if isinstance(date_val, str):
        date_val = datetime.date.fromisoformat(date_val)
    if not isinstance(date_val, datetime.date):
        raise TypeError("since_date must be a date or ISO date string")
    return f"{date_val.day:02d}-{_IMAP_MONTHS[date_val.month - 1]}-{date_val.year}"


def fetch_messages(
    host: str,
    port: int,
    username: str,
    password: str,
    mailbox: str = "INBOX",
    use_ssl: bool = True,
    last_processed_uid: int | None = None,
    since: str | datetime.date | None = None,
) -> tuple[int, Iterator[FetchedMessage]]:
    """
    Connect via IMAPS, select mailbox, return (uid_validity, iterator of new messages).

    Messages are those with UID > last_processed_uid and, if since is
    provided, whose INTERNALDATE is on or after that date.

    Caller must handle UIDVALIDITY changes (e.g. reset state when it changes).
    """
    ssl_context = ssl.create_default_context() if use_ssl else None
    conn = None
    try:
        if use_ssl:
            conn = imaplib.IMAP4_SSL(host, port=port, ssl_context=ssl_context)
        else:
            conn = imaplib.IMAP4(host, port=port)
        conn.login(username, password)
        from .imap_utf7_mailboxes import enable_utf8_mailboxes

        utf8 = enable_utf8_mailboxes(conn)
        # Use read-only so the server does not set \Seen when we FETCH (preserves unread in Gmail).
        mb = quote_mailbox(mailbox, utf8=utf8)
        conn.select(mb, readonly=True)
        # Get UIDVALIDITY for this mailbox
        status = conn.status(mb, "(UIDVALIDITY)")
        # e.g. STATUS INBOX (UIDVALIDITY 12345)
        uid_validity = int(status[1][0].decode().split("UIDVALIDITY")[1].strip(" ()"))
        # Search UIDs > last_processed_uid (all if last_processed_uid is None) and optionally SINCE date.
        criteria_parts: list[str] = []
        if last_processed_uid is not None:
            criteria_parts.append(f"UID {last_processed_uid + 1}:*")
        else:
            criteria_parts.append("UID 1:*")
        if since is not None:
            imap_date = _format_imap_date(since)
            criteria_parts.append(f"SINCE {imap_date}")
        _, data = conn.uid("SEARCH", None, " ".join(criteria_parts))
        if not data or not data[0]:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass
            return uid_validity, iter(())
        uids = [int(x) for x in data[0].split()]
        uids.sort()
        if not uids:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass
            return uid_validity, iter(())

        def fetch_one() -> Iterator[FetchedMessage]:
            try:
                for uid in uids:
                    _, parts = conn.uid("FETCH", str(uid), "(FLAGS RFC822)")
                    raw = _extract_rfc822(parts)
                    if not raw:
                        continue
                    is_seen = _extract_flags_seen(parts)
                    yield FetchedMessage.from_raw(
                        uid, uid_validity, raw, is_seen=is_seen
                    )
            finally:
                try:
                    conn.logout()
                except Exception:  # noqa: BLE001
                    pass

        return uid_validity, fetch_one()
    except Exception:
        if conn is not None:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass
        raise


def delete_and_expunge(
    host: str,
    port: int,
    username: str,
    password: str,
    mailbox: str,
    uid: int,
    use_ssl: bool = True,
) -> None:
    """Mark message by UID as deleted and expunge (only call after Gmail import succeeded)."""
    with ImapImportSession(
        host=host,
        port=port,
        username=username,
        password=password,
        mailbox=mailbox,
        use_ssl=use_ssl,
    ) as session:
        session.delete_uid(uid)


class ImapImportSession:
    """
    One IMAP login shared for search/fetch/delete.

    Avoids overlapping fetch + delete connections (important when an IDLE watcher
    already holds a slot on 2-connection ISP accounts).
    """

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        mailbox: str = "INBOX",
        use_ssl: bool = True,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.mailbox = mailbox
        self.use_ssl = use_ssl
        self._conn: imaplib.IMAP4 | None = None
        self._readonly: bool | None = None
        self._listed: list | None = None
        self._supports_move: bool | None = None
        self._supports_uidplus: bool | None = None
        self._capability_blob: bytes | None = None
        self._utf8: bool = False
        self._delimiter: str | None = None
        self._delimiter_cached: bool = False
        self._known_mailboxes: set[str] = set()

    def __enter__(self) -> "ImapImportSession":
        ssl_context = ssl.create_default_context() if self.use_ssl else None
        if self.use_ssl:
            self._conn = imaplib.IMAP4_SSL(
                self.host, port=self.port, ssl_context=ssl_context
            )
        else:
            self._conn = imaplib.IMAP4(self.host, port=self.port)
        self._conn.login(self.username, self.password)
        from .imap_utf7_mailboxes import enable_utf8_mailboxes

        self._utf8 = enable_utf8_mailboxes(self._conn)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        conn = self._conn
        self._conn = None
        self._readonly = None
        self._listed = None
        self._supports_move = None
        self._supports_uidplus = None
        self._capability_blob = None
        self._utf8 = False
        self._delimiter = None
        self._delimiter_cached = False
        self._known_mailboxes = set()
        if conn is None:
            return
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass

    def _require_conn(self) -> imaplib.IMAP4:
        if self._conn is None:
            raise RuntimeError("IMAP session is closed")
        return self._conn

    def _wire_mailbox(self, mailbox: str) -> str:
        return quote_mailbox(mailbox, utf8=self._utf8)

    def select_mailbox(self, mailbox: str) -> None:
        """Switch the selected mailbox (forces re-SELECT on next search/fetch/delete)."""
        self.mailbox = mailbox
        self._readonly = None

    def _select(self, readonly: bool) -> int | None:
        """
        SELECT/EXAMINE the current mailbox.

        Returns EXISTS count from the select response when parseable.
        """
        conn = self._require_conn()
        if self._readonly is readonly:
            return None
        typ, data = conn.select(self._wire_mailbox(self.mailbox), readonly=readonly)
        self._readonly = readonly
        if typ != "OK":
            raise imaplib.IMAP4.error(
                f"SELECT {self.mailbox!r} failed: {typ}"
            )
        if data and data[0] is not None:
            raw = data[0]
            text = raw.decode("ascii", errors="replace") if isinstance(raw, bytes) else str(raw)
            try:
                return int(text.strip())
            except ValueError:
                return None
        return None

    def find_junk_mailbox(self, override: str | None = None) -> str | None:
        """Resolve one ISP junk/spam folder (UI); prefers a non-empty candidate."""
        from .junk_folder import find_junk_mailbox as _find

        return _find(self._require_conn(), override=override, utf8=self._utf8)

    def find_junk_mailboxes(self, override: str | None = None) -> list[str]:
        """Resolve all ISP junk/spam folder candidates to drain this cycle."""
        from .junk_folder import find_junk_mailboxes as _find

        return _find(self._require_conn(), override=override, utf8=self._utf8)

    def get_uid_validity(self) -> int:
        conn = self._require_conn()
        status = conn.status(self._wire_mailbox(self.mailbox), "(UIDVALIDITY)")
        return int(status[1][0].decode().split("UIDVALIDITY")[1].strip(" ()"))

    def search_uids(
        self,
        last_processed_uid: int | None = None,
        since: str | datetime.date | None = None,
    ) -> list[int]:
        """SELECT readonly, SEARCH, return sorted UIDs."""
        exists = self._select(readonly=True)
        conn = self._require_conn()
        criteria_parts: list[str] = []
        if last_processed_uid is not None:
            criteria_parts.append(f"UID {last_processed_uid + 1}:*")
        else:
            # Prefer ALL when scanning the whole mailbox — some servers mishandle
            # ``UID 1:*`` (especially on oddly named junk folders).
            criteria_parts.append("ALL")
        if since is not None:
            criteria_parts.append(f"SINCE {_format_imap_date(since)}")
        criteria = " ".join(criteria_parts)
        _, data = conn.uid("SEARCH", None, criteria)
        uids: list[int] = []
        if data and data[0]:
            uids = [int(x) for x in data[0].split()]
            uids.sort()
        # If EXISTS says mail is present but the UID-range search returned nothing,
        # retry with ALL (watermark path only).
        if (
            not uids
            and last_processed_uid is not None
            and exists is not None
            and exists > 0
            and since is None
        ):
            logger.warning(
                "UID SEARCH %r returned no UIDs but SELECT EXISTS=%s for %r; "
                "retrying with ALL",
                criteria,
                exists,
                self.mailbox,
            )
            _, data = conn.uid("SEARCH", None, "ALL")
            if data and data[0]:
                uids = [int(x) for x in data[0].split()]
                uids.sort()
            uids = [u for u in uids if u > last_processed_uid]
        elif not uids and exists is not None and exists > 0:
            logger.warning(
                "UID SEARCH %r returned no UIDs but SELECT EXISTS=%s for %r",
                criteria,
                exists,
                self.mailbox,
            )
        return uids

    def fetch_uid(self, uid: int, uid_validity: int) -> FetchedMessage | None:
        """FETCH one message (readonly). Returns None if body missing."""
        self._select(readonly=True)
        conn = self._require_conn()
        _, parts = conn.uid("FETCH", str(uid), "(FLAGS RFC822)")
        raw = _extract_rfc822(parts)
        if not raw:
            return None
        return FetchedMessage.from_raw(
            uid, uid_validity, raw, is_seen=_extract_flags_seen(parts)
        )

    def mailbox_exists(self, name: str) -> bool:
        """True if LIST contains this mailbox (INBOX CI; other names exact)."""
        from .junk_folder import list_mailboxes, mailbox_name_exists

        if self._listed is None:
            self._listed = list_mailboxes(self._require_conn(), utf8=self._utf8)
        return mailbox_name_exists(self._listed, name)

    def _hierarchy_delimiter(self) -> str | None:
        """Server hierarchy delimiter from LIST "" "" (None when the server has none)."""
        if self._delimiter_cached:
            return self._delimiter
        from .junk_folder import parse_imaplib_list_response

        conn = self._require_conn()
        _typ, data = conn.list('""', '""')
        delimiter: str | None = None
        for _flags, delim, _name in parse_imaplib_list_response(data, utf8=self._utf8):
            if delim and delim != "NIL":
                delimiter = delim
                break
        self._delimiter = delimiter
        self._delimiter_cached = True
        return delimiter

    def _create_one(self, name: str) -> None:
        """CREATE one mailbox name (already-exists counts as success); SUBSCRIBE best-effort."""
        conn = self._require_conn()
        wire = self._wire_mailbox(name)
        typ, data = conn.create(wire)
        self._listed = None
        if typ != "OK":
            detail = _response_text(data)
            if "ALREADYEXISTS" not in detail.upper():
                raise imaplib.IMAP4.error(
                    f"CREATE {name!r} failed: {detail or typ}"
                )
        try:
            sub_typ, _sub = conn.subscribe(wire)
            if sub_typ != "OK":
                logger.debug("SUBSCRIBE %r returned %s (ignored)", name, sub_typ)
        except Exception as e:  # noqa: BLE001
            logger.debug("SUBSCRIBE %r failed (ignored): %s", name, e)

    def create_mailbox(self, name: str) -> None:
        """
        CREATE an ISP folder (used for a failed folder on first rejection).

        Creates missing parent levels first when the server uses a hierarchy
        delimiter. Names are encoded like other mailbox commands (modified UTF-7
        without UTF8=ACCEPT). Raises imaplib.IMAP4.error when the server refuses.
        """
        from .folder_policy import mailbox_identity

        clean = mailbox_identity(name)
        if not clean or clean == "INBOX":
            raise ValueError(f"Refusing to create mailbox {name!r}")
        delim = self._hierarchy_delimiter()
        if delim and delim in name:
            parts = name.split(delim)
            for i in range(1, len(parts)):
                parent = delim.join(parts[:i])
                if parent and not self.mailbox_exists(parent):
                    self._create_one(parent)
        self._create_one(name)

    def ensure_mailbox_exists(self, name: str) -> None:
        """
        Make sure an ISP folder exists, creating it only if missing.

        Caches names known to exist for this session so repeated failures do not
        re-LIST. Raises if the folder is missing and cannot be created.
        """
        from .folder_policy import mailbox_identity

        key = mailbox_identity(name)
        if key in self._known_mailboxes:
            return
        if not self.mailbox_exists(name):
            self.create_mailbox(name)
            logger.info("Created ISP folder %r for rejected mail", name)
        self._known_mailboxes.add(key)

    def _capabilities(self) -> bytes:
        if self._capability_blob is not None:
            return self._capability_blob
        conn = self._require_conn()
        try:
            status, data = conn.capability()
        except Exception:  # noqa: BLE001
            self._capability_blob = b""
            return self._capability_blob
        blob = b" ".join(data or []) if status == "OK" else b""
        if isinstance(blob, str):
            blob = blob.encode("utf-8", errors="replace")
        self._capability_blob = blob.upper()
        return self._capability_blob

    def _server_supports_move(self) -> bool:
        if self._supports_move is not None:
            return self._supports_move
        self._supports_move = b"MOVE" in self._capabilities()
        return self._supports_move

    def _server_supports_uidplus(self) -> bool:
        if self._supports_uidplus is not None:
            return self._supports_uidplus
        self._supports_uidplus = b"UIDPLUS" in self._capabilities()
        return self._supports_uidplus

    @staticmethod
    def _parse_uid_set(uid_set: bytes | str) -> list[int]:
        """Expand a simple IMAP UID set (comma-separated UIDs / ranges) to ints."""
        text = uid_set.decode("ascii", errors="replace") if isinstance(uid_set, bytes) else str(uid_set)
        out: list[int] = []
        for part in text.split(","):
            part = part.strip()
            if not part:
                continue
            if ":" in part:
                start_s, end_s = part.split(":", 1)
                try:
                    start_i, end_i = int(start_s), int(end_s)
                except ValueError:
                    continue
                if start_i <= end_i:
                    out.extend(range(start_i, end_i + 1))
                else:
                    out.extend(range(start_i, end_i - 1, -1))
            else:
                try:
                    out.append(int(part))
                except ValueError:
                    continue
        return out

    @classmethod
    def _parse_copyuid_dest_uids(cls, data: list | None) -> list[int]:
        """Extract destination UIDs from a COPYUID response code, if present."""
        if not data:
            return []
        for item in data:
            if item is None:
                continue
            raw = item if isinstance(item, bytes) else str(item).encode("utf-8", errors="replace")
            m = _COPYUID_RE.search(raw)
            if m:
                return cls._parse_uid_set(m.group(3))
        return []

    def _search_deleted_uids(self) -> list[int]:
        """Return UIDs currently marked \\Deleted in the selected mailbox."""
        conn = self._require_conn()
        status, data = conn.uid("SEARCH", None, "DELETED")
        if status != "OK":
            raise imaplib.IMAP4.error(f"SEARCH DELETED failed: {status}")
        if not data or not data[0]:
            return []
        return [int(x) for x in data[0].split()]

    def _clear_deleted_flag(self, uid: int) -> None:
        """Best-effort clear \\Deleted so a failed expunge does not leave a latent delete."""
        conn = self._require_conn()
        try:
            status, _data = conn.uid("STORE", str(uid), "-FLAGS", "\\Deleted")
            if status != "OK":
                logger.warning(
                    "Could not clear \\Deleted on uid %s after failed expunge: %s",
                    uid,
                    status,
                )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "Could not clear \\Deleted on uid %s after failed expunge: %s",
                uid,
                e,
            )

    def _uid_expunge(self, uid: int) -> None:
        """
        Remove one already-\\Deleted UID without expunging unrelated messages.

        On non-UIDPLUS servers, if other \\Deleted messages are present (or EXPUNGE
        fails), clear \\Deleted on this uid before raising so a later mailbox
        EXPUNGE/logout cannot silently delete a message we reported as failed.
        """
        conn = self._require_conn()
        if self._server_supports_uidplus():
            try:
                status, _data = conn.uid("EXPUNGE", str(uid))
            except Exception:
                self._clear_deleted_flag(uid)
                raise
            if status != "OK":
                self._clear_deleted_flag(uid)
                raise imaplib.IMAP4.error(f"UID EXPUNGE of uid {uid} failed: {status}")
            return
        # No UIDPLUS: only safe to EXPUNGE when this UID is the sole \\Deleted.
        try:
            deleted = self._search_deleted_uids()
        except Exception:
            self._clear_deleted_flag(uid)
            raise
        if deleted and set(deleted) != {int(uid)}:
            self._clear_deleted_flag(uid)
            raise imaplib.IMAP4.error(
                f"Cannot safely EXPUNGE uid {uid}: other \\Deleted messages "
                f"present ({deleted}); server lacks UIDPLUS"
            )
        try:
            status, _data = conn.expunge()
        except Exception:
            self._clear_deleted_flag(uid)
            raise
        if status != "OK":
            self._clear_deleted_flag(uid)
            raise imaplib.IMAP4.error(f"EXPUNGE of uid {uid} failed: {status}")

    def _store_deleted_and_expunge(self, uid: int) -> None:
        """
        Mark uid \\Deleted then remove it without touching unrelated mail.

        Without UIDPLUS, preflight SEARCH DELETED before setting the flag so a
        safety failure does not leave the target flagged for a later EXPUNGE.
        """
        conn = self._require_conn()
        if not self._server_supports_uidplus():
            deleted = self._search_deleted_uids()
            if deleted:
                raise imaplib.IMAP4.error(
                    f"Cannot safely EXPUNGE uid {uid}: other \\Deleted messages "
                    f"present ({deleted}); server lacks UIDPLUS"
                )
        status, _data = conn.uid("STORE", str(uid), "+FLAGS", "\\Deleted")
        if status != "OK":
            raise imaplib.IMAP4.error(f"STORE \\Deleted on uid {uid} failed: {status}")
        self._uid_expunge(uid)

    def _undo_copied_uids(self, dest_mailbox: str, dest_uids: list[int]) -> None:
        """Best-effort delete of UIDs created by a COPY we need to roll back."""
        if not dest_uids:
            return
        conn = self._require_conn()
        source_mailbox = self.mailbox
        try:
            conn.select(self._wire_mailbox(dest_mailbox), readonly=False)
            self._readonly = False
            for dest_uid in dest_uids:
                self._store_deleted_and_expunge(dest_uid)
        finally:
            # Reselect the source folder for the caller.
            try:
                conn.select(self._wire_mailbox(source_mailbox), readonly=False)
                self._readonly = False
            except Exception:  # noqa: BLE001
                self._readonly = None

    def delete_uid(self, uid: int) -> None:
        """STORE \\Deleted + UID-scoped expunge on this connection (writable select)."""
        self._select(readonly=False)
        self._store_deleted_and_expunge(uid)
        # Still selected read-write; next fetch_uid/_select(True) will re-SELECT.

    def move_uid(self, uid: int, dest_mailbox: str) -> None:
        """
        Move one UID to dest_mailbox.

        Prefers atomic UID MOVE. Fallback is COPY + STORE \\Deleted + UID EXPUNGE
        (or a sole-DELETED mailbox EXPUNGE when UIDPLUS is absent). If STORE fails
        after COPY and COPYUID is available, the destination copy is removed so a
        retry does not leave an extra duplicate.
        """
        self._select(readonly=False)
        conn = self._require_conn()
        dest = self._wire_mailbox(dest_mailbox)
        if self._server_supports_move():
            status, _data = conn.uid("MOVE", str(uid), dest)
            if status == "OK":
                # Mailbox remains selected read-write from _select above.
                return
            logger.warning(
                "UID MOVE to %s failed (%s); falling back to COPY", dest_mailbox, status
            )
        status, copy_data = conn.uid("COPY", str(uid), dest)
        if status != "OK":
            raise imaplib.IMAP4.error(f"COPY to {dest_mailbox} failed: {status}")
        dest_uids = self._parse_copyuid_dest_uids(copy_data)
        if not dest_uids and self._server_supports_uidplus():
            # Some servers put COPYUID only in untagged OK responses.
            try:
                dest_uids = self._parse_copyuid_dest_uids(conn.response("COPYUID")[1])
            except Exception:  # noqa: BLE001
                dest_uids = []
        try:
            self._store_deleted_and_expunge(uid)
        except Exception as e:
            if dest_uids:
                try:
                    self._undo_copied_uids(dest_mailbox, dest_uids)
                except Exception as undo_err:  # noqa: BLE001
                    logger.warning(
                        "COPY to %s succeeded but source delete failed; could not "
                        "undo destination UIDs %s: %s",
                        dest_mailbox,
                        dest_uids,
                        undo_err,
                    )
            # Preserve STORE-specific wording when that step failed.
            if "STORE \\Deleted" in str(e):
                raise
            raise imaplib.IMAP4.error(
                f"Failed to remove source uid {uid} after COPY to {dest_mailbox}: {e}"
            ) from e
        # Mailbox remains selected read-write from _select above.

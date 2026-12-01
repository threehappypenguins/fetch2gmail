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
        self._utf8: bool = False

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
        self._utf8 = False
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

    def _select(self, readonly: bool) -> None:
        conn = self._require_conn()
        if self._readonly is readonly:
            return
        conn.select(self._wire_mailbox(self.mailbox), readonly=readonly)
        self._readonly = readonly

    def find_junk_mailbox(self, override: str | None = None) -> str | None:
        """Resolve ISP junk/spam folder via override or LIST (SPECIAL-USE / name)."""
        from .junk_folder import find_junk_mailbox as _find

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
        self._select(readonly=True)
        conn = self._require_conn()
        criteria_parts: list[str] = []
        if last_processed_uid is not None:
            criteria_parts.append(f"UID {last_processed_uid + 1}:*")
        else:
            criteria_parts.append("UID 1:*")
        if since is not None:
            criteria_parts.append(f"SINCE {_format_imap_date(since)}")
        _, data = conn.uid("SEARCH", None, " ".join(criteria_parts))
        if not data or not data[0]:
            return []
        uids = [int(x) for x in data[0].split()]
        uids.sort()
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

    def _server_supports_move(self) -> bool:
        if self._supports_move is not None:
            return self._supports_move
        conn = self._require_conn()
        try:
            status, data = conn.capability()
        except Exception:  # noqa: BLE001
            self._supports_move = False
            return False
        blob = b" ".join(data or []) if status == "OK" else b""
        if isinstance(blob, str):
            blob = blob.encode("utf-8", errors="replace")
        self._supports_move = b"MOVE" in blob.upper()
        return self._supports_move

    def delete_uid(self, uid: int) -> None:
        """STORE \\Deleted + EXPUNGE on this connection (writable select)."""
        self._select(readonly=False)
        conn = self._require_conn()
        conn.uid("STORE", str(uid), "+FLAGS", "\\Deleted")
        conn.expunge()
        # Next fetch should use readonly again so \Seen is not set by FETCH.
        self._readonly = None

    def move_uid(self, uid: int, dest_mailbox: str) -> None:
        """Move one UID to dest_mailbox. UID MOVE, or COPY + delete + expunge."""
        self._select(readonly=False)
        conn = self._require_conn()
        dest = self._wire_mailbox(dest_mailbox)
        if self._server_supports_move():
            status, _data = conn.uid("MOVE", str(uid), dest)
            if status == "OK":
                self._readonly = None
                return
            logger.warning("UID MOVE to %s failed (%s); falling back to COPY", dest_mailbox, status)
        status, _data = conn.uid("COPY", str(uid), dest)
        if status != "OK":
            raise imaplib.IMAP4.error(f"COPY to {dest_mailbox} failed: {status}")
        status, _data = conn.uid("STORE", str(uid), "+FLAGS", "\\Deleted")
        if status != "OK":
            raise imaplib.IMAP4.error(f"STORE \\Deleted on uid {uid} failed: {status}")
        status, _data = conn.expunge()
        if status != "OK":
            raise imaplib.IMAP4.error(f"EXPUNGE after move of uid {uid} failed: {status}")
        self._readonly = None

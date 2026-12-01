"""
Resolve an ISP junk/spam IMAP mailbox name.

Order: explicit override → SPECIAL-USE \\Junk → common name fallbacks.
"""

from __future__ import annotations

import imaplib
import logging
import re
from typing import Any, Iterable

logger = logging.getLogger(__name__)

# Case-insensitive mailbox / leaf names used when SPECIAL-USE \\Junk is absent.
COMMON_JUNK_NAMES = frozenset(
    {
        "junk",
        "spam",
        "bulk",
        "junk e-mail",
        "junk email",
        "junk-email",
        "junkmail",
        "spamverdacht",
    }
)

_LIST_LINE_RE = re.compile(
    rb'^\((?P<flags>.*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$',
    re.IGNORECASE,
)


def _decode_imap_str(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _decode_mailbox_name(value: Any, *, utf8: bool = False) -> str:
    from .imap_utf7_mailboxes import decode_list_mailbox_name

    return decode_list_mailbox_name(value, utf8=utf8)


def _unescape_imap_quoted(raw: bytes) -> bytes:
    """
    Unescape an IMAP quoted-string body (content between the outer quotes).

    RFC 3501: only \\\\ and \\\" are defined escapes; process left to right so
    a literal backslash before a quote is preserved correctly.
    """
    out = bytearray()
    i = 0
    while i < len(raw):
        if raw[i : i + 1] == b"\\" and i + 1 < len(raw):
            out.append(raw[i + 1])
            i += 2
            continue
        out.append(raw[i])
        i += 1
    return bytes(out)


def _parse_quoted_or_atom(token: bytes) -> bytes:
    """Strip outer quotes and unescape, or return an atom/NIL token as-is."""
    tok = token.strip()
    if len(tok) >= 2 and tok.startswith(b'"') and tok.endswith(b'"'):
        return _unescape_imap_quoted(tok[1:-1])
    return tok


def _normalize_flag(flag: Any) -> str:
    s = _decode_imap_str(flag).strip()
    if not s.startswith("\\"):
        s = "\\" + s
    return s.upper()


def flags_include_junk(flags: Iterable[Any] | None) -> bool:
    """True if mailbox flags include SPECIAL-USE \\Junk."""
    if not flags:
        return False
    for flag in flags:
        if _normalize_flag(flag) == "\\JUNK":
            return True
    return False


def _leaf_name(mailbox: str, delimiter: str | None) -> str:
    name = mailbox.strip().strip('"')
    if delimiter and delimiter != "NIL" and delimiter in name:
        return name.rsplit(delimiter, 1)[-1]
    for sep in ("/", "."):
        if sep in name:
            return name.rsplit(sep, 1)[-1]
    return name


def _name_matches_common_junk(mailbox: str, delimiter: str | None) -> bool:
    full = mailbox.strip().strip('"').lower()
    if full in COMMON_JUNK_NAMES:
        return True
    leaf = _leaf_name(mailbox, delimiter).lower()
    return leaf in COMMON_JUNK_NAMES


def list_junk_candidates(
    folders: Iterable[tuple[Any, Any, Any]],
) -> list[str]:
    """
    Candidate junk/spam mailboxes from LIST, highest priority first.

    All SPECIAL-USE \\Junk folders (LIST order), then common-name matches not
    already included. Callers may probe MESSAGE counts to skip empty aliases.
    """
    special: list[str] = []
    by_name: list[str] = []
    seen: set[str] = set()
    for flags, delim, name in folders:
        mailbox = _decode_imap_str(name).strip().strip('"')
        if not mailbox:
            continue
        delim_s = _decode_imap_str(delim).strip().strip('"') if delim is not None else None
        if delim_s and delim_s.upper() == "NIL":
            delim_s = None
        key = mailbox
        if key in seen:
            continue
        if flags_include_junk(flags):
            special.append(mailbox)
            seen.add(key)
        elif _name_matches_common_junk(mailbox, delim_s):
            by_name.append(mailbox)
            seen.add(key)
    return special + by_name


def resolve_junk_mailbox(
    folders: Iterable[tuple[Any, Any, Any]],
    *,
    override: str | None = None,
) -> str | None:
    """
    Pick a junk/spam mailbox from LIST results.

    *folders* items are ``(flags, delimiter, name)`` as from IMAP LIST / IMAPClient.
    Returns the mailbox name to SELECT, or None if none found.
    """
    if override is not None and str(override).strip():
        return str(override).strip()
    candidates = list_junk_candidates(folders)
    return candidates[0] if candidates else None


def _status_message_count(
    conn: imaplib.IMAP4,
    mailbox: str,
    *,
    utf8: bool = False,
) -> int | None:
    """Return STATUS MESSAGES for mailbox, or None if STATUS is unavailable."""
    from .imap_client import quote_mailbox

    try:
        status, data = conn.status(quote_mailbox(mailbox, utf8=utf8), "(MESSAGES)")
    except Exception:  # noqa: BLE001
        return None
    if status != "OK" or not data or not data[0]:
        return None
    raw = data[0]
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    # e.g. '"Junk E-mail" (MESSAGES 12)' or 'Junk (MESSAGES 0)'
    marker = "MESSAGES"
    upper = text.upper()
    idx = upper.find(marker)
    if idx < 0:
        return None
    rest = text[idx + len(marker) :].strip(" ()\t\r\n")
    try:
        return int(rest.split()[0].strip("()"))
    except (ValueError, IndexError):
        return None


def parse_imaplib_list_response(
    data: list[Any] | None,
    *,
    utf8: bool = False,
) -> list[tuple[tuple[str, ...], str, str]]:
    """
    Parse imaplib ``LIST`` response lines into ``(flags, delimiter, name)`` tuples.

    Mailbox names are decoded to Unicode. Without utf8 (UTF8=ACCEPT), LIST uses
    modified UTF-7; with utf8, names are UTF-8.
    """
    out: list[tuple[tuple[str, ...], str, str]] = []
    if not data:
        return out
    for item in data:
        if item is None:
            continue
        raw = item if isinstance(item, bytes) else str(item).encode("utf-8", errors="replace")
        raw = raw.strip()
        m = _LIST_LINE_RE.match(raw)
        if not m:
            logger.debug("Unrecognized IMAP LIST line: %r", raw[:200])
            continue
        flags_raw = m.group("flags").strip()
        flags: list[str] = []
        if flags_raw:
            for tok in flags_raw.split():
                flags.append(_decode_imap_str(tok))
        delim_raw = m.group("delim")
        if delim_raw.upper() == b"NIL":
            delim = "NIL"
        else:
            delim = _decode_imap_str(_parse_quoted_or_atom(delim_raw))
        name_raw = _parse_quoted_or_atom(m.group("name"))
        name = _decode_mailbox_name(name_raw, utf8=utf8).strip()
        out.append((tuple(flags), delim, name))
    return out


def list_mailboxes(
    conn: imaplib.IMAP4,
    *,
    utf8: bool = False,
) -> list[tuple[tuple[str, ...], str, str]]:
    """Run IMAP LIST and return parsed ``(flags, delimiter, name)`` entries."""
    status, data = conn.list()
    if status != "OK":
        raise imaplib.IMAP4.error(f"LIST failed: {status}")
    return parse_imaplib_list_response(data, utf8=utf8)


def mailbox_name_exists(
    folders: Iterable[tuple[Any, Any, Any]],
    name: str,
) -> bool:
    """
    True if *name* matches a LIST mailbox under IMAP identity rules.

    Only INBOX is case-insensitive; other names must match exactly
    (after stripping surrounding whitespace/quotes).
    """
    from .folder_policy import mailbox_identity, same_mailbox

    want = mailbox_identity(_decode_imap_str(name))
    if not want:
        return False
    for _flags, _delim, folder_name in folders:
        folder = _decode_imap_str(folder_name).strip().strip('"')
        if same_mailbox(folder, want):
            return True
    return False


def find_junk_mailboxes(
    conn: imaplib.IMAP4,
    *,
    override: str | None = None,
    utf8: bool = False,
) -> list[str]:
    """
    Resolve junk/spam mailbox names to drain on a logged-in IMAP connection.

    When *override* is set, LIST and return that mailbox alone if it exists.
    Otherwise return every SPECIAL-USE \\Junk / common-name candidate. Some ISPs
    (e.g. Eastlink) expose an empty ``Junk E-mail`` (\\Junk) while new spam lands
    in ``Spam`` — draining only the first candidate would miss mail after the
    non-empty folder is emptied.

    LIST failures raise (do not return []) so callers can distinguish
    "folder missing" from "could not list folders".
    """
    from .folder_policy import same_mailbox

    folders = list_mailboxes(conn, utf8=utf8)
    if override is not None and str(override).strip():
        name = str(override).strip()
        if mailbox_name_exists(folders, name):
            for _flags, _delim, folder_name in folders:
                folder = str(folder_name).strip().strip('"')
                if same_mailbox(folder, name):
                    return [folder]
            return [name]
        return []
    return list_junk_candidates(folders)


def find_junk_mailbox(
    conn: imaplib.IMAP4,
    *,
    override: str | None = None,
    utf8: bool = False,
) -> str | None:
    """
    Resolve a single junk mailbox (UI / verify). Prefers a non-empty candidate.

    Drain paths should use :func:`find_junk_mailboxes` so every junk-like folder
    is checked each cycle.
    """
    candidates = find_junk_mailboxes(conn, override=override, utf8=utf8)
    if not candidates:
        return None
    if override is not None and str(override).strip():
        return candidates[0]

    first_empty: str | None = None
    status_failed = True
    for name in candidates:
        count = _status_message_count(conn, name, utf8=utf8)
        if count is None:
            continue
        status_failed = False
        if count > 0:
            if first_empty is not None:
                logger.info(
                    "ISP junk auto-detect: %r has 0 messages; using %r (%s messages)",
                    first_empty,
                    name,
                    count,
                )
            return name
        if first_empty is None:
            first_empty = name

    if status_failed:
        return candidates[0]
    return candidates[0]

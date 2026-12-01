"""
IMAP mailbox name encoding for connections without UTF8=ACCEPT.

Without UTF8=ACCEPT, LIST returns modified UTF-7 (RFC 3501 §5.1.3) and
commands expect that form on the wire. With UTF8=ACCEPT, names are UTF-8.
"""

from __future__ import annotations

import imaplib
import logging
from typing import Any

from imapclient.imap_utf7 import decode as _mutf7_decode
from imapclient.imap_utf7 import encode as _mutf7_encode

logger = logging.getLogger(__name__)


def enable_utf8_mailboxes(conn: imaplib.IMAP4) -> bool:
    """
    ENABLE UTF8=ACCEPT when the server advertises it.

    Returns True when UTF-8 mailbox names are in effect for this connection.
    """
    try:
        status, data = conn.capability()
    except Exception as e:  # noqa: BLE001
        logger.debug("CAPABILITY failed while checking UTF8: %s", e)
        return False
    if status != "OK":
        return False
    blob = b" "
    for item in data or []:
        if isinstance(item, bytes):
            blob += item + b" "
        elif item is not None:
            blob += str(item).encode("ascii", errors="replace") + b" "
    upper = blob.upper()
    if b"UTF8=ACCEPT" not in upper and b"UTF8=ONLY" not in upper:
        return False
    try:
        status, _data = conn.enable("UTF8=ACCEPT")
    except Exception as e:  # noqa: BLE001
        logger.debug("ENABLE UTF8=ACCEPT failed: %s", e)
        return False
    return status == "OK"


def decode_list_mailbox_name(raw: Any, *, utf8: bool = False) -> str:
    """Decode a LIST mailbox name to Unicode."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        if utf8:
            return raw
        try:
            return _mutf7_decode(raw.encode("ascii"))
        except UnicodeEncodeError:
            # Already Unicode (or non-ASCII text) — leave as-is.
            return raw
    if not isinstance(raw, (bytes, bytearray)):
        return str(raw)
    data = bytes(raw)
    if utf8:
        return data.decode("utf-8", errors="replace")
    return _mutf7_decode(data)


def encode_mailbox_for_wire(name: str, *, utf8: bool = False) -> str:
    """
    Prepare a Unicode mailbox name for IMAP commands.

    With utf8=False, returns modified UTF-7 as ASCII text (still unquoted).
    With utf8=True, returns the Unicode name unchanged.
    """
    text = (name or "").strip()
    if not text:
        return ""
    if utf8:
        return text
    return _mutf7_encode(text).decode("ascii")

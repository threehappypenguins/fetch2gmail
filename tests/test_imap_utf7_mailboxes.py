"""Modified UTF-7 mailbox encode/decode and quoting."""

from __future__ import annotations

from fetcher.imap_client import quote_mailbox
from fetcher.imap_utf7_mailboxes import (
    decode_list_mailbox_name,
    encode_mailbox_for_wire,
)
from fetcher.junk_folder import mailbox_name_exists, parse_imaplib_list_response


def test_mutf7_round_trip():
    name = "Éléments envoyés"
    wire = encode_mailbox_for_wire(name, utf8=False)
    assert wire.isascii()
    assert "&" in wire
    assert decode_list_mailbox_name(wire.encode("ascii"), utf8=False) == name


def test_ascii_unchanged():
    assert encode_mailbox_for_wire("INBOX", utf8=False) == "INBOX"
    assert decode_list_mailbox_name(b"INBOX", utf8=False) == "INBOX"


def test_quote_mailbox_encodes_non_ascii_without_utf8():
    quoted = quote_mailbox("Éléments envoyés", utf8=False)
    assert quoted.startswith('"') and quoted.endswith('"')
    inner = quoted[1:-1]
    assert inner.isascii()
    assert decode_list_mailbox_name(inner.encode("ascii"), utf8=False) == "Éléments envoyés"


def test_quote_mailbox_keeps_unicode_when_utf8():
    quoted = quote_mailbox("Éléments envoyés", utf8=True)
    assert "Éléments" in quoted


def test_list_parse_decodes_mutf7_names():
    # Wire form for "Éléments envoyés" (modified UTF-7).
    wire_name = encode_mailbox_for_wire("Éléments envoyés", utf8=False)
    data = [
        b'(\\HasNoChildren) "/" "INBOX"',
        f'(\\HasNoChildren) "/" "{wire_name}"'.encode("ascii"),
    ]
    parsed = parse_imaplib_list_response(data, utf8=False)
    assert parsed[1][2] == "Éléments envoyés"
    assert mailbox_name_exists(parsed, "Éléments envoyés") is True
    assert mailbox_name_exists(parsed, wire_name) is False


def test_ampersand_escaped():
    assert encode_mailbox_for_wire("A&B", utf8=False) == "A&-B"
    assert decode_list_mailbox_name(b"A&-B", utf8=False) == "A&B"


# --- 1.5.0: lazy ISP folder creation (ImapImportSession.create_mailbox) ---

import imaplib  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402

import pytest  # noqa: E402

from fetcher.imap_client import ImapImportSession  # noqa: E402


def _session(conn: MagicMock, *, utf8: bool = False) -> ImapImportSession:
    sess = ImapImportSession(host="h", port=993, username="u", password="p")
    sess._conn = conn
    sess._utf8 = utf8
    return sess


def _conn(*, existing: list[str] = (), delimiter: str | None = "/") -> MagicMock:
    """Fake IMAP connection; LIST "" "" returns the hierarchy delimiter."""
    conn = MagicMock(name="imap_conn")
    delim_field = f'"{delimiter}"' if delimiter else "NIL"
    listing = [f'(\\HasChildren) {delim_field} "{name}"'.encode() for name in existing]

    def _list(*args):
        if args == ('""', '""'):
            return ("OK", [f'(\\Noselect) {delim_field} ""'.encode()])
        return ("OK", list(listing))

    conn.list.side_effect = _list
    conn.create.return_value = ("OK", [b"CREATE completed"])
    conn.subscribe.return_value = ("OK", [b"SUBSCRIBE completed"])
    return conn


def test_create_mailbox_encodes_non_ascii_name_as_modified_utf7():
    conn = _conn(delimiter=None)
    sess = _session(conn, utf8=False)
    sess.create_mailbox("Spé")
    created = conn.create.call_args.args[0]
    assert created == "Sp&AOk-"
    conn.subscribe.assert_called_once_with("Sp&AOk-")


def test_create_mailbox_uses_utf8_when_enabled():
    conn = _conn(delimiter=None)
    sess = _session(conn, utf8=True)
    sess.create_mailbox("Spé")
    assert conn.create.call_args.args[0] == '"Spé"'


def test_create_mailbox_creates_missing_parents_top_down():
    conn = _conn(existing=[], delimiter="/")
    sess = _session(conn)
    sess.create_mailbox("Rejected/Mail")
    assert [c.args[0] for c in conn.create.call_args_list] == ["Rejected", "Rejected/Mail"]


def test_create_mailbox_skips_existing_parent():
    conn = _conn(existing=["Rejected"], delimiter="/")
    sess = _session(conn)
    sess.create_mailbox("Rejected/Mail")
    assert [c.args[0] for c in conn.create.call_args_list] == ["Rejected/Mail"]


def test_create_mailbox_refuses_inbox():
    sess = _session(_conn())
    with pytest.raises(ValueError):
        sess.create_mailbox("inbox")
    sess._conn.create.assert_not_called()


def test_create_mailbox_raises_when_server_refuses():
    conn = _conn(delimiter=None)
    conn.create.return_value = ("NO", [b"Permission denied"])
    sess = _session(conn)
    with pytest.raises(imaplib.IMAP4.error, match="Permission denied"):
        sess.create_mailbox("Failed")


def test_create_mailbox_treats_already_exists_as_success():
    conn = _conn(delimiter=None)
    conn.create.return_value = ("NO", [b"[ALREADYEXISTS] Mailbox exists"])
    sess = _session(conn)
    sess.create_mailbox("Failed")  # must not raise


def test_ensure_mailbox_exists_does_not_create_existing_folder():
    conn = _conn(existing=["Failed"], delimiter=None)
    sess = _session(conn)
    sess.ensure_mailbox_exists("Failed")
    conn.create.assert_not_called()


def test_ensure_mailbox_exists_caches_per_session():
    conn = _conn(existing=["Failed"], delimiter=None)
    sess = _session(conn)
    sess.ensure_mailbox_exists("Failed")
    list_calls = conn.list.call_count
    sess.ensure_mailbox_exists("Failed")
    assert conn.list.call_count == list_calls
    # Non-INBOX names are case-sensitive, so a different case is a different folder.
    sess.ensure_mailbox_exists("failed")
    assert conn.list.call_count == list_calls + 1


def test_ensure_mailbox_exists_creates_only_once_across_failures():
    conn = _conn(existing=[], delimiter=None)
    sess = _session(conn)
    sess.ensure_mailbox_exists("Failed")
    sess.ensure_mailbox_exists("Failed")
    assert conn.create.call_count == 1


def test_ensure_mailbox_exists_propagates_create_failure():
    conn = _conn(existing=[], delimiter=None)
    conn.create.return_value = ("NO", [b"Over quota"])
    sess = _session(conn)
    with pytest.raises(imaplib.IMAP4.error):
        sess.ensure_mailbox_exists("Failed")


def test_close_clears_known_mailbox_cache():
    conn = _conn(existing=["Failed"], delimiter=None)
    sess = _session(conn)
    sess.ensure_mailbox_exists("Failed")
    assert sess._known_mailboxes
    sess.close()
    assert sess._known_mailboxes == set()

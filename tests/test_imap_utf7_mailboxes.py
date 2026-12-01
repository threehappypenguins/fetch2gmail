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

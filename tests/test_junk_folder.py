"""Tests for ISP junk/spam mailbox resolution."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import imaplib
import pytest

from fetcher.junk_folder import (
    find_junk_mailbox,
    list_junk_candidates,
    mailbox_name_exists,
    parse_imaplib_list_response,
    resolve_junk_mailbox,
)


def test_override_wins():
    folders = [([], "/", "INBOX"), (["\\Junk"], "/", "Spam")]
    assert resolve_junk_mailbox(folders, override="Bulk") == "Bulk"
    assert resolve_junk_mailbox(folders, override="  Custom Junk  ") == "Custom Junk"


def test_special_use_junk_wins_over_name():
    folders = [
        ([], "/", "INBOX"),
        ([], "/", "Spam"),
        (["\\HasNoChildren", "\\Junk"], "/", "Filtered"),
    ]
    assert resolve_junk_mailbox(folders) == "Filtered"


def test_common_name_fallback():
    folders = [
        ([], "/", "INBOX"),
        ([], "/", "Archive"),
        ([], "/", "Junk"),
    ]
    assert resolve_junk_mailbox(folders) == "Junk"


def test_nested_leaf_name_match():
    folders = [
        ([], ".", "INBOX"),
        ([], ".", "INBOX.Spam"),
    ]
    assert resolve_junk_mailbox(folders) == "INBOX.Spam"


def test_not_found_returns_none():
    folders = [
        ([], "/", "INBOX"),
        ([], "/", "Sent"),
        ([], "/", "Trash"),
    ]
    assert resolve_junk_mailbox(folders) is None


def test_parse_imaplib_list_with_junk_flag():
    data = [
        b'(\\HasNoChildren) "/" "INBOX"',
        b'(\\HasNoChildren \\Junk) "/" "Junk"',
        b'(\\HasNoChildren) "/" "Sent"',
    ]
    parsed = parse_imaplib_list_response(data)
    assert resolve_junk_mailbox(parsed) == "Junk"
    assert "\\Junk" in parsed[1][0] or any(
        str(f).upper().endswith("JUNK") for f in parsed[1][0]
    )


def test_empty_override_falls_through():
    folders = [([], "/", "Spam")]
    assert resolve_junk_mailbox(folders, override="") == "Spam"
    assert resolve_junk_mailbox(folders, override="   ") == "Spam"


def test_mailbox_name_exists_exact_except_inbox():
    folders = [([], "/", "INBOX"), (["\\Junk"], "/", "Spam"), ([], "/", "Work")]
    assert mailbox_name_exists(folders, "Spam") is True
    assert mailbox_name_exists(folders, "spam") is False
    assert mailbox_name_exists(folders, "Work") is True
    assert mailbox_name_exists(folders, "work") is False
    assert mailbox_name_exists(folders, "Junk") is False
    assert mailbox_name_exists(folders, "inbox") is True
    assert mailbox_name_exists(folders, "INBOX") is True


def test_find_junk_mailbox_propagates_list_failure():
    conn = MagicMock()
    with patch(
        "fetcher.junk_folder.list_mailboxes",
        side_effect=imaplib.IMAP4.error("LIST failed: NO"),
    ):
        with pytest.raises(imaplib.IMAP4.error, match="LIST failed"):
            find_junk_mailbox(conn, override="Junk")


def test_list_junk_candidates_orders_special_then_names():
    folders = [
        ([], "/", "INBOX"),
        ([], "/", "Spam"),
        (["\\Junk"], "/", "Junk E-mail"),
        ([], "/", "Bulk"),
    ]
    assert list_junk_candidates(folders) == ["Junk E-mail", "Spam", "Bulk"]


def test_find_junk_prefers_non_empty_candidate_over_empty_special_use():
    conn = MagicMock()
    folders = [
        ([], "/", "INBOX"),
        (["\\Junk"], "/", "Junk E-mail"),
        ([], "/", "Spam"),
    ]

    def _status(mailbox_token, _items):
        # quote_mailbox wraps names with spaces.
        if "Spam" in str(mailbox_token):
            return ("OK", [b"Spam (MESSAGES 3)"])
        return ("OK", [b'"Junk E-mail" (MESSAGES 0)'])

    conn.status.side_effect = _status
    with patch("fetcher.junk_folder.list_mailboxes", return_value=folders):
        assert find_junk_mailbox(conn) == "Spam"


def test_find_junk_mailboxes_returns_all_candidates():
    from fetcher.junk_folder import find_junk_mailboxes

    conn = MagicMock()
    folders = [
        ([], "/", "INBOX"),
        (["\\Junk"], "/", "Junk E-mail"),
        ([], "/", "Spam"),
    ]
    with patch("fetcher.junk_folder.list_mailboxes", return_value=folders):
        assert find_junk_mailboxes(conn) == ["Junk E-mail", "Spam"]


def test_parse_unescapes_quoted_mailbox_name():
    from fetcher.imap_client import quote_mailbox

    # LIST returns: "Junk \"ISP\" Folder"
    data = [b'(\\HasNoChildren) "/" "Junk \\"ISP\\" Folder"']
    parsed = parse_imaplib_list_response(data)
    assert parsed[0][2] == 'Junk "ISP" Folder'
    # Selecting must quote once, not double-escape leftover backslashes.
    assert quote_mailbox(parsed[0][2]) == '"Junk \\"ISP\\" Folder"'
    assert mailbox_name_exists(parsed, 'Junk "ISP" Folder') is True


def test_parse_unescapes_backslash_then_quote():
    # Wire body: \\ \"  → literal backslash then quote
    data = [b'(\\HasNoChildren) "/" "foo\\\\\\"bar"']
    parsed = parse_imaplib_list_response(data)
    assert parsed[0][2] == 'foo\\"bar'

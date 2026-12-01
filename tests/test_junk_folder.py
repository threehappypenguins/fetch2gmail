"""Tests for ISP junk/spam mailbox resolution."""

from __future__ import annotations

from fetcher.junk_folder import (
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


def test_mailbox_name_exists_case_insensitive():
    from fetcher.junk_folder import mailbox_name_exists

    folders = [([], "/", "INBOX"), (["\\Junk"], "/", "Spam")]
    assert mailbox_name_exists(folders, "Spam") is True
    assert mailbox_name_exists(folders, "spam") is True
    assert mailbox_name_exists(folders, "Junk") is False

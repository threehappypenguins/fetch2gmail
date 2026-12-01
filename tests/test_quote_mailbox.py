"""IMAP mailbox quoting for names with spaces (e.g. Junk E-mail)."""

from __future__ import annotations

from fetcher.imap_client import quote_mailbox


def test_inbox_unquoted():
    assert quote_mailbox("INBOX") == "INBOX"


def test_simple_atom_unquoted():
    assert quote_mailbox("Junk") == "Junk"
    assert quote_mailbox("INBOX.Spam") == "INBOX.Spam"


def test_space_quoted():
    assert quote_mailbox("Junk E-mail") == '"Junk E-mail"'


def test_already_quoted():
    assert quote_mailbox('"Junk E-mail"') == '"Junk E-mail"'


def test_quote_escapes_inner_quotes():
    assert quote_mailbox('Say "hi"') == '"Say \\"hi\\""'


def test_imap_specials_are_quoted():
    assert quote_mailbox("folder{1}") == '"folder{1}"'
    assert quote_mailbox("50%") == '"50%"'
    assert quote_mailbox("star*mail") == '"star*mail"'

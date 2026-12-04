"""run_once routing: primary mailbox name, primary/junk labels, junk == primary."""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock, patch

from fetcher.run import _MailboxProcessResult, run_once


def _account(**extra):
    acct = {
        "id": "isp1",
        "host": "imap.example.com",
        "username": "u",
        "password": "p",
        "mailbox": "INBOX",
        "delete_after_import": True,
        "check_spam_folder": True,
        "never_mark_spam": True,
    }
    acct.update(extra)
    return acct


def _write_cfg(tmp_path, acct):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "imap_accounts": [acct],
                "gmail_accounts": [{"token_path": "token.json"}],
                "state": {"db_path": "state.db"},
            }
        ),
        encoding="utf-8",
    )
    return path


def _imap(junk_mailboxes):
    imap = MagicMock()
    imap.get_uid_validity.return_value = 1
    imap.search_uids.return_value = []
    imap.find_junk_mailboxes.return_value = list(junk_mailboxes)
    imap.find_junk_mailbox.return_value = junk_mailboxes[0] if junk_mailboxes else None
    imap.__enter__.return_value = imap
    imap.__exit__.return_value = False
    return imap


def _run_capturing(tmp_path, acct, junk_mailboxes=("Junk",)):
    cfg = _write_cfg(tmp_path, acct)
    calls: list[dict] = []

    def _capture(**kwargs):
        calls.append(kwargs)
        return _MailboxProcessResult(uid_validity=1), kwargs.get("gmail_contexts") or []

    imap = _imap(list(junk_mailboxes))
    with (
        patch("fetcher.run.ImapImportSession", return_value=imap),
        patch("fetcher.run._process_mailbox", side_effect=_capture),
    ):
        result = run_once(config_path=str(cfg), account_id="isp1")
    return result, calls, imap


# --- primary mailbox ------------------------------------------------------------


def test_custom_primary_mailbox_is_used_for_fetch_and_state(tmp_path):
    cfg = _write_cfg(tmp_path, _account(mailbox="Work", check_spam_folder=False))
    imap = _imap([])
    with patch("fetcher.run.ImapImportSession", return_value=imap):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is None
    imap.select_mailbox.assert_called_with("Work")
    assert all(c.args != ("INBOX",) for c in imap.select_mailbox.call_args_list)


def test_blank_primary_mailbox_falls_back_to_inbox(tmp_path):
    result, calls, _ = _run_capturing(
        tmp_path, _account(mailbox="   ", check_spam_folder=False)
    )
    assert calls[0]["mailbox"] == "INBOX"


def test_primary_mailbox_name_is_not_normalized_when_non_empty(tmp_path):
    result, calls, _ = _run_capturing(
        tmp_path, _account(mailbox=" Work ", check_spam_folder=False)
    )
    assert calls[0]["mailbox"] == " Work "


# --- primary labels -------------------------------------------------------------


def test_primary_labels_unset_keeps_default_routing(tmp_path):
    """1.4.2 configs have no labels key: explicit_label_names stays None."""
    result, calls, _ = _run_capturing(tmp_path, _account(check_spam_folder=False))
    primary = calls[0]
    assert primary["explicit_label_names"] is None
    assert primary["deliver_as_spam"] is False
    assert result["rejected"] == 0
    assert result["rejection_warning"] is None


def test_primary_labels_are_passed_as_explicit_names(tmp_path):
    result, calls, _ = _run_capturing(
        tmp_path, _account(labels=["Work", "Clients"], check_spam_folder=False)
    )
    assert calls[0]["explicit_label_names"] == ["Work", "Clients"]


def test_primary_empty_labels_list_is_explicit_not_unset(tmp_path):
    result, calls, _ = _run_capturing(
        tmp_path, _account(labels=[], check_spam_folder=False)
    )
    assert calls[0]["explicit_label_names"] == []


# --- junk labels ----------------------------------------------------------------


def test_junk_labels_unset_keeps_spam_default(tmp_path):
    result, calls, _ = _run_capturing(tmp_path, _account(spam_mailbox="Junk"))
    junk = calls[1]
    assert junk["mailbox"] == "Junk"
    assert junk["deliver_as_spam"] is True
    assert junk["explicit_label_names"] is None


def test_junk_labels_replace_spam_default_and_force_never_mark_spam(tmp_path):
    acct = _account(
        spam_mailbox="Junk",
        never_mark_spam=False,
        spam_policy={"labels": ["Reviewed"], "never_mark_spam": False},
    )
    result, calls, _ = _run_capturing(tmp_path, acct)
    junk = calls[1]
    assert junk["explicit_label_names"] == ["Reviewed"]
    assert junk["deliver_as_spam"] is False
    assert junk["never_mark_spam"] is True


def test_junk_labels_including_spam_keep_user_never_mark_spam(tmp_path):
    acct = _account(
        spam_mailbox="Junk",
        never_mark_spam=False,
        spam_policy={"labels": ["SPAM", "Reviewed"], "never_mark_spam": False},
    )
    result, calls, _ = _run_capturing(tmp_path, acct)
    junk = calls[1]
    assert junk["explicit_label_names"] == ["SPAM", "Reviewed"]
    assert junk["deliver_as_spam"] is False
    assert junk["never_mark_spam"] is False


def test_junk_empty_labels_list_is_explicit(tmp_path):
    acct = _account(spam_mailbox="Junk", spam_policy={"labels": []})
    result, calls, _ = _run_capturing(tmp_path, acct)
    junk = calls[1]
    assert junk["explicit_label_names"] == []
    assert junk["deliver_as_spam"] is False
    assert junk["never_mark_spam"] is True


# --- junk == primary ------------------------------------------------------------


def test_junk_equal_to_primary_drains_once_and_logs(tmp_path, caplog):
    acct = _account(spam_mailbox="INBOX")
    with caplog.at_level(logging.INFO, logger="fetcher.run"):
        result, calls, _ = _run_capturing(tmp_path, acct, junk_mailboxes=("INBOX",))
    assert result["error"] is None
    # Only the primary pass runs; the junk pass for the same mailbox is skipped.
    assert [c["mailbox"] for c in calls] == ["INBOX"]
    assert "skipping junk pass" in caplog.text


def test_junk_equal_to_primary_with_junk_labels_warns(tmp_path, caplog):
    acct = _account(spam_mailbox="INBOX", spam_policy={"labels": ["Reviewed"]})
    with caplog.at_level(logging.WARNING, logger="fetcher.run"):
        result, calls, _ = _run_capturing(tmp_path, acct, junk_mailboxes=("INBOX",))
    assert [c["mailbox"] for c in calls] == ["INBOX"]
    assert "is the primary mailbox" in caplog.text
    assert "labels/move settings are ignored" in caplog.text

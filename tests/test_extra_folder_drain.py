"""Extra-folder drain, archive move, and permanent Gmail rejection."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from googleapiclient.errors import HttpError

from fetcher.gmail_client import is_permanent_gmail_rejection
from fetcher.imap_client import FetchedMessage, ImapImportSession
from fetcher.run import _DeliverResult, _MailboxProcessResult, _process_mailbox, run_once
from fetcher.web_ui import _verify_configured_mailboxes


RAW = b"From: a@example.com\r\nMessage-ID: <m@x>\r\n\r\nbody"


def _http(status: int) -> HttpError:
    resp = MagicMock()
    resp.status = status
    resp.reason = "err"
    return HttpError(resp, b"{}")


def test_http_400_is_permanent_and_503_is_not():
    assert is_permanent_gmail_rejection(_http(400)) is True
    assert is_permanent_gmail_rejection(_http(503)) is False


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


def _ok_deliver():
    return _DeliverResult(
        first_gmail_id="gid",
        all_succeeded=True,
        any_imported=True,
        all_already_had=False,
        skip_entire_message=False,
        message_id_header="<m@x>",
    )


def test_run_once_skips_extra_folder_that_matches_primary_and_does_not_drain_junk_twice(tmp_path):
    cfg = _write_cfg(
        tmp_path,
        _account(
            extra_folders=[{"mailbox": "INBOX", "labels": ["INBOX"]}],
            check_spam_folder=True,
        ),
    )
    mock_imap = MagicMock()
    mock_imap.get_uid_validity.return_value = 1
    mock_imap.search_uids.return_value = []
    mock_imap.find_junk_mailbox.return_value = "INBOX"
    mock_imap.find_junk_mailboxes.return_value = ["INBOX"]
    mock_imap.__enter__.return_value = mock_imap
    mock_imap.__exit__.return_value = False
    with (
        patch("fetcher.run.ImapImportSession", return_value=mock_imap),
        patch("fetcher.run._deliver_to_gmail_destinations", return_value=_ok_deliver()),
    ):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is None
    assert mock_imap.select_mailbox.call_count == 1
    mock_imap.select_mailbox.assert_called_with("INBOX")


def test_junk_drain_honors_account_delete_after_import(tmp_path):
    """Junk follows the account leave-copy / delete setting like other folders."""
    cfg = _write_cfg(
        tmp_path,
        _account(delete_after_import=False, check_spam_folder=True, spam_mailbox="Junk"),
    )
    mock_imap = MagicMock()
    mock_imap.get_uid_validity.return_value = 1
    mock_imap.search_uids.return_value = []
    mock_imap.find_junk_mailbox.return_value = "Junk"
    mock_imap.find_junk_mailboxes.return_value = ["Junk"]
    mock_imap.__enter__.return_value = mock_imap
    mock_imap.__exit__.return_value = False
    calls: list[dict] = []

    def _capture_process_mailbox(**kwargs):
        calls.append(kwargs)
        return (
            _MailboxProcessResult(uid_validity=1),
            kwargs.get("gmail_contexts") or [],
        )

    with (
        patch("fetcher.run.ImapImportSession", return_value=mock_imap),
        patch("fetcher.run._process_mailbox", side_effect=_capture_process_mailbox),
    ):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is None
    assert len(calls) == 2
    primary, junk = calls
    assert primary["delete_after_import"] is False
    assert junk["mailbox"] == "Junk"
    assert junk["delete_after_import"] is False
    assert junk["only_new"] is True
    assert junk["deliver_as_spam"] is True


def test_run_once_drains_extra_then_junk(tmp_path):
    cfg = _write_cfg(
        tmp_path,
        _account(extra_folders=[{"mailbox": "Sent", "labels": ["INBOX", "Sent"]}]),
    )
    mock_imap = MagicMock()
    mock_imap.get_uid_validity.return_value = 1
    mock_imap.search_uids.return_value = []
    mock_imap.mailbox_exists.return_value = True
    mock_imap.find_junk_mailbox.return_value = "Junk"
    mock_imap.find_junk_mailboxes.return_value = ["Junk"]
    mock_imap.__enter__.return_value = mock_imap
    mock_imap.__exit__.return_value = False
    with patch("fetcher.run.ImapImportSession", return_value=mock_imap):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is None
    assert [c.args[0] for c in mock_imap.select_mailbox.call_args_list] == [
        "INBOX",
        "Sent",
        "Junk",
    ]


def test_run_once_drains_all_junk_candidates(tmp_path):
    """Empty \\Junk aliases must not hide a sibling Spam folder on later polls."""
    cfg = _write_cfg(tmp_path, _account(check_spam_folder=True))
    mock_imap = MagicMock()
    mock_imap.get_uid_validity.return_value = 1
    mock_imap.search_uids.return_value = []
    mock_imap.find_junk_mailboxes.return_value = ["Junk E-mail", "Spam"]
    mock_imap.__enter__.return_value = mock_imap
    mock_imap.__exit__.return_value = False
    with patch("fetcher.run.ImapImportSession", return_value=mock_imap):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is None
    assert [c.args[0] for c in mock_imap.select_mailbox.call_args_list] == [
        "INBOX",
        "Junk E-mail",
        "Spam",
    ]


def test_run_once_skips_archive_destination_listed_as_extra(tmp_path):
    cfg = _write_cfg(
        tmp_path,
        _account(
            delete_after_import=True,
            check_spam_folder=False,
            extra_folders=[
                {
                    "mailbox": "Sent",
                    "labels": ["Sent"],
                    "archive_mailbox": "Archive",
                },
                {"mailbox": "Archive", "labels": ["Archive"]},
            ],
        ),
    )
    mock_imap = MagicMock()
    mock_imap.get_uid_validity.return_value = 1
    mock_imap.search_uids.return_value = []
    mock_imap.mailbox_exists.return_value = True
    mock_imap.__enter__.return_value = mock_imap
    mock_imap.__exit__.return_value = False
    with patch("fetcher.run.ImapImportSession", return_value=mock_imap):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is None
    assert [c.args[0] for c in mock_imap.select_mailbox.call_args_list] == [
        "INBOX",
        "Sent",
    ]


def test_run_once_skips_junk_when_it_is_an_archive_destination(tmp_path):
    cfg = _write_cfg(
        tmp_path,
        _account(
            delete_after_import=True,
            check_spam_folder=True,
            folder_defaults={"archive_mailbox": "Junk"},
            extra_folders=[{"mailbox": "Sent", "labels": ["Sent"]}],
        ),
    )
    mock_imap = MagicMock()
    mock_imap.get_uid_validity.return_value = 1
    mock_imap.search_uids.return_value = []
    mock_imap.mailbox_exists.return_value = True
    mock_imap.find_junk_mailbox.return_value = "Junk"
    mock_imap.find_junk_mailboxes.return_value = ["Junk"]
    mock_imap.__enter__.return_value = mock_imap
    mock_imap.__exit__.return_value = False
    with patch("fetcher.run.ImapImportSession", return_value=mock_imap):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is None
    assert [c.args[0] for c in mock_imap.select_mailbox.call_args_list] == [
        "INBOX",
        "Sent",
    ]


def test_junk_fatal_error_warns_could_not_be_read_not_missing(tmp_path):
    cfg = _write_cfg(
        tmp_path,
        _account(spam_mailbox="Junk", check_spam_folder=True),
    )
    mock_imap = MagicMock()
    mock_imap.get_uid_validity.side_effect = [1, Exception("IMAP SELECT failed")]
    mock_imap.search_uids.return_value = []
    mock_imap.find_junk_mailbox.return_value = "Junk"
    mock_imap.find_junk_mailboxes.return_value = ["Junk"]
    mock_imap.__enter__.return_value = mock_imap
    mock_imap.__exit__.return_value = False
    with patch("fetcher.run.ImapImportSession", return_value=mock_imap):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is None
    warning = result.get("spam_folder_warning") or ""
    assert "could not be read" in warning
    assert "Junk" in warning
    assert "not found" not in warning.lower()


def test_junk_list_failure_warns_could_not_be_read_not_missing(tmp_path):
    cfg = _write_cfg(
        tmp_path,
        _account(spam_mailbox="Junk", check_spam_folder=True),
    )
    mock_imap = MagicMock()
    mock_imap.get_uid_validity.return_value = 1
    mock_imap.search_uids.return_value = []
    mock_imap.find_junk_mailbox.side_effect = Exception("LIST failed: NO")
    mock_imap.find_junk_mailboxes.side_effect = Exception("LIST failed: NO")
    mock_imap.__enter__.return_value = mock_imap
    mock_imap.__exit__.return_value = False
    with patch("fetcher.run.ImapImportSession", return_value=mock_imap):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is None
    warning = result.get("spam_folder_warning") or ""
    assert "could not be read" in warning
    assert "Junk" in warning
    assert "not found" not in warning.lower()
    assert [c.args[0] for c in mock_imap.select_mailbox.call_args_list] == ["INBOX"]


def test_run_once_drains_case_distinct_extra_even_if_primary_differs_only_by_case(
    tmp_path,
):
    cfg = _write_cfg(
        tmp_path,
        _account(
            mailbox="Work",
            extra_folders=[{"mailbox": "work", "labels": ["work"]}],
            check_spam_folder=False,
        ),
    )
    mock_imap = MagicMock()
    mock_imap.get_uid_validity.return_value = 1
    mock_imap.search_uids.return_value = []
    mock_imap.mailbox_exists.return_value = True
    mock_imap.__enter__.return_value = mock_imap
    mock_imap.__exit__.return_value = False
    with patch("fetcher.run.ImapImportSession", return_value=mock_imap):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is None
    assert [c.args[0] for c in mock_imap.select_mailbox.call_args_list] == [
        "Work",
        "work",
    ]


def test_run_once_still_skips_inbox_extra_when_primary_is_different_case(tmp_path):
    cfg = _write_cfg(
        tmp_path,
        _account(
            mailbox="INBOX",
            extra_folders=[{"mailbox": "inbox", "labels": ["INBOX"]}],
            check_spam_folder=False,
        ),
    )
    mock_imap = MagicMock()
    mock_imap.get_uid_validity.return_value = 1
    mock_imap.search_uids.return_value = []
    mock_imap.__enter__.return_value = mock_imap
    mock_imap.__exit__.return_value = False
    with patch("fetcher.run.ImapImportSession", return_value=mock_imap):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is None
    assert [c.args[0] for c in mock_imap.select_mailbox.call_args_list] == ["INBOX"]


def test_archive_move_replaces_delete():
    msg = FetchedMessage.from_raw(uid=3, uid_validity=1, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 1
    imap.search_uids.return_value = [3]
    imap.fetch_uid.return_value = msg
    state = MagicMock()
    state.get_last_processed_uid.return_value = None
    with patch("fetcher.run._deliver_to_gmail_destinations", return_value=_ok_deliver()):
        result, _ctx = _process_mailbox(
            imap=imap,
            mailbox="INBOX",
            state=state,
            account_id="isp1",
            gmail_accounts=[],
            config_dir=tmp_unused(),
            gmail_contexts=[(MagicMock(), "L", "INBOX", "UNREAD", "SPAM", ["k"])],
            delete_after_import=True,
            never_mark_spam=True,
            since_date=None,
            dry_run=False,
            only_new=True,
            archive_mailbox="Archive",
        )
    assert result.error is None
    imap.move_uid.assert_called_once_with(3, "Archive")
    imap.delete_uid.assert_not_called()
    assert result.deleted == 1


def test_archive_failure_stops_without_advancing_uid():
    msg = FetchedMessage.from_raw(uid=3, uid_validity=1, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 1
    imap.search_uids.return_value = [3]
    imap.fetch_uid.return_value = msg
    imap.move_uid.side_effect = Exception("NO [TRYCREATE]")
    state = MagicMock()
    with patch("fetcher.run._deliver_to_gmail_destinations", return_value=_ok_deliver()):
        result, _ctx = _process_mailbox(
            imap=imap,
            mailbox="INBOX",
            state=state,
            account_id="isp1",
            gmail_accounts=[],
            config_dir=tmp_unused(),
            gmail_contexts=[(MagicMock(), "L", "INBOX", "UNREAD", "SPAM", ["k"])],
            delete_after_import=True,
            never_mark_spam=True,
            since_date=None,
            dry_run=False,
            only_new=True,
            archive_mailbox="Archive",
        )
    assert result.error is not None
    assert "Archive move failed" in result.error
    assert result.imported == 1
    state.record_import.assert_called_once()
    state.set_last_processed_uid.assert_not_called()


def test_self_archive_does_not_delete():
    msg = FetchedMessage.from_raw(uid=3, uid_validity=1, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 1
    imap.search_uids.return_value = [3]
    imap.fetch_uid.return_value = msg
    state = MagicMock()
    with patch("fetcher.run._deliver_to_gmail_destinations", return_value=_ok_deliver()):
        result, _ctx = _process_mailbox(
            imap=imap,
            mailbox="Archive",
            state=state,
            account_id="isp1",
            gmail_accounts=[],
            config_dir=tmp_unused(),
            gmail_contexts=[(MagicMock(), "L", "INBOX", "UNREAD", "SPAM", ["k"])],
            delete_after_import=True,
            never_mark_spam=True,
            since_date=None,
            dry_run=False,
            only_new=True,
            archive_mailbox="Archive",
        )
    assert result.error is None
    assert result.imported == 1
    imap.move_uid.assert_not_called()
    imap.delete_uid.assert_not_called()
    assert result.deleted == 0


def test_copy_only_does_not_archive_or_delete():
    msg = FetchedMessage.from_raw(uid=3, uid_validity=1, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 1
    imap.search_uids.return_value = [3]
    imap.fetch_uid.return_value = msg
    state = MagicMock()
    with patch("fetcher.run._deliver_to_gmail_destinations", return_value=_ok_deliver()):
        result, _ctx = _process_mailbox(
            imap=imap,
            mailbox="INBOX",
            state=state,
            account_id="isp1",
            gmail_accounts=[],
            config_dir=tmp_unused(),
            gmail_contexts=[(MagicMock(), "L", "INBOX", "UNREAD", "SPAM", ["k"])],
            delete_after_import=False,
            never_mark_spam=True,
            since_date=None,
            dry_run=False,
            only_new=False,
            archive_mailbox="Archive",
        )
    assert result.error is None
    assert result.imported == 1
    imap.move_uid.assert_not_called()
    imap.delete_uid.assert_not_called()
    assert result.deleted == 0


def test_copy_all_stops_on_empty_import_even_if_gmail_id_present():
    msg = FetchedMessage.from_raw(uid=5, uid_validity=2, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 2
    imap.search_uids.return_value = [5]
    imap.fetch_uid.return_value = msg
    state = MagicMock()
    empty = _DeliverResult(
        first_gmail_id="gid-without-import",
        all_succeeded=True,
        any_imported=False,
        all_already_had=False,
        skip_entire_message=False,
        message_id_header="<m@x>",
    )
    with patch("fetcher.run._deliver_to_gmail_destinations", return_value=empty):
        result, _ctx = _process_mailbox(
            imap=imap,
            mailbox="INBOX",
            state=state,
            account_id="isp1",
            gmail_accounts=[],
            config_dir=tmp_unused(),
            gmail_contexts=[(MagicMock(), "L", "INBOX", "UNREAD", "SPAM", ["k"])],
            delete_after_import=False,
            never_mark_spam=True,
            since_date=None,
            dry_run=False,
            only_new=False,
        )
    assert result.error is not None
    assert "Empty Gmail import" in result.error
    assert result.imported == 0
    state.set_last_processed_uid.assert_not_called()


def test_copy_only_permanent_rejection_is_skipped_and_recorded_by_default():
    msg = FetchedMessage.from_raw(uid=9, uid_validity=4, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 4
    imap.search_uids.return_value = [9]
    imap.fetch_uid.return_value = msg
    state = MagicMock()
    rejected = _DeliverResult(
        first_gmail_id=None,
        all_succeeded=False,
        any_imported=False,
        all_already_had=False,
        skip_entire_message=False,
        message_id_header="<m@x>",
        permanent_rejection=True,
    )
    with patch("fetcher.run._deliver_to_gmail_destinations", return_value=rejected):
        result, _ctx = _process_mailbox(
            imap=imap,
            mailbox="INBOX",
            state=state,
            account_id="isp1",
            gmail_accounts=[],
            config_dir=tmp_unused(),
            gmail_contexts=[(MagicMock(), None, "INBOX", "UNREAD", "SPAM", ["k"])],
            delete_after_import=False,
            never_mark_spam=True,
            since_date=None,
            dry_run=False,
            only_new=False,
            failed_mailbox="Failed",
        )
    # Copy-only never moves: the rejection is persisted and the run continues.
    assert result.error is None
    assert result.rejected == 1
    imap.move_uid.assert_not_called()
    imap.delete_uid.assert_not_called()
    imap.ensure_mailbox_exists.assert_not_called()
    state.record_rejection.assert_called_once()


def test_copy_only_permanent_rejection_blocks_in_stop_mode():
    msg = FetchedMessage.from_raw(uid=9, uid_validity=4, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 4
    imap.search_uids.return_value = [9]
    imap.fetch_uid.return_value = msg
    state = MagicMock()
    rejected = _DeliverResult(
        first_gmail_id=None,
        all_succeeded=False,
        any_imported=False,
        all_already_had=False,
        skip_entire_message=False,
        message_id_header="<m@x>",
        permanent_rejection=True,
    )
    with patch("fetcher.run._deliver_to_gmail_destinations", return_value=rejected):
        result, _ctx = _process_mailbox(
            imap=imap,
            mailbox="INBOX",
            state=state,
            account_id="isp1",
            gmail_accounts=[],
            config_dir=tmp_unused(),
            gmail_contexts=[(MagicMock(), None, "INBOX", "UNREAD", "SPAM", ["k"])],
            delete_after_import=False,
            never_mark_spam=True,
            since_date=None,
            dry_run=False,
            only_new=False,
            failed_mailbox="Failed",
            on_permanent_rejection="stop",
        )
    assert result.error is not None
    assert "permanent" in result.error
    imap.move_uid.assert_not_called()
    state.record_rejection.assert_not_called()
    state.set_last_processed_uid.assert_not_called()


def test_permanent_rejection_moves_to_failed_and_advances_uid():
    msg = FetchedMessage.from_raw(uid=9, uid_validity=4, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 4
    imap.search_uids.return_value = [9]
    imap.fetch_uid.return_value = msg
    state = MagicMock()
    state.get_last_processed_uid.return_value = None
    rejected = _DeliverResult(
        first_gmail_id=None,
        all_succeeded=False,
        any_imported=False,
        all_already_had=False,
        skip_entire_message=False,
        message_id_header="<m@x>",
        permanent_rejection=True,
    )
    with patch("fetcher.run._deliver_to_gmail_destinations", return_value=rejected):
        result, _ctx = _process_mailbox(
            imap=imap,
            mailbox="INBOX",
            state=state,
            account_id="isp1",
            gmail_accounts=[],
            config_dir=tmp_unused(),
            gmail_contexts=[(MagicMock(), None, "INBOX", "UNREAD", "SPAM", ["k"])],
            delete_after_import=True,
            never_mark_spam=True,
            since_date=None,
            dry_run=False,
            only_new=True,
            failed_mailbox="Failed",
        )
    assert result.error is None
    imap.move_uid.assert_called_once_with(9, "Failed")
    state.set_last_processed_uid.assert_called_once()


def test_skip_entire_message_without_failed_folder_blocks_in_stop_mode():
    msg = FetchedMessage.from_raw(uid=11, uid_validity=5, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 5
    imap.search_uids.return_value = [11]
    imap.fetch_uid.return_value = msg
    state = MagicMock()
    state.get_last_processed_uid.return_value = None
    skipped = _DeliverResult(
        first_gmail_id=None,
        all_succeeded=False,
        any_imported=False,
        all_already_had=False,
        skip_entire_message=True,
        message_id_header="<m@x>",
        permanent_rejection=True,
    )
    with patch("fetcher.run._deliver_to_gmail_destinations", return_value=skipped):
        result, _ctx = _process_mailbox(
            imap=imap,
            mailbox="INBOX",
            state=state,
            account_id="isp1",
            gmail_accounts=[],
            config_dir=tmp_unused(),
            gmail_contexts=[(MagicMock(), None, "INBOX", "UNREAD", "SPAM", ["k"])],
            delete_after_import=True,
            never_mark_spam=True,
            since_date=None,
            dry_run=False,
            only_new=True,
            failed_mailbox=None,
            on_permanent_rejection="stop",
        )
    assert result.error is not None
    assert "no failed folder configured" in result.error
    imap.move_uid.assert_not_called()
    state.set_last_processed_uid.assert_not_called()


def test_skip_entire_message_without_failed_folder_is_skipped_by_default():
    msg = FetchedMessage.from_raw(uid=11, uid_validity=5, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 5
    imap.search_uids.return_value = [11]
    imap.fetch_uid.return_value = msg
    state = MagicMock()
    state.get_last_processed_uid.return_value = None
    skipped = _DeliverResult(
        first_gmail_id=None,
        all_succeeded=False,
        any_imported=False,
        all_already_had=False,
        skip_entire_message=True,
        message_id_header="<m@x>",
        permanent_rejection=True,
        rejection_reason="no usable From/Sender/Reply-To",
    )
    with patch("fetcher.run._deliver_to_gmail_destinations", return_value=skipped):
        result, _ctx = _process_mailbox(
            imap=imap,
            mailbox="INBOX",
            state=state,
            account_id="isp1",
            gmail_accounts=[],
            config_dir=tmp_unused(),
            gmail_contexts=[(MagicMock(), None, "INBOX", "UNREAD", "SPAM", ["k"])],
            delete_after_import=True,
            never_mark_spam=True,
            since_date=None,
            dry_run=False,
            only_new=True,
            failed_mailbox=None,
        )
    assert result.error is None
    assert result.rejected == 1
    assert result.imported == 0
    imap.move_uid.assert_not_called()
    state.record_rejection.assert_called_once()
    assert state.record_rejection.call_args.kwargs["reason"] == "no usable From/Sender/Reply-To"
    state.set_last_processed_uid.assert_called_once()


def test_transient_failure_does_not_move():
    msg = FetchedMessage.from_raw(uid=9, uid_validity=4, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 4
    imap.search_uids.return_value = [9]
    imap.fetch_uid.return_value = msg
    state = MagicMock()
    state.get_last_processed_uid.return_value = None
    rejected = _DeliverResult(
        first_gmail_id=None,
        all_succeeded=False,
        any_imported=False,
        all_already_had=False,
        skip_entire_message=False,
        message_id_header="<m@x>",
        permanent_rejection=False,
    )
    with patch("fetcher.run._deliver_to_gmail_destinations", return_value=rejected):
        result, _ctx = _process_mailbox(
            imap=imap,
            mailbox="INBOX",
            state=state,
            account_id="isp1",
            gmail_accounts=[],
            config_dir=tmp_unused(),
            gmail_contexts=[(MagicMock(), None, "INBOX", "UNREAD", "SPAM", ["k"])],
            delete_after_import=True,
            never_mark_spam=True,
            since_date=None,
            dry_run=False,
            only_new=True,
            failed_mailbox="Failed",
        )
    assert result.error
    assert "Incomplete Gmail delivery" in result.error
    imap.move_uid.assert_not_called()
    state.set_last_processed_uid.assert_not_called()


def test_delete_when_no_archive_mailbox():
    msg = FetchedMessage.from_raw(uid=2, uid_validity=1, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 1
    imap.search_uids.return_value = [2]
    imap.fetch_uid.return_value = msg
    state = MagicMock()
    with patch("fetcher.run._deliver_to_gmail_destinations", return_value=_ok_deliver()):
        _process_mailbox(
            imap=imap,
            mailbox="INBOX",
            state=state,
            account_id="isp1",
            gmail_accounts=[],
            config_dir=tmp_unused(),
            gmail_contexts=[(MagicMock(), None, "INBOX", "UNREAD", "SPAM", ["k"])],
            delete_after_import=True,
            never_mark_spam=True,
            since_date=None,
            dry_run=False,
            only_new=True,
        )
    imap.delete_uid.assert_called_once_with(2)
    imap.move_uid.assert_not_called()


def tmp_unused():
    from pathlib import Path

    return Path(".")


def test_save_rejects_unknown_folder(monkeypatch):
    class Sess:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def mailbox_exists(self, name):
            return name != "Nope"

    monkeypatch.setattr("fetcher.imap_client.ImapImportSession", lambda **kwargs: Sess())
    try:
        _verify_configured_mailboxes(
            host="imap.example.com",
            port=993,
            username="u",
            password="p",
            imap_cfg={
                "check_spam_folder": False,
                "extra_folders": [{"mailbox": "Nope", "labels": ["INBOX"]}],
            },
        )
    except ValueError as e:
        assert "Nope" in str(e)
    else:
        raise AssertionError("expected ValueError")


def test_move_uses_move_when_advertised():
    sess = ImapImportSession("h", 993, "u", "p")
    conn = MagicMock()
    sess._conn = conn
    sess._readonly = False
    sess._supports_move = True
    conn.uid.return_value = ("OK", [b""])
    sess.move_uid(8, "Archive")
    conn.uid.assert_called_with("MOVE", "8", "Archive")
    assert sess._readonly is False


def test_move_falls_back_to_copy_with_uid_expunge():
    sess = ImapImportSession("h", 993, "u", "p")
    conn = MagicMock()
    sess._conn = conn
    sess._readonly = False
    sess._supports_move = False
    sess._supports_uidplus = True
    conn.uid.side_effect = [
        ("OK", [b"[COPYUID 1 8 99]"]),  # COPY
        ("OK", [b""]),  # STORE
        ("OK", [b""]),  # UID EXPUNGE
    ]
    sess.move_uid(8, "Archive")
    kinds = [c.args[0] for c in conn.uid.call_args_list]
    assert kinds == ["COPY", "STORE", "EXPUNGE"]
    assert conn.uid.call_args_list[2].args[1] == "8"
    conn.expunge.assert_not_called()
    assert sess._readonly is False


def test_delete_uid_keeps_writable_select_state():
    sess = ImapImportSession("h", 993, "u", "p")
    conn = MagicMock()
    sess._conn = conn
    sess._readonly = False
    sess._supports_uidplus = True
    conn.uid.side_effect = [
        ("OK", [b""]),  # STORE
        ("OK", [b""]),  # UID EXPUNGE
    ]
    sess.delete_uid(8)
    assert sess._readonly is False


def test_move_fallback_raises_when_store_fails():
    sess = ImapImportSession("h", 993, "u", "p")
    conn = MagicMock()
    sess._conn = conn
    sess._readonly = False
    sess._supports_move = False
    sess._supports_uidplus = True
    conn.uid.side_effect = [("OK", [b""]), ("NO", [b"denied"])]
    try:
        sess.move_uid(8, "Archive")
    except Exception as e:
        assert "STORE" in str(e)
    else:
        raise AssertionError("expected STORE failure")
    assert [c.args[0] for c in conn.uid.call_args_list] == ["COPY", "STORE"]
    conn.expunge.assert_not_called()


def test_move_fallback_undoes_copyuid_when_store_fails():
    sess = ImapImportSession("h", 993, "u", "p")
    conn = MagicMock()
    sess._conn = conn
    sess._readonly = False
    sess._supports_move = False
    sess._supports_uidplus = True
    sess.mailbox = "INBOX"
    conn.uid.side_effect = [
        ("OK", [b"[COPYUID 1 8 42]"]),  # COPY
        ("NO", [b"denied"]),  # STORE on source
        ("OK", [b""]),  # STORE \\Deleted on dest copy
        ("OK", [b""]),  # UID EXPUNGE dest copy
    ]
    conn.select.return_value = ("OK", [b"1"])
    try:
        sess.move_uid(8, "Archive")
    except Exception as e:
        assert "STORE" in str(e)
    else:
        raise AssertionError("expected STORE failure")
    # Source STORE failed; dest copy 42 was deleted to avoid a retry duplicate.
    assert ("STORE", "42", "+FLAGS", "\\Deleted") in [
        c.args for c in conn.uid.call_args_list
    ]
    assert ("EXPUNGE", "42") in [c.args for c in conn.uid.call_args_list]


def test_uid_expunge_without_uidplus_requires_sole_deleted():
    sess = ImapImportSession("h", 993, "u", "p")
    conn = MagicMock()
    sess._conn = conn
    sess._readonly = False
    sess._supports_uidplus = False
    conn.uid.side_effect = [
        ("OK", [b"8 9"]),  # SEARCH DELETED
        ("OK", [b""]),  # clear \\Deleted on target
    ]
    try:
        sess._uid_expunge(8)
    except Exception as e:
        assert "other" in str(e).lower() or "UIDPLUS" in str(e)
    else:
        raise AssertionError("expected unsafe EXPUNGE error")
    conn.expunge.assert_not_called()
    assert ("STORE", "8", "-FLAGS", "\\Deleted") in [
        c.args for c in conn.uid.call_args_list
    ]


def test_store_deleted_preflights_before_flag_without_uidplus():
    """Without UIDPLUS, do not mark the target \\Deleted when others are already deleted."""
    sess = ImapImportSession("h", 993, "u", "p")
    conn = MagicMock()
    sess._conn = conn
    sess._readonly = False
    sess._supports_uidplus = False
    conn.uid.return_value = ("OK", [b"3 4"])
    try:
        sess._store_deleted_and_expunge(8)
    except Exception as e:
        assert "other" in str(e).lower() or "UIDPLUS" in str(e)
    else:
        raise AssertionError("expected unsafe EXPUNGE error")
    assert [c.args[0] for c in conn.uid.call_args_list] == ["SEARCH"]
    conn.expunge.assert_not_called()


def test_delete_uid_without_uidplus_preflight_then_expunge():
    sess = ImapImportSession("h", 993, "u", "p")
    conn = MagicMock()
    sess._conn = conn
    sess._readonly = False
    sess._supports_uidplus = False
    conn.uid.side_effect = [
        ("OK", [b""]),  # preflight SEARCH DELETED
        ("OK", [b""]),  # STORE +FLAGS
        ("OK", [b"8"]),  # post-STORE SEARCH DELETED inside _uid_expunge
    ]
    conn.expunge.return_value = ("OK", [b""])
    sess.delete_uid(8)
    kinds = [c.args[0] for c in conn.uid.call_args_list]
    assert kinds == ["SEARCH", "STORE", "SEARCH"]
    assert conn.uid.call_args_list[1].args[1:] == ("8", "+FLAGS", "\\Deleted")
    conn.expunge.assert_called_once()


def test_whitespace_primary_and_extra_with_same_wire_name_drain_once(tmp_path):
    """Primary ' Work ' and extra 'Work' are one server mailbox; do not drain it twice."""
    cfg = _write_cfg(
        tmp_path,
        _account(
            mailbox=" Work ",
            extra_folders=[{"mailbox": "Work", "labels": ["Work"]}],
            check_spam_folder=False,
        ),
    )
    mock_imap = MagicMock()
    mock_imap.get_uid_validity.return_value = 1
    mock_imap.search_uids.return_value = []
    mock_imap.__enter__.return_value = mock_imap
    mock_imap.__exit__.return_value = False
    with (
        patch("fetcher.run.ImapImportSession", return_value=mock_imap),
        patch("fetcher.run._deliver_to_gmail_destinations", return_value=_ok_deliver()),
    ):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is None
    # The primary's exact configured name is what the session is given (and keys state);
    # the extra is recognized as the same mailbox and skipped.
    assert mock_imap.select_mailbox.call_count == 1
    mock_imap.select_mailbox.assert_called_with(" Work ")

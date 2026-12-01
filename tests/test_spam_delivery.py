"""ISP junk → Gmail Spam delivery mode."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from fetcher.gmail_client import import_message
from fetcher.run import _deliver_to_gmail_destinations


def _ctx(*dest_keys: str):
    keys = list(dest_keys) if dest_keys else ["gmail:a@example.com"]
    return (MagicMock(name="service"), "LBL", "INBOX", "UNREAD", "SPAM", keys)


RAW = b"From: spam@example.com\r\nMessage-ID: <spam1@example.com>\r\n\r\nbody"
HASH = "spamhash1"


@patch("fetcher.run.import_message", return_value="gid-spam")
@patch("fetcher.run.gmail_has_message_with_id", return_value=False)
def test_deliver_as_spam_uses_spam_label_no_user_label(mock_has, mock_import):
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com")],
        raw=RAW,
        uid=7,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=False,  # primary setting; spam path forces True
        mark_unread=True,
        deliver_as_spam=True,
    )
    assert result.all_succeeded is True
    assert result.any_imported is True
    mock_import.assert_called_once()
    kwargs = mock_import.call_args.kwargs
    assert kwargs["deliver_as_spam"] is True
    assert kwargs["never_mark_spam"] is True
    assert kwargs["label_ids"] == []
    assert kwargs["spam_label_id"] == "SPAM"


@patch("fetcher.gmail_client._execute_with_backoff")
def test_import_message_spam_omits_inbox(mock_exec):
    mock_exec.side_effect = lambda fn: fn()
    service = MagicMock()
    service.users.return_value.messages.return_value.import_.return_value.execute.return_value = {
        "id": "g1"
    }
    import_message(
        service,
        "me",
        RAW,
        label_ids=[],
        inbox_label_id="INBOX",
        unread_label_id="UNREAD",
        spam_label_id="SPAM",
        mark_unread=True,
        never_mark_spam=True,
        deliver_as_spam=True,
    )
    call_kwargs = service.users.return_value.messages.return_value.import_.call_args.kwargs
    label_ids = call_kwargs["body"]["labelIds"]
    assert "SPAM" in label_ids
    assert "INBOX" not in label_ids
    assert "UNREAD" in label_ids
    assert call_kwargs["neverMarkSpam"] is True


@patch("fetcher.gmail_client._execute_with_backoff")
def test_import_message_normal_adds_inbox(mock_exec):
    mock_exec.side_effect = lambda fn: fn()
    service = MagicMock()
    service.users.return_value.messages.return_value.import_.return_value.execute.return_value = {
        "id": "g2"
    }
    import_message(
        service,
        "me",
        RAW,
        label_ids=["LBL"],
        inbox_label_id="INBOX",
        unread_label_id="UNREAD",
        mark_unread=True,
        never_mark_spam=True,
        deliver_as_spam=False,
    )
    call_kwargs = service.users.return_value.messages.return_value.import_.call_args.kwargs
    label_ids = call_kwargs["body"]["labelIds"]
    assert "INBOX" in label_ids
    assert "LBL" in label_ids
    assert "SPAM" not in label_ids
    assert call_kwargs["processForCalendar"] is True


@patch("fetcher.gmail_client._execute_with_backoff")
def test_import_message_explicit_labels_omit_inbox(mock_exec):
    mock_exec.side_effect = lambda fn: fn()
    service = MagicMock()
    service.users.return_value.messages.return_value.import_.return_value.execute.return_value = {
        "id": "g3"
    }
    import_message(
        service,
        "me",
        RAW,
        label_ids=["SentLabel"],
        inbox_label_id="INBOX",
        unread_label_id="UNREAD",
        mark_unread=False,
        never_mark_spam=True,
        explicit_labels=True,
        process_for_calendar=False,
    )
    call_kwargs = service.users.return_value.messages.return_value.import_.call_args.kwargs
    label_ids = call_kwargs["body"]["labelIds"]
    assert label_ids == ["SentLabel"]
    assert "INBOX" not in label_ids
    assert call_kwargs["processForCalendar"] is False

"""ISP junk → Gmail Spam delivery mode."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from googleapiclient.errors import HttpError

from fetcher.gmail_client import import_message
from fetcher.run import _deliver_to_gmail_destinations


def _ctx(*dest_keys: str):
    keys = list(dest_keys) if dest_keys else ["gmail:a@example.com"]
    return (MagicMock(name="service"), "LBL", "INBOX", "UNREAD", "SPAM", keys)


def _http(status: int) -> HttpError:
    resp = MagicMock()
    resp.status = status
    resp.reason = "err"
    return HttpError(resp, b"{}")


RAW = b"From: spam@example.com\r\nMessage-ID: <spam1@example.com>\r\n\r\nbody"
HASH = "spamhash1"


@patch("fetcher.run.import_message", return_value="gid-spam")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_deliver_as_spam_uses_spam_label_no_user_label(mock_has, mock_import):
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com")],
        raw=RAW,
        uid=7,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=False,  # resolved per-folder value is honored
        mark_unread=True,
        deliver_as_spam=True,
    )
    assert result.all_succeeded is True
    assert result.any_imported is True
    mock_import.assert_called_once()
    kwargs = mock_import.call_args.kwargs
    assert kwargs["deliver_as_spam"] is True
    assert kwargs["never_mark_spam"] is False
    assert kwargs["label_ids"] == []
    assert kwargs["spam_label_id"] == "SPAM"


@patch("fetcher.run.import_message", return_value="gid-spam-lbl")
@patch("fetcher.run._ensure_label", side_effect=lambda service, name, **kwargs: name)
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_explicit_spam_label_honors_never_mark_spam_false(
    mock_has, mock_ensure, mock_import
):
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com")],
        raw=RAW,
        uid=8,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=False,
        mark_unread=True,
        explicit_label_names=["SPAM"],
    )
    assert result.all_succeeded is True
    kwargs = mock_import.call_args.kwargs
    assert kwargs["never_mark_spam"] is False
    assert kwargs["label_ids"] == ["SPAM"]
    assert kwargs["explicit_labels"] is True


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
    # import_message's own fallback is now off; callers pass the resolved policy.
    assert call_kwargs["processForCalendar"] is False


@patch("fetcher.gmail_client._execute_with_backoff")
def test_import_message_explicit_process_for_calendar_true(mock_exec):
    mock_exec.side_effect = lambda fn: fn()
    service = MagicMock()
    service.users.return_value.messages.return_value.import_.return_value.execute.return_value = {
        "id": "g2b"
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
        process_for_calendar=True,
    )
    call_kwargs = service.users.return_value.messages.return_value.import_.call_args.kwargs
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


@patch("fetcher.run.import_message")
@patch("fetcher.run._label_ids_for_names", side_effect=_http(400))
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_label_setup_400_is_not_permanent_rejection(mock_has, mock_labels, mock_import):
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com")],
        raw=RAW,
        uid=7,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        explicit_label_names=["Bad/Label"],
    )
    assert result.all_succeeded is False
    assert result.permanent_rejection is False
    mock_import.assert_not_called()


@patch("fetcher.run._ensure_label")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_sent_resolves_as_system_label_not_create(mock_has, mock_ensure):
    from fetcher.run import _label_ids_for_names

    mock_ensure.side_effect = lambda service, name, **kwargs: name
    ids = _label_ids_for_names(
        MagicMock(),
        ["INBOX", "Sent"],
        inbox_id="INBOX",
        spam_id="SPAM",
    )
    assert ids == ["INBOX", "SENT"]
    mock_ensure.assert_called_once()
    assert mock_ensure.call_args.args == (mock_ensure.call_args.args[0], "SENT")
    assert mock_ensure.call_args.kwargs.get("cache") is None


def test_ensure_label_matches_system_sent_case_insensitive_without_create():
    from fetcher.run import _ensure_label

    service = MagicMock()
    service.users.return_value.labels.return_value.list.return_value.execute.return_value = {
        "labels": [
            {"id": "SENT", "name": "SENT", "type": "system"},
            {"id": "Label_1", "name": "ISP Mail", "type": "user"},
        ]
    }
    assert _ensure_label(service, "Sent") == "SENT"
    service.users.return_value.labels.return_value.create.assert_not_called()


def test_ensure_label_cache_lists_once_and_reuses_id():
    from fetcher.run import _GmailLabelCache, _ensure_label

    cache = _GmailLabelCache()
    service = MagicMock()
    service.users.return_value.labels.return_value.list.return_value.execute.return_value = {
        "labels": [{"id": "Label_9", "name": "Projects", "type": "user"}]
    }
    assert _ensure_label(service, "Projects", cache=cache) == "Label_9"
    assert _ensure_label(service, "projects", cache=cache) == "Label_9"
    service.users.return_value.labels.return_value.list.assert_called_once()
    service.users.return_value.labels.return_value.create.assert_not_called()


@patch("fetcher.run.import_message", return_value="gid")
@patch("fetcher.run._label_ids_for_names")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_pre_resolved_label_ids_skip_per_message_resolve(
    mock_has, mock_resolve, mock_import
):
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com")],
        raw=RAW,
        uid=7,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        explicit_label_names=["Projects"],
        explicit_label_ids_by_dest=[["Label_9"]],
    )
    assert result.all_succeeded is True
    mock_resolve.assert_not_called()
    assert mock_import.call_args.kwargs["label_ids"] == ["Label_9"]


@patch("fetcher.run.import_message", return_value="gid")
@patch("fetcher.run._ensure_label")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_deliver_sent_label_does_not_call_create_path_with_title_case(
    mock_has, mock_ensure, mock_import
):
    mock_ensure.side_effect = lambda service, name, **kwargs: name
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com")],
        raw=RAW,
        uid=7,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        explicit_label_names=["Sent"],
    )
    assert result.all_succeeded is True
    mock_ensure.assert_called_once()
    assert mock_ensure.call_args.args[1] == "SENT"
    assert mock_import.call_args.kwargs["label_ids"] == ["SENT"]
    assert mock_import.call_args.kwargs["explicit_labels"] is True


@patch("fetcher.run.import_message", side_effect=_http(400))
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_import_400_is_permanent_rejection(mock_has, mock_import):
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com")],
        raw=RAW,
        uid=7,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        deliver_as_spam=True,
    )
    assert result.all_succeeded is False
    assert result.permanent_rejection is True
    mock_import.assert_called_once()

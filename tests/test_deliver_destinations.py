"""Delivery must confirm every Gmail destination before skip/delete."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from googleapiclient.errors import HttpError

from fetcher.gmail_client import SkipMessageError
from fetcher.run import (
    _deliver_to_gmail_destinations,
    gmail_destination_identities,
    gmail_destination_identity,
)
from fetcher.state import StateStore


def _ctx(*dest_keys: str):
    keys = list(dest_keys) if dest_keys else ["gmail:a@example.com"]
    return (MagicMock(name="service"), "LBL", "INBOX", "UNREAD", "SPAM", keys)


def _http(status: int) -> HttpError:
    resp = MagicMock()
    resp.status = status
    resp.reason = "err"
    return HttpError(resp, b"{}")


RAW = b"From: a@example.com\r\nMessage-ID: <m1@example.com>\r\n\r\nbody"
RAW_NO_MID = b"From: a@example.com\r\n\r\nbody"
HASH = "abc123hash"


@patch("fetcher.run.import_message", return_value="gid-new")
@patch("fetcher.run.find_gmail_message_id_by_rfc822")
def test_imports_missing_destination_even_if_other_already_has(mock_has, mock_import):
    # Dest 0 already has it; dest 1 does not — must import to dest 1, not treat as skip-all.
    mock_has.side_effect = ["gid-a", None]
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com"), _ctx("gmail:b@example.com")],
        raw=RAW,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
    )
    assert result.all_succeeded is True
    assert result.all_already_had is False
    assert result.any_imported is True
    assert mock_import.call_count == 1


@patch("fetcher.run.import_message")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value="gid-existing")
def test_all_destinations_already_had(mock_has, mock_import):
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx(), _ctx("gmail:b@example.com")],
        raw=RAW,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
    )
    assert result.all_already_had is True
    assert result.all_succeeded is True
    assert result.any_imported is False
    mock_import.assert_not_called()


@patch("fetcher.run.add_labels_to_message")
@patch("fetcher.run._ensure_label", side_effect=lambda service, name, **kwargs: f"id:{name}")
@patch("fetcher.run.import_message")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value="gid-existing")
def test_explicit_labels_applied_when_already_in_gmail(
    mock_find, mock_import, mock_ensure, mock_add
):
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com")],
        raw=RAW,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        explicit_label_names=["Projects", "INBOX"],
    )
    assert result.all_succeeded is True
    assert result.all_already_had is True
    assert result.any_imported is False
    mock_import.assert_not_called()
    mock_add.assert_called_once()
    assert mock_add.call_args.args[2] == "gid-existing"
    assert mock_add.call_args.args[3] == ["id:Projects", "INBOX"]


@patch("fetcher.run.add_labels_to_message")
@patch("fetcher.run._ensure_label", side_effect=lambda service, name, **kwargs: f"id:{name}")
@patch("fetcher.run.import_message")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_explicit_labels_applied_from_hash_delivery_id(
    mock_find, mock_import, mock_ensure, mock_add, tmp_path
):
    store = StateStore(tmp_path / "state.db")
    store.connect()
    store.record_hash_delivery(HASH, "gmail:a@example.com", "gid-from-hash", account_id="isp1")

    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com")],
        raw=RAW_NO_MID,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        state=store,
        explicit_label_names=["ArchiveFolder"],
    )
    assert result.all_succeeded is True
    assert result.all_already_had is True
    mock_import.assert_not_called()
    mock_add.assert_called_once()
    assert mock_add.call_args.args[2] == "gid-from-hash"
    assert mock_add.call_args.args[3] == ["id:ArchiveFolder"]
    store.close()


@patch("fetcher.run.add_labels_to_message", side_effect=_http(503))
@patch("fetcher.run.import_message")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value="gid-existing")
def test_add_labels_transient_failure_is_incomplete_not_already_had(
    mock_find, mock_import, mock_add
):
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com")],
        raw=RAW,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        explicit_label_names=["Projects"],
        explicit_label_ids_by_dest=[["Label_9"]],
    )
    assert result.all_succeeded is False
    assert result.all_already_had is False
    assert result.permanent_rejection is False
    mock_import.assert_not_called()
    mock_add.assert_called_once()


@patch("fetcher.run.add_labels_to_message", side_effect=_http(400))
@patch("fetcher.run.import_message")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value="gid-existing")
def test_add_labels_400_on_already_present_soft_skips(mock_find, mock_import, mock_add):
    """Already-in-Gmail + modify 400 must not quarantine; mail was never re-imported."""
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com")],
        raw=RAW,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        explicit_label_names=["Projects"],
        explicit_label_ids_by_dest=[["Label_9"]],
    )
    assert result.all_succeeded is True
    assert result.all_already_had is True
    assert result.permanent_rejection is False
    mock_import.assert_not_called()
    mock_add.assert_called_once()


@patch("fetcher.run.import_message", return_value="gid")
@patch(
    "fetcher.run._resolve_explicit_label_ids_by_dest",
    side_effect=_http(503),
)
@patch(
    "fetcher.run._ensure_label",
    side_effect=lambda service, name, **kwargs: f"id:{name}",
)
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_process_mailbox_continues_when_label_preresolve_is_transient(
    mock_find, mock_ensure, mock_preresolve, mock_import
):
    from fetcher.imap_client import FetchedMessage
    from fetcher.run import _process_mailbox

    raw1 = b"From: a@example.com\r\nMessage-ID: <a1@example.com>\r\n\r\nbody"
    raw2 = b"From: a@example.com\r\nMessage-ID: <a2@example.com>\r\n\r\nbody"
    msg1 = FetchedMessage.from_raw(uid=1, uid_validity=1, raw=raw1)
    msg2 = FetchedMessage.from_raw(uid=2, uid_validity=1, raw=raw2)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 1
    imap.search_uids.return_value = [1, 2]
    imap.fetch_uid.side_effect = [msg1, msg2]
    state = MagicMock()
    state.get_last_processed_uid.return_value = None
    state.get_delivered_gmail_id.return_value = None
    result, _contexts = _process_mailbox(
        imap=imap,
        mailbox="Sent",
        state=state,
        account_id="isp1",
        gmail_accounts=[],
        config_dir=MagicMock(),
        gmail_contexts=[_ctx("gmail:a@example.com")],
        delete_after_import=False,
        never_mark_spam=True,
        since_date=None,
        dry_run=False,
        only_new=True,
        explicit_label_names=["Projects"],
    )
    assert result.error is None
    assert result.imported == 2
    assert mock_preresolve.call_count == 1
    assert mock_import.call_count == 2
    assert mock_ensure.call_count >= 1


@patch("fetcher.run.import_message")
@patch(
    "fetcher.run._resolve_explicit_label_ids_by_dest",
    side_effect=_http(400),
)
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_process_mailbox_stops_when_label_preresolve_is_permanent(
    mock_find, mock_preresolve, mock_import
):
    from fetcher.imap_client import FetchedMessage
    from fetcher.run import _process_mailbox

    msg = FetchedMessage.from_raw(uid=1, uid_validity=1, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 1
    imap.search_uids.return_value = [1, 2]
    imap.fetch_uid.return_value = msg
    state = MagicMock()
    state.get_last_processed_uid.return_value = None
    result, _contexts = _process_mailbox(
        imap=imap,
        mailbox="Sent",
        state=state,
        account_id="isp1",
        gmail_accounts=[],
        config_dir=MagicMock(),
        gmail_contexts=[_ctx("gmail:a@example.com")],
        delete_after_import=False,
        never_mark_spam=True,
        since_date=None,
        dry_run=False,
        only_new=True,
        explicit_label_names=["Bad/Label"],
    )
    assert result.error is not None
    assert "label setup failed" in result.error
    assert result.imported == 0
    mock_import.assert_not_called()
    mock_preresolve.assert_called_once()


@patch("fetcher.run._remove_from_source")
@patch("fetcher.run.add_labels_to_message", side_effect=_http(503))
@patch(
    "fetcher.run._ensure_label",
    side_effect=lambda service, name, **kwargs: f"id:{name}",
)
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value="gid-existing")
def test_process_mailbox_keeps_source_when_label_apply_fails(
    mock_find, mock_ensure, mock_add, mock_remove
):
    from fetcher.imap_client import FetchedMessage
    from fetcher.run import _process_mailbox

    msg = FetchedMessage.from_raw(uid=10, uid_validity=1, raw=RAW)
    imap = MagicMock()
    imap.get_uid_validity.return_value = 1
    imap.search_uids.return_value = [10]
    imap.fetch_uid.return_value = msg
    state = MagicMock()
    state.get_last_processed_uid.return_value = None
    result, _contexts = _process_mailbox(
        imap=imap,
        mailbox="Sent",
        state=state,
        account_id="isp1",
        gmail_accounts=[],
        config_dir=MagicMock(),
        gmail_contexts=[_ctx("gmail:a@example.com")],
        delete_after_import=True,
        never_mark_spam=True,
        since_date=None,
        dry_run=False,
        only_new=True,
        archive_mailbox="Archive",
        explicit_label_names=["Projects"],
    )
    assert result.error is not None
    assert "Incomplete Gmail delivery" in result.error
    mock_remove.assert_not_called()
    state.set_last_processed_uid.assert_not_called()
    imap.move_uid.assert_not_called()
    imap.delete_uid.assert_not_called()


@patch("fetcher.run.add_labels_to_message")
@patch("fetcher.run.import_message")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_explicit_labels_skip_apply_when_existing_id_unknown(
    mock_find, mock_import, mock_add, tmp_path
):
    store = StateStore(tmp_path / "state.db")
    store.connect()
    store.record_hash_delivery(
        HASH, "gmail:a@example.com", "already-present", account_id="isp1"
    )

    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com")],
        raw=RAW_NO_MID,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        state=store,
        explicit_label_names=["Projects"],
    )
    assert result.all_succeeded is True
    assert result.all_already_had is True
    mock_import.assert_not_called()
    mock_add.assert_not_called()
    store.close()


@patch("fetcher.run.import_message", return_value="gid")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_partial_failure_does_not_claim_success(mock_has, mock_import):
    mock_import.side_effect = [Exception("boom")]
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx(), _ctx("gmail:b@example.com")],
        raw=RAW,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
    )
    assert result.all_succeeded is False
    assert result.all_already_had is False


@patch("fetcher.run.import_message", return_value="gid")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_without_message_id_imports_when_no_hash_delivery(mock_has, mock_import):
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx()],
        raw=RAW_NO_MID,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
    )
    mock_has.assert_not_called()
    assert result.all_already_had is False
    assert result.any_imported is True


@patch("fetcher.run.import_message", return_value="gid-new")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_hash_delivery_skips_known_dest_imports_new_dest(mock_has, mock_import, tmp_path):
    store = StateStore(tmp_path / "state.db")
    store.connect()
    store.record_hash_delivery(HASH, "gmail:a@example.com", "gid-old", account_id="isp1")

    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com"), _ctx("gmail:b@example.com")],
        raw=RAW_NO_MID,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        state=store,
    )
    assert result.all_succeeded is True
    assert result.all_already_had is False
    assert result.any_imported is True
    assert mock_import.call_count == 1
    assert store.has_delivered_hash_to(HASH, "gmail:a@example.com", account_id="isp1")
    assert store.has_delivered_hash_to(HASH, "gmail:b@example.com", account_id="isp1")
    store.close()


@patch("fetcher.run.import_message")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_hash_delivery_makes_retry_without_message_id_idempotent(
    mock_has, mock_import, tmp_path
):
    store = StateStore(tmp_path / "state.db")
    store.connect()
    store.record_hash_delivery(HASH, "gmail:a@example.com", "gid", account_id="isp1")

    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com")],
        raw=RAW_NO_MID,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        state=store,
    )
    assert result.all_already_had is True
    assert result.any_imported is False
    mock_import.assert_not_called()
    store.close()


@patch("fetcher.run.import_message", return_value="gid-a")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_partial_success_records_dest_so_retry_skips_it(mock_has, mock_import, tmp_path):
    store = StateStore(tmp_path / "state.db")
    store.connect()
    mock_import.side_effect = ["gid-a", Exception("boom")]

    first = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com"), _ctx("gmail:b@example.com")],
        raw=RAW_NO_MID,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        state=store,
    )
    assert first.all_succeeded is False
    assert store.has_delivered_hash_to(HASH, "gmail:a@example.com", account_id="isp1")
    assert not store.has_delivered_hash_to(HASH, "gmail:b@example.com", account_id="isp1")

    mock_import.reset_mock()
    mock_import.side_effect = ["gid-b"]
    second = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com"), _ctx("gmail:b@example.com")],
        raw=RAW_NO_MID,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        state=store,
    )
    assert second.all_succeeded is True
    assert second.any_imported is True
    assert mock_import.call_count == 1
    assert store.has_delivered_hash_to(HASH, "gmail:b@example.com", account_id="isp1")
    store.close()


def test_gmail_destination_identity_uses_email_not_filename(tmp_path):
    token = tmp_path / "token2.json"
    token.write_text(json.dumps({"refresh_token": "rt-same"}), encoding="utf-8")
    service = MagicMock()
    service.users().getProfile().execute.return_value = {
        "emailAddress": "New.User@Example.com"
    }
    assert gmail_destination_identity(service, token) == "gmail:new.user@example.com"
    aliases = gmail_destination_identities(service, token)
    assert aliases[0] == "gmail:new.user@example.com"
    assert any(a.startswith("oauth:") for a in aliases)


def test_reused_token_filename_does_not_inherit_prior_account_history(tmp_path):
    """Old account's hash records under a filename must not skip for a new Gmail user."""
    store = StateStore(tmp_path / "state.db")
    store.connect()
    # Legacy path-keyed history from the previous owner of token2.json
    store.record_hash_delivery(HASH, "token2.json", "gid-old", account_id="isp1")
    store.record_hash_delivery(HASH, "gmail:old@example.com", "gid-old", account_id="isp1")

    with (
        patch("fetcher.run.import_message", return_value="gid-new") as mock_import,
        patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None),
    ):
        result = _deliver_to_gmail_destinations(
            gmail_contexts=[_ctx("gmail:new@example.com")],
            raw=RAW_NO_MID,
            uid=10,
            account_id="isp1",
            message_hash=HASH,
            never_mark_spam=True,
            mark_unread=True,
            state=store,
        )
    assert result.any_imported is True
    assert mock_import.call_count == 1
    assert store.has_delivered_hash_to(HASH, "gmail:new@example.com", account_id="isp1")
    store.close()


def test_clear_hash_deliveries_for_destinations(tmp_path):
    store = StateStore(tmp_path / "state.db")
    store.connect()
    store.record_hash_delivery(HASH, "gmail:old@example.com", "gid", account_id="isp1")
    store.record_hash_delivery(HASH, "token2.json", "gid", account_id="isp1")
    store.record_hash_delivery(HASH, "gmail:keep@example.com", "gid", account_id="isp1")
    removed = store.clear_hash_deliveries_for_destinations(
        {"gmail:old@example.com", "token2.json"}
    )
    assert removed == 2
    assert not store.has_delivered_hash_to(HASH, "gmail:old@example.com", account_id="isp1")
    assert store.has_delivered_hash_to(HASH, "gmail:keep@example.com", account_id="isp1")
    store.close()


def test_oauth_fingerprint_fallback_when_profile_unavailable(tmp_path):
    token = tmp_path / "token2.json"
    token.write_text(json.dumps({"refresh_token": "rt-secret-1"}), encoding="utf-8")
    service = MagicMock()
    service.users().getProfile().execute.side_effect = RuntimeError("offline")
    key = gmail_destination_identity(service, token)
    assert key.startswith("oauth:")
    # Different refresh token → different identity (reused filename, new account).
    token.write_text(json.dumps({"refresh_token": "rt-secret-2"}), encoding="utf-8")
    key2 = gmail_destination_identity(service, token)
    assert key2.startswith("oauth:")
    assert key2 != key


def test_profile_failure_alias_does_not_reimport_after_success(tmp_path):
    """
    Success under gmail:+oauth: must still skip when a later run only has oauth:
    (transient getProfile failure), and vice versa after recovery.
    """
    store = StateStore(tmp_path / "state.db")
    store.connect()
    email_key = "gmail:user@example.com"
    oauth_key = "oauth:deadbeefcafebabe0123456789abcdef"

    with (
        patch("fetcher.run.import_message", return_value="gid-1") as mock_import,
        patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None),
    ):
        first = _deliver_to_gmail_destinations(
            gmail_contexts=[_ctx(email_key, oauth_key)],
            raw=RAW_NO_MID,
            uid=10,
            account_id="isp1",
            message_hash=HASH,
            never_mark_spam=True,
            mark_unread=True,
            state=store,
        )
    assert first.any_imported is True
    assert mock_import.call_count == 1
    assert store.has_delivered_hash_to(HASH, email_key, account_id="isp1")
    assert store.has_delivered_hash_to(HASH, oauth_key, account_id="isp1")

    # Profile down: only oauth alias available — must not re-import.
    with (
        patch("fetcher.run.import_message", return_value="gid-2") as mock_import,
        patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None),
    ):
        second = _deliver_to_gmail_destinations(
            gmail_contexts=[_ctx(oauth_key)],
            raw=RAW_NO_MID,
            uid=10,
            account_id="isp1",
            message_hash=HASH,
            never_mark_spam=True,
            mark_unread=True,
            state=store,
        )
    assert second.all_already_had is True
    assert second.any_imported is False
    mock_import.assert_not_called()

    # Profile recovers with both aliases again — still skip.
    with (
        patch("fetcher.run.import_message", return_value="gid-3") as mock_import,
        patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None),
    ):
        third = _deliver_to_gmail_destinations(
            gmail_contexts=[_ctx(email_key, oauth_key)],
            raw=RAW_NO_MID,
            uid=10,
            account_id="isp1",
            message_hash=HASH,
            never_mark_spam=True,
            mark_unread=True,
            state=store,
        )
    assert third.all_already_had is True
    mock_import.assert_not_called()
    store.close()


# --- explicit label names (primary/junk labels) ----------------------------------


@patch("fetcher.run.import_message", return_value="gid-new")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_empty_explicit_labels_add_no_system_labels(mock_find, mock_import):
    """labels: [] is an explicit choice: no INBOX, no SPAM, no ISP label."""
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx()],
        raw=RAW,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        explicit_label_names=[],
    )
    assert result.all_succeeded is True
    kwargs = mock_import.call_args.kwargs
    assert kwargs["label_ids"] == []
    assert kwargs["explicit_labels"] is True
    assert kwargs["deliver_as_spam"] is False


@patch("fetcher.run.import_message", return_value="gid-new")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_unset_explicit_labels_keep_isp_label_default(mock_find, mock_import):
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx()],
        raw=RAW,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
    )
    assert result.all_succeeded is True
    kwargs = mock_import.call_args.kwargs
    assert kwargs["label_ids"] == ["LBL"]
    assert kwargs["explicit_labels"] is False


@patch("fetcher.run.import_message", return_value="gid-new")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
@patch("fetcher.run._ensure_label", side_effect=lambda service, name, **kwargs: f"id:{name}")
def test_junk_style_custom_labels_replace_spam_default(mock_ensure, mock_find, mock_import):
    """Junk with spam_policy.labels: custom labels only, no SPAM add, no INBOX."""
    result = _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx()],
        raw=RAW,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        deliver_as_spam=False,
        explicit_label_names=["Reviewed"],
    )
    assert result.all_succeeded is True
    kwargs = mock_import.call_args.kwargs
    assert kwargs["label_ids"] == ["id:Reviewed"]
    assert "SPAM" not in kwargs["label_ids"]
    assert kwargs["deliver_as_spam"] is False
    assert kwargs["explicit_labels"] is True


@patch("fetcher.run.import_message", return_value="gid-new")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
@patch("fetcher.run._ensure_label", side_effect=lambda service, name, **kwargs: f"id:{name}")
def test_explicit_spam_label_is_applied_only_when_listed(mock_ensure, mock_find, mock_import):
    _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx()],
        raw=RAW,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=False,
        mark_unread=True,
        deliver_as_spam=False,
        explicit_label_names=["SPAM", "Reviewed"],
    )
    label_ids = mock_import.call_args.kwargs["label_ids"]
    assert "SPAM" in label_ids
    assert "id:Reviewed" in label_ids
    assert "INBOX" not in label_ids


# --- partial deliveries stay distinguishable (and retryable) ------------------------


def _deliver_two(**extra):
    return _deliver_to_gmail_destinations(
        gmail_contexts=[_ctx("gmail:a@example.com"), _ctx("gmail:b@example.com")],
        raw=RAW,
        uid=10,
        account_id="isp1",
        message_hash=HASH,
        never_mark_spam=True,
        mark_unread=True,
        **extra,
    )


@patch("fetcher.run.import_message")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_later_destination_rejection_after_import_is_partial(mock_has, mock_import):
    mock_import.side_effect = ["gid-a", _http(400)]
    result = _deliver_two()
    assert result.permanent_rejection is True
    assert result.any_imported is True
    assert result.destinations_ok == 1
    assert result.partial_delivery is True


@patch("fetcher.run.import_message", side_effect=_http(400))
@patch("fetcher.run.find_gmail_message_id_by_rfc822")
def test_rejection_after_first_destination_already_had_it_is_partial(mock_has, mock_import):
    """Later run: dest A is recognized as already delivered, dest B still rejects."""
    mock_has.side_effect = ["gid-a", None]
    result = _deliver_two()
    assert result.any_imported is False  # nothing imported this run...
    assert result.destinations_ok == 1  # ...but dest A has it
    assert result.partial_delivery is True


@patch("fetcher.run.import_message", side_effect=_http(400))
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_rejection_by_first_destination_is_not_partial(mock_has, mock_import):
    result = _deliver_two()
    assert result.permanent_rejection is True
    assert result.destinations_ok == 0
    assert result.partial_delivery is False


@patch("fetcher.run.import_message")
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_transient_failure_after_import_is_not_flagged_permanent_partial(mock_has, mock_import):
    mock_import.side_effect = ["gid-a", _http(503)]
    result = _deliver_two()
    assert result.destinations_ok == 1
    assert result.permanent_rejection is False
    assert result.partial_delivery is False


@patch("fetcher.run.import_message", side_effect=SkipMessageError("no From"))
@patch("fetcher.run.find_gmail_message_id_by_rfc822")
def test_skip_error_after_destination_already_had_it_is_not_partial(mock_has, mock_import):
    """
    A missing From fails every destination identically, so a retry can never succeed.
    It must stay a skip (not a retryable partial) even though dest A already has it.
    """
    mock_has.side_effect = ["gid-a", None]
    result = _deliver_two()
    assert result.destinations_ok == 1
    assert result.skip_entire_message is True
    assert result.permanent_rejection is True
    assert result.partial_delivery is False


@patch("fetcher.run.import_message", side_effect=SkipMessageError("no From"))
@patch("fetcher.run.find_gmail_message_id_by_rfc822", return_value=None)
def test_skip_error_is_raised_by_the_first_destination_so_none_accept_it(mock_has, mock_import):
    result = _deliver_two()
    assert result.destinations_ok == 0
    assert result.skip_entire_message is True
    assert mock_import.call_count == 1  # stops at the first destination

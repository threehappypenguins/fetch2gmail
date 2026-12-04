"""Permanent Gmail rejections: skip-and-persist, streak guard, lazy failed folder."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from fetcher.imap_client import FetchedMessage
from fetcher.run import _DeliverResult, _process_mailbox, run_once
from fetcher.state import StateStore


UV = 4


def _raw(uid: int) -> bytes:
    return f"From: a@example.com\r\nMessage-ID: <m{uid}@x>\r\n\r\nbody {uid}".encode()


def _msg(uid: int) -> FetchedMessage:
    return FetchedMessage.from_raw(uid=uid, uid_validity=UV, raw=_raw(uid))


def _ok(uid: int) -> _DeliverResult:
    return _DeliverResult(
        first_gmail_id=f"g{uid}",
        all_succeeded=True,
        any_imported=True,
        all_already_had=False,
        skip_entire_message=False,
        message_id_header=f"<m{uid}@x>",
    )


def _perm(uid: int | None = None, reason: str = "Gmail rejected the message: 400") -> _DeliverResult:
    return _DeliverResult(
        first_gmail_id=None,
        all_succeeded=False,
        any_imported=False,
        all_already_had=False,
        skip_entire_message=False,
        message_id_header="<m@x>",
        permanent_rejection=True,
        rejection_reason=reason,
    )


def _transient() -> _DeliverResult:
    return _DeliverResult(
        first_gmail_id=None,
        all_succeeded=False,
        any_imported=False,
        all_already_had=False,
        skip_entire_message=False,
        message_id_header="<m@x>",
        permanent_rejection=False,
    )


def _imap(uids: list[int]) -> MagicMock:
    imap = MagicMock(name="imap")
    imap.get_uid_validity.return_value = UV
    imap.search_uids.return_value = list(uids)
    imap.fetch_uid.side_effect = lambda uid, _uv: _msg(uid)
    return imap


def _deliver(outcomes: dict[int, _DeliverResult]):
    """Stand-in for _deliver_to_gmail_destinations keyed by UID."""

    def _fn(**kwargs):
        return outcomes[kwargs["uid"]]

    return _fn


def _ctx():
    return [(MagicMock(name="svc"), None, "INBOX", "UNREAD", "SPAM", ["k"])]


@pytest.fixture
def state(tmp_path: Path):
    store = StateStore(tmp_path / "state.db")
    store.connect()
    yield store
    store.close()


def _run(
    state: StateStore,
    imap: MagicMock,
    outcomes: dict[int, _DeliverResult],
    **kwargs,
):
    params = dict(
        imap=imap,
        mailbox="INBOX",
        state=state,
        account_id="isp1",
        gmail_accounts=[],
        config_dir=Path("."),
        gmail_contexts=_ctx(),
        delete_after_import=True,
        never_mark_spam=True,
        since_date=None,
        dry_run=False,
        only_new=True,
    )
    params.update(kwargs)
    with patch("fetcher.run._deliver_to_gmail_destinations", side_effect=_deliver(outcomes)):
        return _process_mailbox(**params)


# --- skip-and-persist with no failed folder -------------------------------------


def test_rejection_without_failed_folder_advances_and_later_mail_imports(state):
    imap = _imap([9, 10])
    result, _ = _run(state, imap, {9: _perm(9), 10: _ok(10)})

    assert result.error is None
    assert result.rejected == 1
    assert result.imported == 1
    assert state.get_last_processed_uid("INBOX", UV, account_id="isp1") == 10
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == {9}
    # Bad message stays on the ISP; only the imported one is deleted.
    imap.move_uid.assert_not_called()
    imap.delete_uid.assert_called_once_with(10)


def test_rejection_warning_is_non_fatal_and_names_the_uid(state):
    imap = _imap([9])
    result, _ = _run(state, imap, {9: _perm(9, reason="bad label")})
    assert result.error is None
    assert result.rejection_warnings
    assert "uid=9" in result.rejection_warnings[0]
    assert "bad label" in result.rejection_warnings[0]


def test_copy_only_rejection_leaves_message_untouched_and_continues(state):
    imap = _imap([9, 10])
    result, _ = _run(
        state, imap, {9: _perm(9), 10: _ok(10)}, delete_after_import=False, only_new=False
    )
    assert result.error is None
    assert result.rejected == 1
    assert result.imported == 1
    imap.move_uid.assert_not_called()
    imap.delete_uid.assert_not_called()
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == {9}


def test_skip_entire_message_without_failed_folder_is_skipped_and_recorded(state):
    imap = _imap([11, 12])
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
    result, _ = _run(state, imap, {11: skipped, 12: _ok(12)})
    assert result.error is None
    assert result.rejected == 1
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == {11}
    assert state.get_last_processed_uid("INBOX", UV, account_id="isp1") == 12


def test_persisted_rejection_is_not_refetched_or_reattempted_after_restart(state, tmp_path):
    imap = _imap([9, 10])
    _run(state, imap, {9: _perm(9), 10: _ok(10)}, only_new=False)
    state.close()

    # New process: fresh store, same DB file. Copy-all mode re-scans everything.
    fresh = StateStore(tmp_path / "state.db")
    fresh.connect()
    imap2 = _imap([9, 10])
    deliver = MagicMock(side_effect=_deliver({9: _perm(9), 10: _ok(10)}))
    with patch("fetcher.run._deliver_to_gmail_destinations", deliver):
        result, _ = _process_mailbox(
            imap=imap2,
            mailbox="INBOX",
            state=fresh,
            account_id="isp1",
            gmail_accounts=[],
            config_dir=Path("."),
            gmail_contexts=_ctx(),
            delete_after_import=True,
            never_mark_spam=True,
            since_date=None,
            dry_run=False,
            only_new=False,
        )
    fetched = [c.args[0] for c in imap2.fetch_uid.call_args_list]
    assert 9 not in fetched
    delivered = [c.kwargs["uid"] for c in deliver.call_args_list]
    assert delivered == [10]
    assert result.error is None
    assert result.rejected == 0
    fresh.close()


def test_persisted_rejection_is_not_counted_as_imported(state):
    state.record_rejection("INBOX", UV, 9, account_id="isp1")
    imap = _imap([9])
    result, _ = _run(state, imap, {9: _ok(9)}, only_new=False)
    assert result.imported == 0
    assert result.skipped_duplicate == 0
    assert result.rejected == 0


def test_transient_failure_still_stops_and_does_not_record(state):
    imap = _imap([9, 10])
    result, _ = _run(state, imap, {9: _transient(), 10: _ok(10)})
    assert result.error is not None
    assert "Incomplete Gmail delivery" in result.error
    assert result.rejected == 0
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == set()
    assert state.get_last_processed_uid("INBOX", UV, account_id="isp1") is None
    imap.delete_uid.assert_not_called()


def test_stop_mode_keeps_1_4_2_blocking_behavior(state):
    imap = _imap([9, 10])
    result, _ = _run(
        state, imap, {9: _perm(9), 10: _ok(10)}, on_permanent_rejection="stop"
    )
    assert result.error is not None
    assert "no failed folder configured" in result.error
    assert result.rejected == 0
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == set()
    assert state.get_last_processed_uid("INBOX", UV, account_id="isp1") is None
    imap.delete_uid.assert_not_called()


# --- systematic-failure guard -------------------------------------------------


def test_four_rejections_then_success_keeps_all_skips(state):
    imap = _imap([1, 2, 3, 4, 5])
    outcomes = {u: _perm(u) for u in (1, 2, 3, 4)}
    outcomes[5] = _ok(5)
    result, _ = _run(state, imap, outcomes)
    assert result.error is None
    assert result.rejected == 4
    assert result.imported == 1
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == {1, 2, 3, 4}


def test_five_consecutive_rejections_undo_streak_and_stop(state):
    state.set_last_processed_uid("INBOX", UV, 3, account_id="isp1")
    imap = _imap([4, 5, 6, 7, 8, 9])
    outcomes = {u: _perm(u) for u in range(4, 10)}
    result, _ = _run(state, imap, outcomes)

    assert result.error is not None
    assert "consecutive permanent Gmail" in result.error
    assert result.rejected == 0
    assert result.rejection_warnings == []
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == set()
    # Watermark restored to the last clean UID before the streak.
    assert state.get_last_processed_uid("INBOX", UV, account_id="isp1") == 3
    imap.delete_uid.assert_not_called()


def test_streak_restores_to_zero_when_no_prior_watermark(state):
    imap = _imap([1, 2, 3, 4, 5])
    result, _ = _run(state, imap, {u: _perm(u) for u in range(1, 6)}, only_new=False)
    assert result.error is not None
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == set()
    assert state.get_last_processed_uid("INBOX", UV, account_id="isp1") == 0


def test_success_between_rejections_resets_the_streak(state):
    imap = _imap([1, 2, 3, 4, 5, 6, 7, 8, 9])
    outcomes = {1: _perm(1), 2: _perm(2), 3: _perm(3), 4: _perm(4), 5: _ok(5)}
    outcomes.update({u: _perm(u) for u in (6, 7, 8, 9)})
    result, _ = _run(state, imap, outcomes)
    # 4 skipped, 1 imported resets, then 4 more skipped: never 5 in a row.
    assert result.error is None
    assert result.rejected == 8
    assert result.imported == 1


# --- lazy failed folder -------------------------------------------------------


def test_failed_folder_not_created_when_no_rejection(state):
    imap = _imap([1])
    result, _ = _run(state, imap, {1: _ok(1)}, failed_mailbox="Failed")
    assert result.error is None
    imap.ensure_mailbox_exists.assert_not_called()


def test_failed_folder_created_lazily_on_first_failure_then_moved(state):
    imap = _imap([9, 10])
    result, _ = _run(state, imap, {9: _perm(9), 10: _perm(10)}, failed_mailbox="Failed")
    assert result.error is None
    assert result.rejected == 0
    imap.ensure_mailbox_exists.assert_called_with("Failed")
    # Exists-check is the session's job; the run calls ensure once per rejection.
    assert imap.ensure_mailbox_exists.call_count == 2
    assert [c.args for c in imap.move_uid.call_args_list] == [(9, "Failed"), (10, "Failed")]
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == set()


def test_failed_folder_create_failure_falls_back_to_persisted_skip(state):
    imap = _imap([9, 10])
    imap.ensure_mailbox_exists.side_effect = RuntimeError("CREATE failed: Over quota")
    result, _ = _run(state, imap, {9: _perm(9), 10: _ok(10)}, failed_mailbox="Failed")
    assert result.error is None
    assert result.rejected == 1
    imap.move_uid.assert_not_called()
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == {9}
    assert state.get_last_processed_uid("INBOX", UV, account_id="isp1") == 10


def test_failed_folder_create_failure_in_stop_mode_stops(state):
    imap = _imap([9])
    imap.ensure_mailbox_exists.side_effect = RuntimeError("CREATE failed")
    result, _ = _run(
        state, imap, {9: _perm(9)}, failed_mailbox="Failed", on_permanent_rejection="stop"
    )
    assert result.error is not None
    assert "Could not create failed folder 'Failed'" in result.error
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == set()


def test_failed_folder_move_failure_still_stops(state):
    imap = _imap([9, 10])
    imap.move_uid.side_effect = RuntimeError("COPY refused")
    result, _ = _run(state, imap, {9: _perm(9), 10: _ok(10)}, failed_mailbox="Failed")
    assert result.error is not None
    assert "Move to failed folder" in result.error
    assert state.get_last_processed_uid("INBOX", UV, account_id="isp1") is None


def test_failed_folder_same_as_source_is_not_used(state):
    imap = _imap([9])
    result, _ = _run(state, imap, {9: _perm(9)}, failed_mailbox="INBOX")
    imap.ensure_mailbox_exists.assert_not_called()
    assert result.rejected == 1


def test_failed_folder_not_used_when_delete_after_import_false(state):
    imap = _imap([9])
    result, _ = _run(
        state, imap, {9: _perm(9)}, failed_mailbox="Failed", delete_after_import=False,
        only_new=False,
    )
    imap.ensure_mailbox_exists.assert_not_called()
    imap.move_uid.assert_not_called()
    assert result.rejected == 1


# --- run_once integration: result fields and persistence --------------------


def _write_cfg(tmp_path: Path, acct: dict) -> Path:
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


def _acct(**extra) -> dict:
    acct = {
        "id": "isp1",
        "host": "imap.example.com",
        "username": "u",
        "password": "p",
        "mailbox": "INBOX",
        "delete_after_import": True,
        "check_spam_folder": False,
        "never_mark_spam": True,
    }
    acct.update(extra)
    return acct


def _session(imap: MagicMock) -> MagicMock:
    imap.__enter__.return_value = imap
    imap.__exit__.return_value = False
    return imap


def test_run_once_reports_rejected_count_and_warning(tmp_path):
    cfg = _write_cfg(tmp_path, _acct())
    imap = _session(_imap([9, 10]))
    with (
        patch("fetcher.run.ImapImportSession", return_value=imap),
        patch("fetcher.run._build_gmail_contexts", return_value=_ctx()),
        patch("fetcher.run._deliver_to_gmail_destinations", side_effect=_deliver({9: _perm(9), 10: _ok(10)})),
    ):
        result = run_once(config_path=str(cfg), account_id="isp1")

    assert result["error"] is None
    assert result["imported"] == 1
    assert result["rejected"] == 1
    assert result["rejection_warning"] and "uid=9" in result["rejection_warning"]
    assert "rejections clear" in result["rejection_warning"]


def test_run_once_clean_run_has_zero_rejections(tmp_path):
    cfg = _write_cfg(tmp_path, _acct())
    imap = _session(_imap([]))
    with patch("fetcher.run.ImapImportSession", return_value=imap):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["rejected"] == 0
    assert result["rejection_warning"] is None


def test_run_once_unknown_on_permanent_rejection_warns_and_skips(tmp_path, caplog):
    cfg = _write_cfg(tmp_path, _acct(on_permanent_rejection="explode"))
    imap = _session(_imap([9]))
    with (
        patch("fetcher.run.ImapImportSession", return_value=imap),
        patch("fetcher.run._build_gmail_contexts", return_value=_ctx()),
        patch("fetcher.run._deliver_to_gmail_destinations", side_effect=_deliver({9: _perm(9)})),
        caplog.at_level("WARNING"),
    ):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["rejected"] == 1
    assert "Unknown on_permanent_rejection" in caplog.text


def test_run_once_stop_mode_reports_error_not_rejection(tmp_path):
    cfg = _write_cfg(tmp_path, _acct(on_permanent_rejection="stop"))
    imap = _session(_imap([9]))
    with (
        patch("fetcher.run.ImapImportSession", return_value=imap),
        patch("fetcher.run._build_gmail_contexts", return_value=_ctx()),
        patch("fetcher.run._deliver_to_gmail_destinations", side_effect=_deliver({9: _perm(9)})),
    ):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is not None
    assert result["rejected"] == 0
    assert result["rejection_warning"] is None


def test_1_4_2_shaped_config_success_path_unchanged(tmp_path):
    """A config with none of the 1.5.0 keys imports and deletes exactly as 1.4.2 did."""
    acct = _acct(spam_mailbox=None, check_spam_folder=False)
    assert "labels" not in acct and "on_permanent_rejection" not in acct
    cfg = _write_cfg(tmp_path, acct)
    imap = _session(_imap([9, 10]))
    with (
        patch("fetcher.run.ImapImportSession", return_value=imap),
        patch("fetcher.run._build_gmail_contexts", return_value=_ctx()),
        patch("fetcher.run._deliver_to_gmail_destinations", side_effect=_deliver({9: _ok(9), 10: _ok(10)})),
    ):
        result = run_once(config_path=str(cfg), account_id="isp1")
    assert result["error"] is None
    assert result["imported"] == 2
    assert result["rejected"] == 0
    assert result["rejection_warning"] is None
    assert imap.delete_uid.call_args_list == [((9,),), ((10,),)]
    imap.move_uid.assert_not_called()


def test_streak_undo_removes_only_streak_warnings_and_keeps_earlier_skips(state):
    """Counts and warnings stay in step: only the 4 streak entries are undone."""
    imap = _imap(list(range(1, 8)))
    outcomes = {1: _perm(1), 2: _ok(2)}
    outcomes.update({u: _perm(u) for u in range(3, 8)})
    result, _ = _run(state, imap, outcomes)

    # uid 1 was skipped before an import reset the streak; uids 3-7 trip the guard.
    assert result.error is not None
    assert result.rejected == 1
    assert len(result.rejection_warnings) == result.rejected
    assert "uid=1 " in result.rejection_warnings[0]
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == {1}
    # Watermark goes back to the last clean UID (the import at uid 2).
    assert state.get_last_processed_uid("INBOX", UV, account_id="isp1") == 2


def test_clear_rejections_during_active_fetch_does_not_lose_retry(tmp_path):
    """
    Regression: if rejections are cleared while _process_mailbox is importing a
    higher UID, clear_rejections must wait for the fetch to finish so UID 11's
    watermark write does not overwrite the rewind to 8 and strand UID 9.
    """
    import threading

    db_path = tmp_path / "state.db"
    seed = StateStore(db_path)
    seed.connect()
    seed.record_rejection("INBOX", UV, 9, account_id="isp1", reason="bad")
    seed.record_import("hash-10", "g10", "INBOX", UV, 10, account_id="isp1")
    seed.set_last_processed_uid("INBOX", UV, 10, account_id="isp1")
    seed.close()

    in_delivery = threading.Event()
    allow_finish = threading.Event()
    clear_started = threading.Event()
    clear_done = threading.Event()
    all_uids_on_server = [9, 10, 11]

    def _search_uids(last_processed_uid=None, since=None):
        if last_processed_uid is None:
            return list(all_uids_on_server)
        return [u for u in all_uids_on_server if u > last_processed_uid]

    imap1 = MagicMock(name="imap1")
    imap1.get_uid_validity.return_value = UV
    imap1.search_uids.side_effect = _search_uids
    imap1.fetch_uid.side_effect = lambda uid, _uv: _msg(uid)

    def _slow_deliver(**kwargs):
        uid = kwargs["uid"]
        if uid == 11:
            in_delivery.set()
            assert allow_finish.wait(timeout=5)
        return _ok(uid)

    cleared_count: list[int] = []

    def _run_clear():
        clear_store = StateStore(db_path)
        clear_store.connect()
        try:
            clear_started.set()
            cleared_count.append(clear_store.clear_rejections(account_id="isp1"))
            clear_done.set()
        finally:
            clear_store.close()

    clear_thread = threading.Thread(target=_run_clear)
    try:
        with patch("fetcher.run._deliver_to_gmail_destinations", side_effect=_slow_deliver):
            fetch_res_holder: list = []

            def _run_fetch():
                fetch_store = StateStore(db_path)
                fetch_store.connect()
                try:
                    res, _ = _process_mailbox(
                        imap=imap1,
                        mailbox="INBOX",
                        state=fetch_store,
                        account_id="isp1",
                        gmail_accounts=[],
                        config_dir=Path("."),
                        gmail_contexts=_ctx(),
                        delete_after_import=False,
                        never_mark_spam=True,
                        since_date=None,
                        dry_run=False,
                        only_new=True,
                    )
                    fetch_res_holder.append(res)
                finally:
                    fetch_store.close()

            fetch_thread = threading.Thread(target=_run_fetch)
            fetch_thread.start()
            assert in_delivery.wait(timeout=5)

            # Start clear while UID 11 is mid-delivery; it must block until fetch finishes.
            clear_thread.start()
            assert clear_started.wait(timeout=5)
            assert not clear_done.wait(timeout=0.08)

            allow_finish.set()
            fetch_thread.join(timeout=5)
            clear_thread.join(timeout=5)

        assert clear_done.is_set()
        assert cleared_count == [1]
        assert fetch_res_holder[0].imported == 1

        check_store = StateStore(db_path)
        check_store.connect()
        try:
            # After both complete, watermark is rewound to 8 (not overwritten with 11).
            assert check_store.get_last_processed_uid("INBOX", UV, account_id="isp1") == 8
            assert check_store.rejected_uids("INBOX", UV, account_id="isp1") == set()

            # Next incremental fetch searches > 8 and retries UID 9!
            imap2 = MagicMock(name="imap2")
            imap2.get_uid_validity.return_value = UV
            imap2.search_uids.side_effect = _search_uids
            imap2.fetch_uid.side_effect = lambda uid, _uv: _msg(uid)
            deliver2 = MagicMock(
                side_effect=_deliver(
                    {
                        9: _ok(9),
                        10: _DeliverResult(
                            first_gmail_id="g10",
                            all_succeeded=True,
                            any_imported=False,
                            all_already_had=True,
                            skip_entire_message=False,
                            message_id_header="<m10@x>",
                        ),
                        11: _DeliverResult(
                            first_gmail_id="g11",
                            all_succeeded=True,
                            any_imported=False,
                            all_already_had=True,
                            skip_entire_message=False,
                            message_id_header="<m11@x>",
                        ),
                    }
                )
            )
            with patch("fetcher.run._deliver_to_gmail_destinations", deliver2):
                res2, _ = _process_mailbox(
                    imap=imap2,
                    mailbox="INBOX",
                    state=check_store,
                    account_id="isp1",
                    gmail_accounts=[],
                    config_dir=Path("."),
                    gmail_contexts=_ctx(),
                    delete_after_import=False,
                    never_mark_spam=True,
                    since_date=None,
                    dry_run=False,
                    only_new=True,
                )
            retried_uids = [c.kwargs["uid"] for c in deliver2.call_args_list]
            assert 9 in retried_uids
            assert res2.imported == 1
            assert check_store.get_last_processed_uid("INBOX", UV, account_id="isp1") == 11
        finally:
            check_store.close()
    finally:
        allow_finish.set()



# --- partial deliveries are never skipped or quarantined ---------------------------


def _partial(uid: int, *, imported: bool = True) -> _DeliverResult:
    """Dest A has the message (imported now, or already there); dest B rejected it."""
    res = _perm(uid)
    res.any_imported = imported
    res.destinations_ok = 1
    return res


@pytest.mark.parametrize("imported", [True, False])
def test_partial_delivery_is_not_skipped_and_stays_retryable(state, imported):
    imap = _imap([9, 10])
    result, _ = _run(state, imap, {9: _partial(9, imported=imported), 10: _ok(10)})

    assert result.error is not None and "uid=9" in result.error
    assert "remaining destination can be retried" in result.error
    assert result.rejected == 0
    assert result.rejection_warnings == []
    # No permanent record and the watermark did not move past it: it will be retried.
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == set()
    assert state.get_last_processed_uid("INBOX", UV, account_id="isp1") != 9
    # The mailbox stopped there; the message stays put and later mail was not processed.
    imap.move_uid.assert_not_called()
    imap.delete_uid.assert_not_called()
    assert result.imported == 0


def test_partial_delivery_is_not_moved_to_failed_folder(state):
    imap = _imap([9])
    result, _ = _run(state, imap, {9: _partial(9)}, failed_mailbox="Failed")

    assert result.error is not None
    imap.ensure_mailbox_exists.assert_not_called()
    imap.move_uid.assert_not_called()
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == set()


def test_partial_delivery_in_stop_mode_also_stays_retryable(state):
    imap = _imap([9])
    result, _ = _run(
        state, imap, {9: _partial(9)}, failed_mailbox="Failed", on_permanent_rejection="stop"
    )
    assert result.error is not None
    imap.move_uid.assert_not_called()
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == set()


def test_partial_delivery_does_not_count_toward_the_streak(state):
    """A partial stops the mailbox immediately; earlier skips are left as they were."""
    imap = _imap([1, 2])
    result, _ = _run(state, imap, {1: _perm(1), 2: _partial(2)})
    assert result.rejected == 1
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == {1}
    assert state.get_last_processed_uid("INBOX", UV, account_id="isp1") == 1


def test_unimportable_message_is_skipped_not_retried_even_if_a_destination_has_it(state):
    """No-From mail can never reach the other destination; stalling would block the mailbox."""
    unimportable = _DeliverResult(
        first_gmail_id=None,
        all_succeeded=False,
        any_imported=False,
        all_already_had=False,
        skip_entire_message=True,
        message_id_header="<m@x>",
        permanent_rejection=True,
        rejection_reason="no usable From/Sender/Reply-To",
        destinations_ok=1,
    )
    imap = _imap([9, 10])
    result, _ = _run(state, imap, {9: unimportable, 10: _ok(10)})

    assert result.error is None
    assert result.rejected == 1
    assert result.imported == 1
    assert state.rejected_uids("INBOX", UV, account_id="isp1") == {9}
    assert state.get_last_processed_uid("INBOX", UV, account_id="isp1") == 10

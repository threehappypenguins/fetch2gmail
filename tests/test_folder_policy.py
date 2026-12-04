"""Per-folder policy resolution."""

from fetcher.folder_policy import (
    configured_move_destinations,
    mailbox_identity,
    mailboxes_to_verify,
    normalize_dest_mailbox,
    resolve_extra_folder_policy,
    resolve_junk_policy,
    resolve_primary_policy,
    parse_extra_folders,
    same_mailbox,
)


def test_primary_uses_checkbox_and_defaults_for_the_rest():
    cfg = {
        "never_mark_spam": False,
        "folder_defaults": {
            "process_for_calendar": False,
            "failed_mailbox": "Failed",
            "archive_mailbox": "Archive",
        },
    }
    policy = resolve_primary_policy(cfg)
    assert policy.never_mark_spam is False
    assert policy.process_for_calendar is False
    assert policy.failed_mailbox == "Failed"
    assert policy.archive_mailbox == "Archive"


def test_extra_row_overrides_defaults_and_falls_back_to_checkbox():
    cfg = {
        "never_mark_spam": True,
        "folder_defaults": {
            "never_mark_spam": False,
            "process_for_calendar": False,
            "failed_mailbox": "Failed",
            "archive_mailbox": "Archive",
        },
    }
    folder = parse_extra_folders(
        {
            "extra_folders": [
                {
                    "mailbox": "Sent",
                    "labels": ["INBOX", "Sent"],
                    "never_mark_spam": True,
                    "archive_mailbox": "SentArchive",
                }
            ]
        }
    )[0]
    policy = resolve_extra_folder_policy(cfg, folder)
    assert policy.never_mark_spam is True
    assert policy.process_for_calendar is False
    assert policy.failed_mailbox == "Failed"
    assert policy.archive_mailbox == "SentArchive"


def test_junk_booleans_do_not_inherit_defaults_but_failed_does():
    cfg = {
        "folder_defaults": {
            "never_mark_spam": False,
            "process_for_calendar": True,
            "failed_mailbox": "Failed",
            "archive_mailbox": "Archive",
        }
    }
    policy = resolve_junk_policy(cfg)
    assert policy.never_mark_spam is True
    assert policy.process_for_calendar is False
    assert policy.failed_mailbox == "Failed"
    assert policy.archive_mailbox == "Archive"


def test_mailboxes_to_verify_includes_extra_and_skips_spam_when_disabled():
    names = mailboxes_to_verify(
        {
            "check_spam_folder": False,
            "spam_mailbox": "Junk",
            "folder_defaults": {"failed_mailbox": "Failed"},
            "extra_folders": [{"mailbox": "Sent", "labels": ["Sent"], "archive_mailbox": "Old"}],
        }
    )
    # Failed folders are created on first rejection, so they are not verified here.
    assert names == ["Sent", "Old"]


def test_mailbox_identity_preserves_case_except_inbox():
    assert mailbox_identity("Work") == "Work"
    assert mailbox_identity("work") == "work"
    assert mailbox_identity('"Work"') == "Work"
    assert mailbox_identity("inbox") == "INBOX"
    assert mailbox_identity("INBOX") == "INBOX"
    assert same_mailbox("INBOX", "Inbox") is True
    assert same_mailbox("Work", "work") is False


def test_normalize_dest_mailbox_only_collapses_inbox_case():
    assert normalize_dest_mailbox("INBOX", "inbox") is None
    assert normalize_dest_mailbox("Work", "work") == "work"
    assert normalize_dest_mailbox("Work", "Work") is None


def test_mailboxes_to_verify_keeps_case_distinct_names():
    names = mailboxes_to_verify(
        {
            "check_spam_folder": False,
            "mailbox": "Work",
            "extra_folders": [
                {"mailbox": "work", "labels": ["work"]},
                {"mailbox": "INBOX", "labels": ["INBOX"]},
                {"mailbox": "inbox", "labels": ["INBOX"]},
            ],
        }
    )
    assert names == ["Work", "work", "INBOX"]


def test_configured_move_destinations_collects_primary_extra_and_junk():
    names = configured_move_destinations(
        {
            "archive_mailbox": "Archive",
            "folder_defaults": {"failed_mailbox": "Failed"},
            "extra_folders": [
                {"mailbox": "Sent", "labels": ["Sent"], "archive_mailbox": "SentArchive"}
            ],
            "spam_policy": {"archive_mailbox": "JunkArchive"},
        }
    )
    assert names == ["Failed", "Archive", "SentArchive", "JunkArchive"]


def _extra(**overrides):
    row = {"mailbox": "Sent", "labels": ["Sent"], **overrides}
    return parse_extra_folders({"extra_folders": [row]})[0]


def test_primary_calendar_defaults_to_false_when_unset():
    assert resolve_primary_policy({}).process_for_calendar is False
    assert resolve_primary_policy({"process_for_calendar": None}).process_for_calendar is False
    assert (
        resolve_primary_policy({"folder_defaults": {"process_for_calendar": None}}).process_for_calendar
        is False
    )


def test_extra_folder_calendar_defaults_to_false_when_unset():
    assert resolve_extra_folder_policy({}, _extra()).process_for_calendar is False
    assert (
        resolve_extra_folder_policy(
            {"folder_defaults": {"process_for_calendar": None}}, _extra(process_for_calendar=None)
        ).process_for_calendar
        is False
    )


def test_explicit_true_calendar_is_honored():
    assert resolve_primary_policy({"process_for_calendar": True}).process_for_calendar is True
    assert (
        resolve_primary_policy({"folder_defaults": {"process_for_calendar": True}}).process_for_calendar
        is True
    )
    assert (
        resolve_extra_folder_policy({}, _extra(process_for_calendar=True)).process_for_calendar is True
    )
    assert (
        resolve_extra_folder_policy(
            {"folder_defaults": {"process_for_calendar": True}}, _extra()
        ).process_for_calendar
        is True
    )


def test_junk_calendar_stays_false_by_default_and_ignores_folder_defaults():
    assert resolve_junk_policy({}).process_for_calendar is False
    assert (
        resolve_junk_policy({"folder_defaults": {"process_for_calendar": True}}).process_for_calendar
        is False
    )
    assert (
        resolve_junk_policy({"spam_policy": {"process_for_calendar": True}}).process_for_calendar is True
    )


def test_explicit_calendar_value_beats_default_and_folder_defaults():
    # Primary: account-level value beats folder_defaults in both directions.
    assert (
        resolve_primary_policy(
            {"process_for_calendar": True, "folder_defaults": {"process_for_calendar": False}}
        ).process_for_calendar
        is True
    )
    assert (
        resolve_primary_policy(
            {"process_for_calendar": False, "folder_defaults": {"process_for_calendar": True}}
        ).process_for_calendar
        is False
    )
    # Extra folder: per-folder value beats folder_defaults in both directions.
    assert (
        resolve_extra_folder_policy(
            {"folder_defaults": {"process_for_calendar": False}}, _extra(process_for_calendar=True)
        ).process_for_calendar
        is True
    )
    assert (
        resolve_extra_folder_policy(
            {"folder_defaults": {"process_for_calendar": True}}, _extra(process_for_calendar=False)
        ).process_for_calendar
        is False
    )


# --- 1.5.0: primary mailbox, custom labels, rejection mode, verification ---

from fetcher.folder_policy import (  # noqa: E402
    junk_never_mark_spam_forced,
    on_permanent_rejection_mode,
    parse_labels,
    primary_mailbox_name,
    resolve_primary_policy as _resolve_primary,
)


def test_primary_mailbox_name_defaults_only_when_unset_or_blank():
    assert primary_mailbox_name({}) == "INBOX"
    assert primary_mailbox_name({"mailbox": None}) == "INBOX"
    assert primary_mailbox_name({"mailbox": ""}) == "INBOX"
    assert primary_mailbox_name({"mailbox": "   "}) == "INBOX"


def test_primary_mailbox_name_keeps_configured_value_exactly():
    # Existing state.db watermark keys are derived from this exact string.
    assert primary_mailbox_name({"mailbox": " Work "}) == " Work "
    assert primary_mailbox_name({"mailbox": "inbox"}) == "inbox"
    assert primary_mailbox_name({"mailbox": "Work"}) == "Work"


def test_parse_labels_shapes():
    assert parse_labels(None) is None
    assert parse_labels("") is None
    assert parse_labels("   ") is None
    assert parse_labels([]) == []
    assert parse_labels(["  INBOX ", "", "Work"]) == ["INBOX", "Work"]
    assert parse_labels("INBOX, Work") == ["INBOX", "Work"]
    assert parse_labels(42) is None


def test_primary_labels_unset_keeps_none_and_set_list_is_used():
    assert _resolve_primary({}).labels is None
    assert _resolve_primary({"labels": None}).labels is None
    assert _resolve_primary({"labels": []}).labels == []
    assert _resolve_primary({"labels": ["Work"]}).labels == ["Work"]


def test_primary_labels_do_not_inherit_folder_defaults():
    cfg = {"folder_defaults": {"labels": ["Nope"]}}
    assert _resolve_primary(cfg).labels is None


def test_junk_labels_replace_default_and_are_parsed_from_spam_policy():
    assert resolve_junk_policy({}).labels is None
    policy = resolve_junk_policy({"spam_policy": {"labels": ["SPAM", "Review"]}})
    assert policy.labels == ["SPAM", "Review"]
    assert resolve_junk_policy({"spam_policy": {"labels": []}}).labels == []


def test_junk_labels_without_spam_force_never_mark_spam_true():
    cfg = {"spam_policy": {"never_mark_spam": False, "labels": ["Review"]}}
    assert resolve_junk_policy(cfg).never_mark_spam is True
    assert junk_never_mark_spam_forced(cfg) is True


def test_junk_empty_labels_force_never_mark_spam_true():
    cfg = {"spam_policy": {"never_mark_spam": False, "labels": []}}
    assert resolve_junk_policy(cfg).never_mark_spam is True
    assert junk_never_mark_spam_forced(cfg) is True


def test_junk_labels_with_spam_keep_configured_never_mark_spam():
    cfg = {"spam_policy": {"never_mark_spam": False, "labels": ["SPAM", "Review"]}}
    assert resolve_junk_policy(cfg).never_mark_spam is False
    assert junk_never_mark_spam_forced(cfg) is False


def test_junk_without_labels_keeps_today_never_mark_spam():
    cfg = {"spam_policy": {"never_mark_spam": False}}
    assert resolve_junk_policy(cfg).never_mark_spam is False
    assert junk_never_mark_spam_forced(cfg) is False
    assert resolve_junk_policy({}).never_mark_spam is True


def test_on_permanent_rejection_defaults_to_skip_and_accepts_stop():
    assert on_permanent_rejection_mode({}) == "skip"
    assert on_permanent_rejection_mode({"on_permanent_rejection": None}) == "skip"
    assert on_permanent_rejection_mode({"on_permanent_rejection": "skip"}) == "skip"
    assert on_permanent_rejection_mode({"on_permanent_rejection": " STOP "}) == "stop"


def test_on_permanent_rejection_unknown_value_falls_back_to_skip_with_warning(caplog):
    with caplog.at_level("WARNING"):
        mode = on_permanent_rejection_mode(
            {"on_permanent_rejection": "explode"}, warn=True
        )
    assert mode == "skip"
    assert "Unknown on_permanent_rejection" in caplog.text


def test_mailboxes_to_verify_includes_non_inbox_primary_only():
    assert mailboxes_to_verify({"mailbox": "Work", "check_spam_folder": False}) == ["Work"]
    assert mailboxes_to_verify({"mailbox": "INBOX", "check_spam_folder": False}) == []
    assert mailboxes_to_verify({"mailbox": "inbox", "check_spam_folder": False}) == []
    assert mailboxes_to_verify({"check_spam_folder": False}) == []


def test_mailboxes_to_verify_can_skip_primary_for_unchanged_mailbox():
    cfg = {"mailbox": "Work", "check_spam_folder": False}
    assert mailboxes_to_verify(cfg, include_primary=False) == []


def test_mailboxes_to_verify_never_lists_failed_folders():
    names = mailboxes_to_verify(
        {
            "check_spam_folder": False,
            "failed_mailbox": "F1",
            "spam_policy": {"failed_mailbox": "F2"},
            "folder_defaults": {"failed_mailbox": "F3"},
            "extra_folders": [{"mailbox": "Sent", "labels": [], "failed_mailbox": "F4"}],
        }
    )
    assert names == ["Sent"]


_ARCHIVE_CFG = {
    "check_spam_folder": False,
    "archive_mailbox": "Done",
    "folder_defaults": {"archive_mailbox": "DefaultDone"},
    "spam_policy": {"archive_mailbox": "JunkDone"},
    "extra_folders": [{"mailbox": "Work", "archive_mailbox": "WorkDone"}],
}


def test_mailboxes_to_verify_includes_archives_when_delete_after_import_on():
    expected = ["Done", "DefaultDone", "JunkDone", "Work", "WorkDone"]
    assert mailboxes_to_verify({**_ARCHIVE_CFG, "delete_after_import": True}) == expected
    # Unset means on (same default as the run path).
    assert mailboxes_to_verify(dict(_ARCHIVE_CFG)) == expected


def test_mailboxes_to_verify_skips_archives_when_delete_after_import_off():
    names = mailboxes_to_verify(
        {**_ARCHIVE_CFG, "delete_after_import": False, "mailbox": "Inbox2"}
    )
    # Archive folders are unused in copy-only mode; primary and extra folders still count.
    assert names == ["Inbox2", "Work"]


def test_mailboxes_to_verify_copy_only_still_checks_junk_override():
    names = mailboxes_to_verify(
        {
            "delete_after_import": False,
            "check_spam_folder": True,
            "spam_mailbox": "Junk Mail",
            "archive_mailbox": "Done",
        }
    )
    assert names == ["Junk Mail"]


# --- surrounding whitespace in the primary mailbox ----------------------------------
# Contract (unchanged from 1.4.2): the exact configured string is the state key, while
# the wire name and every comparison strip it, so a stray space still selects the mailbox.


def test_whitespace_primary_is_the_state_key_but_stripped_on_the_wire():
    from fetcher.imap_client import quote_mailbox

    assert primary_mailbox_name({"mailbox": " Work "}) == " Work "
    assert quote_mailbox(" Work ") == "Work"
    assert quote_mailbox("INBOX ") == "INBOX"
    assert quote_mailbox(" Sent Items ") == '"Sent Items"'


def test_whitespace_primary_compares_and_verifies_as_the_wire_name():
    from fetcher.folder_policy import mailbox_identity, same_mailbox
    from fetcher.junk_folder import mailbox_name_exists

    assert same_mailbox(" Work ", "Work")
    assert mailbox_identity("INBOX ") == "INBOX"
    # Save-time check asks for the name that will actually be SELECTed...
    assert mailboxes_to_verify({"mailbox": " Work ", "check_spam_folder": False}) == ["Work"]
    # ...and existence matching finds it.
    assert mailbox_name_exists([((), "/", "Work")], " Work ") is True
    assert mailbox_name_exists([((), "/", "work")], " Work ") is False  # case still matters

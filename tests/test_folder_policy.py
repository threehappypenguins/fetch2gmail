"""Per-folder policy resolution."""

from fetcher.folder_policy import (
    mailboxes_to_verify,
    resolve_extra_folder_policy,
    resolve_junk_policy,
    resolve_primary_policy,
    parse_extra_folders,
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
    assert names == ["Failed", "Sent", "Old"]

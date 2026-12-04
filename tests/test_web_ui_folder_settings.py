"""Web UI: labels / rejection policy saves, stale-payload preservation, verify rules.

The API handlers are called directly (no HTTP client): auth, config path, credential
checks and .env writes are patched.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from fetcher import web_ui
from fetcher.web_ui import (
    ConfigUpdate,
    FolderPolicyFields,
    ImapAccountUpdate,
    _dump_policy,
    _imap_account_to_safe,
    _policy_from_cfg,
    _rejection_state_for,
    _record_rejection_result,
    _verify_configured_mailboxes,
    api_config_update,
)


def _existing_cfg(**acct_extra) -> dict:
    acct = {
        "id": "default",
        "host": "imap.example.com",
        "port": 993,
        "username": "u",
        "password_env": "IMAP_PASSWORD",
        "mailbox": "INBOX",
        "use_ssl": True,
        "delete_after_import": True,
        "labels": ["Work"],
        "on_permanent_rejection": "stop",
        "spam_policy": {
            "never_mark_spam": True,
            "process_for_calendar": False,
            "failed_mailbox": None,
            "archive_mailbox": None,
            "labels": ["Reviewed"],
        },
        "extra_folders": [],
        "gmail_token_paths": [],
    }
    acct.update(acct_extra)
    return {
        "imap_accounts": [acct],
        "gmail_accounts": [
            {
                "use_label": False,
                "label": "ISP Mail",
                "credentials_path": "credentials.json",
                "token_path": "token.json",
            }
        ],
        "state": {"db_path": "state.db"},
        "ui": {"host": "127.0.0.1", "port": 8765},
        "poll_interval_minutes": 5,
    }


@pytest.fixture
def web_cfg(tmp_path, monkeypatch):
    path = tmp_path / "config.json"

    def _write(cfg: dict) -> Path:
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return path

    monkeypatch.setattr(web_ui, "_require_auth", lambda request: True)
    monkeypatch.setattr(web_ui, "_get_config_path", lambda: path)
    monkeypatch.setattr(web_ui, "_config_dir", lambda: tmp_path)
    monkeypatch.setattr(web_ui, "_sync_watcher_threads", lambda: None)
    monkeypatch.setattr(web_ui, "set_encrypted_env", lambda *a, **k: None)
    monkeypatch.setattr(web_ui, "_verify_imap_credentials", lambda **k: None)
    verify = MagicMock(name="_verify_configured_mailboxes")
    monkeypatch.setattr(web_ui, "_verify_configured_mailboxes", verify)
    return _write, verify


def _update(**acct_fields) -> ConfigUpdate:
    body = {"id": "default", "host": "imap.example.com", "port": 993, "username": "u"}
    body.update(acct_fields)
    return ConfigUpdate(imap_accounts=[ImapAccountUpdate(**body)])


def _saved(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))["imap_accounts"][0]


# --- stale browser payloads keep saved values -------------------------------------


def test_stale_payload_without_labels_keeps_saved_labels_and_policy(web_cfg):
    write, _ = web_cfg
    path = write(_existing_cfg())
    api_config_update(MagicMock(), _update(mailbox="INBOX"))
    acct = _saved(path)
    assert acct["labels"] == ["Work"]
    assert acct["on_permanent_rejection"] == "stop"
    assert acct["spam_policy"]["labels"] == ["Reviewed"]


def test_stale_spam_policy_without_labels_keeps_saved_junk_labels(web_cfg):
    write, _ = web_cfg
    path = write(_existing_cfg())
    api_config_update(
        MagicMock(),
        _update(spam_policy={"never_mark_spam": True, "process_for_calendar": False}),
    )
    assert _saved(path)["spam_policy"]["labels"] == ["Reviewed"]


def test_explicit_empty_labels_list_is_saved_as_empty_not_unset(web_cfg):
    write, _ = web_cfg
    path = write(_existing_cfg())
    api_config_update(
        MagicMock(),
        _update(labels=[], spam_policy={"never_mark_spam": True, "labels": []}),
    )
    acct = _saved(path)
    assert acct["labels"] == []
    assert acct["spam_policy"]["labels"] == []


def test_explicit_null_labels_turns_custom_labels_off(web_cfg):
    write, _ = web_cfg
    path = write(_existing_cfg())
    api_config_update(MagicMock(), _update(labels=None))
    assert _saved(path)["labels"] is None


def test_explicit_rejection_mode_is_saved(web_cfg):
    write, _ = web_cfg
    path = write(_existing_cfg())
    api_config_update(MagicMock(), _update(on_permanent_rejection="skip"))
    assert _saved(path)["on_permanent_rejection"] == "skip"


@pytest.mark.parametrize("saved", [" STOP ", "Stop", "stop"])
def test_stale_payload_keeps_stop_mode_even_when_saved_value_is_not_canonical(web_cfg, saved):
    """The run path treats these as stop; a stale-tab save must not turn them into skip."""
    write, _ = web_cfg
    path = write(_existing_cfg(on_permanent_rejection=saved))
    api_config_update(MagicMock(), _update(mailbox="INBOX"))
    assert _saved(path)["on_permanent_rejection"] == "stop"


def test_stale_payload_does_not_write_a_mode_when_none_was_saved(web_cfg):
    write, _ = web_cfg
    cfg = _existing_cfg()
    del cfg["imap_accounts"][0]["on_permanent_rejection"]
    path = write(cfg)
    api_config_update(MagicMock(), _update(mailbox="INBOX"))
    assert _saved(path)["on_permanent_rejection"] is None


def test_stale_payload_normalizes_saved_skip_variants(web_cfg):
    write, _ = web_cfg
    path = write(_existing_cfg(on_permanent_rejection=" Skip "))
    api_config_update(MagicMock(), _update(mailbox="INBOX"))
    assert _saved(path)["on_permanent_rejection"] == "skip"


def test_invalid_rejection_mode_is_rejected_by_model():
    with pytest.raises(ValidationError):
        ImapAccountUpdate(
            id="x", host="h", username="u", on_permanent_rejection="explode"
        )


def test_primary_mailbox_name_is_saved_unchanged(web_cfg):
    write, _ = web_cfg
    path = write(_existing_cfg(mailbox="INBOX"))
    api_config_update(MagicMock(), _update(mailbox=" Work "))
    assert _saved(path)["mailbox"] == " Work "


def test_blank_primary_mailbox_saves_as_inbox(web_cfg):
    write, _ = web_cfg
    path = write(_existing_cfg(mailbox="Work"))
    api_config_update(MagicMock(), _update(mailbox="   "))
    assert _saved(path)["mailbox"] == "INBOX"


# --- save-time verification of the primary mailbox ---------------------------------


def test_changed_non_inbox_primary_is_verified(web_cfg):
    write, verify = web_cfg
    write(_existing_cfg(mailbox="INBOX"))
    api_config_update(MagicMock(), _update(mailbox="Work", password="pw"))
    assert verify.call_args.kwargs["include_primary"] is True


def test_unchanged_non_inbox_primary_is_not_reverified(web_cfg):
    write, verify = web_cfg
    write(_existing_cfg(mailbox="Work"))
    api_config_update(MagicMock(), _update(mailbox="Work", password="pw"))
    assert verify.call_args.kwargs["include_primary"] is False


def test_inbox_primary_is_not_verified(web_cfg):
    write, verify = web_cfg
    write(_existing_cfg(mailbox="Work"))
    api_config_update(MagicMock(), _update(mailbox="INBOX", password="pw"))
    assert verify.call_args.kwargs["include_primary"] is False


def _capture_credential_checks(monkeypatch) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr(web_ui, "_verify_imap_credentials", lambda **k: calls.append(k))
    return calls


@pytest.mark.parametrize("saved,submitted", [("Work", "Work"), ("Work", "INBOX"), ("INBOX", "INBOX")])
def test_password_check_logs_in_against_inbox(web_cfg, monkeypatch, saved, submitted):
    """A saved primary that has disappeared must not block saving valid credentials."""
    write, _ = web_cfg
    calls = _capture_credential_checks(monkeypatch)
    write(_existing_cfg(mailbox=saved))
    api_config_update(MagicMock(), _update(mailbox=submitted, password="pw"))
    assert [c["mailbox"] for c in calls] == ["INBOX"]


def test_password_check_with_new_custom_primary_uses_include_primary_not_login(
    web_cfg, monkeypatch
):
    write, verify = web_cfg
    calls = _capture_credential_checks(monkeypatch)
    write(_existing_cfg(mailbox="INBOX"))
    api_config_update(MagicMock(), _update(mailbox="Work", password="pw"))
    assert [c["mailbox"] for c in calls] == ["INBOX"]
    assert verify.call_args.kwargs["include_primary"] is True


def _legacy_update(**fields) -> ConfigUpdate:
    return ConfigUpdate(imap_password="pw", **fields)


def test_legacy_password_update_logs_in_against_inbox_when_primary_unchanged(
    web_cfg, monkeypatch
):
    write, _ = web_cfg
    calls = _capture_credential_checks(monkeypatch)
    write(_existing_cfg(mailbox="Work"))
    api_config_update(MagicMock(), _legacy_update())  # no mailbox submitted
    api_config_update(MagicMock(), _legacy_update(imap_mailbox="Work"))
    assert [c["mailbox"] for c in calls] == ["INBOX", "INBOX"]


def test_legacy_password_update_opens_a_newly_chosen_custom_primary(web_cfg, monkeypatch):
    write, _ = web_cfg
    calls = _capture_credential_checks(monkeypatch)
    write(_existing_cfg(mailbox="INBOX"))
    api_config_update(MagicMock(), _legacy_update(imap_mailbox="Work"))
    assert [c["mailbox"] for c in calls] == ["Work"]


def _fake_session(missing: set[str]):
    class Sess:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def mailbox_exists(self, name):
            return name not in missing

        def find_junk_mailbox(self, override=None):
            return override

    return Sess


def test_verify_skips_failed_folder_even_when_missing(monkeypatch):
    monkeypatch.setattr(
        "fetcher.imap_client.ImapImportSession",
        lambda **kwargs: _fake_session({"Failed"})(),
    )
    _verify_configured_mailboxes(
        host="h",
        port=993,
        username="u",
        password="p",
        imap_cfg={"mailbox": "INBOX", "check_spam_folder": False, "failed_mailbox": "Failed"},
    )


def test_verify_checks_archive_even_when_failed_is_missing(monkeypatch):
    monkeypatch.setattr(
        "fetcher.imap_client.ImapImportSession",
        lambda **kwargs: _fake_session({"Failed", "Done"})(),
    )
    with pytest.raises(ValueError, match="Done"):
        _verify_configured_mailboxes(
            host="h",
            port=993,
            username="u",
            password="p",
            imap_cfg={
                "mailbox": "INBOX",
                "check_spam_folder": False,
                "failed_mailbox": "Failed",
                "archive_mailbox": "Done",
            },
        )


def test_verify_primary_only_when_requested(monkeypatch):
    monkeypatch.setattr(
        "fetcher.imap_client.ImapImportSession",
        lambda **kwargs: _fake_session({"Work"})(),
    )
    cfg = {"mailbox": "Work", "check_spam_folder": False}
    _verify_configured_mailboxes(host="h", port=993, username="u", password="p", imap_cfg=cfg)
    with pytest.raises(ValueError, match="Work"):
        _verify_configured_mailboxes(
            host="h",
            port=993,
            username="u",
            password="p",
            imap_cfg=cfg,
            include_primary=True,
        )


# --- serialization ---------------------------------------------------------------


def test_safe_account_exposes_labels_and_rejection_mode_defaults():
    safe = _imap_account_to_safe({"id": "isp1", "host": "h", "username": "u", "mailbox": " Work "})
    assert safe.mailbox == " Work "
    assert safe.labels is None
    assert safe.on_permanent_rejection == "skip"
    assert safe.spam_policy.labels is None


def test_safe_account_blank_mailbox_shows_inbox():
    safe = _imap_account_to_safe({"id": "isp1", "host": "h", "username": "u", "mailbox": "  "})
    assert safe.mailbox == "INBOX"


def test_junk_policy_reads_labels_only_for_junk():
    raw = {"never_mark_spam": True, "labels": ["Reviewed"]}
    assert _policy_from_cfg(raw, junk=True).labels == ["Reviewed"]
    assert _policy_from_cfg(raw, junk=False).labels is None


def test_dump_policy_writes_labels_only_for_junk():
    pol = FolderPolicyFields(never_mark_spam=True)
    assert "labels" not in _dump_policy(pol)
    assert _dump_policy(pol, junk=True)["labels"] is None
    assert _dump_policy(FolderPolicyFields(labels=[]), junk=True)["labels"] == []


def test_dump_policy_keeps_previous_labels_when_payload_omits_them():
    pol = FolderPolicyFields(never_mark_spam=True)
    dumped = _dump_policy(pol, junk=True, prev={"labels": ["Old"]})
    assert dumped["labels"] == ["Old"]


# --- rejection warning plumbing --------------------------------------------------


def test_rejection_result_is_stored_per_account_and_cleared_when_clean():
    _record_rejection_result("rej-acct", {"rejected": 2, "rejection_warning": "uid=9 bad"})
    assert _rejection_state_for("rej-acct") == (2, "uid=9 bad")
    _record_rejection_result("rej-acct", {"rejected": 0, "rejection_warning": None})
    assert _rejection_state_for("rej-acct") == (0, None)


def test_rejection_state_is_separate_per_account():
    _record_rejection_result("rej-a", {"rejected": 1, "rejection_warning": "a"})
    _record_rejection_result("rej-b", {"rejected": 0, "rejection_warning": None})
    assert _rejection_state_for("rej-a") == (1, "a")
    assert _rejection_state_for("rej-b") == (0, None)


# --- Save button payload forwards the new per-account fields ----------------------


def test_save_handler_forwards_labels_and_rejection_mode():
    """The Save handler rebuilds each account entry; it must not drop these fields."""
    js = web_ui._APP_JS
    start = js.index("document.getElementById('btnSave').onclick")
    end = js.index("if (a.password) entry.password", start)
    block = js[start:end]
    # Forwarded as-is so null (default) stays distinct from [] (no labels).
    assert "labels: a.labels," in block
    assert "on_permanent_rejection: a.on_permanent_rejection," in block


# --- copy-all reports rejections -----------------------------------------------------


def _two_account_cfg() -> dict:
    cfg = _existing_cfg()
    second = dict(cfg["imap_accounts"][0], id="second")
    cfg["imap_accounts"].append(second)
    return cfg


def _copy_all_with(web_cfg, monkeypatch, results: dict[str, dict]):
    from contextlib import nullcontext

    write, _ = web_cfg
    write(_two_account_cfg())
    monkeypatch.setattr(web_ui, "setup_logging", lambda: None)
    monkeypatch.setattr(web_ui, "install_log_buffer", lambda: None)
    monkeypatch.setattr(web_ui, "pause_idle_connection", lambda **k: nullcontext())
    monkeypatch.setattr(web_ui, "run_copy_all", lambda **k: results[k["account_id"]])
    return web_ui.api_fetch_copy_all(MagicMock(), web_ui.CopyAllBody(delete_after=False))


def _copy_result(**over) -> dict:
    base = {
        "error": None,
        "imported": 0,
        "skipped_duplicate": 0,
        "deleted": 0,
        "rejected": 0,
        "rejection_warning": None,
    }
    base.update(over)
    return base


def test_copy_all_response_aggregates_rejected_count_and_warning(web_cfg, monkeypatch):
    out = _copy_all_with(
        web_cfg,
        monkeypatch,
        {
            "default": _copy_result(imported=2, rejected=2, rejection_warning="uid=1 bad; uid=2 bad"),
            "second": _copy_result(imported=1, rejected=1, rejection_warning="uid=9 bad"),
        },
    )
    assert out["rejected"] == 3
    assert out["rejection_warning"] == "default: uid=1 bad; uid=2 bad; second: uid=9 bad"
    assert out["imported"] == 3
    # Per-account state is still recorded for /api/status.
    assert web_ui._rejection_state_for("default")[0] == 2
    assert web_ui._rejection_state_for("second")[0] == 1


def test_copy_all_response_without_rejections_has_zero_and_no_warning(web_cfg, monkeypatch):
    out = _copy_all_with(
        web_cfg,
        monkeypatch,
        {"default": _copy_result(imported=1), "second": _copy_result(imported=1)},
    )
    assert out["rejected"] == 0
    assert out["rejection_warning"] is None


def test_copy_all_reports_rejections_even_when_a_later_account_fails(web_cfg, monkeypatch):
    out = _copy_all_with(
        web_cfg,
        monkeypatch,
        {
            "default": _copy_result(rejected=1, rejection_warning="uid=4 bad"),
            "second": _copy_result(error="Incomplete Gmail delivery for uid=5"),
        },
    )
    assert out["error"] == "second: Incomplete Gmail delivery for uid=5"
    assert out["rejected"] == 1
    assert out["rejection_warning"] == "default: uid=4 bad"


def test_copy_all_message_shows_rejected_count_for_success_and_error():
    js = web_ui._APP_JS
    start = js.index("document.getElementById('btnCopyAll').onclick")
    end = js.index("document.getElementById('gmail_use_label').onchange", start)
    block = js[start:end]
    assert "j.rejected" in block
    assert block.count("rejNote") >= 3  # defined once, used in the error and ok messages

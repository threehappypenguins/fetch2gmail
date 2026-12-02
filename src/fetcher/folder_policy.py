"""
Per-folder import policy: spam/calendar flags, failed/archive mailboxes, extra folders.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FolderPolicy:
    never_mark_spam: bool
    process_for_calendar: bool
    failed_mailbox: str | None
    archive_mailbox: str | None


@dataclass(frozen=True)
class ExtraFolder:
    mailbox: str
    labels: list[str]
    never_mark_spam: bool | None = None
    process_for_calendar: bool | None = None
    failed_mailbox: str | None = None
    archive_mailbox: str | None = None


def _optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("", "null", "none", "default"):
            return None
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
    return bool(value)


def _optional_mailbox(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _policy_dict(raw: Any) -> dict[str, Any]:
    return dict(raw) if isinstance(raw, dict) else {}


def parse_extra_folders(imap_cfg: dict[str, Any]) -> list[ExtraFolder]:
    """Parse extra_folders from an IMAP account config."""
    raw = imap_cfg.get("extra_folders")
    if not isinstance(raw, list):
        return []
    out: list[ExtraFolder] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        mailbox = _optional_mailbox(item.get("mailbox"))
        if not mailbox:
            continue
        labels_raw = item.get("labels") or []
        if isinstance(labels_raw, str):
            labels = [p.strip() for p in labels_raw.split(",") if p.strip()]
        elif isinstance(labels_raw, list):
            labels = [str(x).strip() for x in labels_raw if str(x).strip()]
        else:
            labels = []
        out.append(
            ExtraFolder(
                mailbox=mailbox,
                labels=labels,
                never_mark_spam=_optional_bool(item.get("never_mark_spam")),
                process_for_calendar=_optional_bool(item.get("process_for_calendar")),
                failed_mailbox=_optional_mailbox(item.get("failed_mailbox")),
                archive_mailbox=_optional_mailbox(item.get("archive_mailbox")),
            )
        )
    return out


def has_extra_folders(imap_cfg: dict[str, Any]) -> bool:
    """True when at least one extra folder is configured."""
    return bool(parse_extra_folders(imap_cfg))


def _first_bool(*values: bool | None, default: bool) -> bool:
    for v in values:
        if v is not None:
            return v
    return default


def _first_mailbox(*values: str | None) -> str | None:
    for v in values:
        if v:
            return v
    return None


def resolve_primary_policy(imap_cfg: dict[str, Any]) -> FolderPolicy:
    """Policy for the primary mailbox."""
    defaults = _policy_dict(imap_cfg.get("folder_defaults"))
    account_nms = bool(imap_cfg.get("never_mark_spam", True))
    return FolderPolicy(
        never_mark_spam=account_nms,
        process_for_calendar=_first_bool(
            _optional_bool(imap_cfg.get("process_for_calendar")),
            _optional_bool(defaults.get("process_for_calendar")),
            default=False,
        ),
        failed_mailbox=_first_mailbox(
            _optional_mailbox(imap_cfg.get("failed_mailbox")),
            _optional_mailbox(defaults.get("failed_mailbox")),
        ),
        archive_mailbox=_first_mailbox(
            _optional_mailbox(imap_cfg.get("archive_mailbox")),
            _optional_mailbox(defaults.get("archive_mailbox")),
        ),
    )


def resolve_extra_folder_policy(
    imap_cfg: dict[str, Any],
    folder: ExtraFolder,
) -> FolderPolicy:
    """Policy for one extra_folders row."""
    defaults = _policy_dict(imap_cfg.get("folder_defaults"))
    account_nms = bool(imap_cfg.get("never_mark_spam", True))
    return FolderPolicy(
        never_mark_spam=_first_bool(
            folder.never_mark_spam,
            _optional_bool(defaults.get("never_mark_spam")),
            default=account_nms,
        ),
        process_for_calendar=_first_bool(
            folder.process_for_calendar,
            _optional_bool(defaults.get("process_for_calendar")),
            default=False,
        ),
        failed_mailbox=_first_mailbox(
            folder.failed_mailbox,
            _optional_mailbox(defaults.get("failed_mailbox")),
        ),
        archive_mailbox=_first_mailbox(
            folder.archive_mailbox,
            _optional_mailbox(defaults.get("archive_mailbox")),
        ),
    )


def resolve_junk_policy(imap_cfg: dict[str, Any]) -> FolderPolicy:
    """
    Policy for the auto-detected junk/spam folder.

    Boolean fallbacks are fixed (never_mark_spam on, process_for_calendar off).
    failed/archive fall through spam_policy → folder_defaults → none.
    """
    spam = _policy_dict(imap_cfg.get("spam_policy"))
    defaults = _policy_dict(imap_cfg.get("folder_defaults"))
    return FolderPolicy(
        never_mark_spam=_first_bool(
            _optional_bool(spam.get("never_mark_spam")),
            default=True,
        ),
        process_for_calendar=_first_bool(
            _optional_bool(spam.get("process_for_calendar")),
            default=False,
        ),
        failed_mailbox=_first_mailbox(
            _optional_mailbox(spam.get("failed_mailbox")),
            _optional_mailbox(defaults.get("failed_mailbox")),
        ),
        archive_mailbox=_first_mailbox(
            _optional_mailbox(spam.get("archive_mailbox")),
            _optional_mailbox(defaults.get("archive_mailbox")),
        ),
    )


def mailbox_identity(name: str) -> str:
    """
    Canonical identity for comparing IMAP mailbox names.

    Strips surrounding whitespace and quotes. Only INBOX is case-insensitive
    (IMAP); all other names preserve exact server case (Work ≠ work).
    """
    cleaned = str(name or "").strip().strip('"').strip()
    if cleaned.upper() == "INBOX":
        return "INBOX"
    return cleaned


def same_mailbox(a: str, b: str) -> bool:
    """True when a and b name the same mailbox under IMAP identity rules."""
    return mailbox_identity(a) == mailbox_identity(b)


def normalize_dest_mailbox(source: str, dest: str | None) -> str | None:
    """Return dest if usable; None when unset or equal to source (INBOX-only CI)."""
    if not dest:
        return None
    if same_mailbox(dest, source):
        return None
    return dest


def configured_move_destinations(imap_cfg: dict[str, Any]) -> list[str]:
    """
    Failed/archive destination mailbox names from primary, extras, and junk policy.

    Used so a same-fetch drain does not reprocess messages that were just moved
    into these folders.
    """
    names: list[str] = []
    seen: set[str] = set()

    def _add(raw: str | None) -> None:
        name = _optional_mailbox(raw)
        if not name:
            return
        key = mailbox_identity(name)
        if not key or key in seen:
            return
        seen.add(key)
        names.append(name)

    primary = resolve_primary_policy(imap_cfg)
    _add(primary.failed_mailbox)
    _add(primary.archive_mailbox)
    for folder in parse_extra_folders(imap_cfg):
        policy = resolve_extra_folder_policy(imap_cfg, folder)
        _add(policy.failed_mailbox)
        _add(policy.archive_mailbox)
    junk = resolve_junk_policy(imap_cfg)
    _add(junk.failed_mailbox)
    _add(junk.archive_mailbox)
    return names


def labels_include_spam(labels: list[str] | None) -> bool:
    """True if any label name is SPAM (case-insensitive)."""
    if not labels:
        return False
    return any(str(x).strip().upper() == "SPAM" for x in labels)


def mailboxes_to_verify(imap_cfg: dict[str, Any]) -> list[str]:
    """Mailbox names that must exist on the ISP when saving config."""
    names: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        name = _optional_mailbox(raw)
        if not name:
            return
        key = mailbox_identity(name)
        if not key or key in seen:
            return
        seen.add(key)
        names.append(name)

    _add(imap_cfg.get("failed_mailbox"))
    _add(imap_cfg.get("archive_mailbox"))
    defaults = _policy_dict(imap_cfg.get("folder_defaults"))
    _add(defaults.get("failed_mailbox"))
    _add(defaults.get("archive_mailbox"))
    spam = _policy_dict(imap_cfg.get("spam_policy"))
    _add(spam.get("failed_mailbox"))
    _add(spam.get("archive_mailbox"))
    if bool(imap_cfg.get("check_spam_folder", True)):
        _add(imap_cfg.get("spam_mailbox"))
    for folder in parse_extra_folders(imap_cfg):
        _add(folder.mailbox)
        _add(folder.failed_mailbox)
        _add(folder.archive_mailbox)
    return names

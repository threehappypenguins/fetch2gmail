# Fetch2Gmail

Self-hosted email fetcher: **IMAP (ISP mailbox) → Gmail API import**. Replaces Gmail’s deprecated POP3 fetch.

- Watches one or more ISP mailboxes via **IMAPS** (port 993), using **IMAP IDLE** for near-realtime delivery when the server supports it (falls back to polling otherwise).
- Imports messages with **Gmail API** (not SMTP); applies a Gmail label, preserves headers and date. By default uses **`neverMarkSpam`** so Gmail’s spam classifier does not bury ISP→Gmail imports.
- Also drains the ISP **Junk/Spam** folder (auto-detected via IMAP `SPECIAL-USE \Junk` or common names; optional `spam_mailbox` override) into **Gmail Spam**. IDLE stays on the primary mailbox; when junk checking is on, scheduled wakes use `min(idle_refresh_minutes, poll_interval_minutes)`.
- Supports **multiple IMAP accounts in one process**, with optional **per-IMAP routing** to one or more Gmail accounts.
- Deletes from ISP only after Gmail confirms import. **Idempotent** (UID + message hash).

**Requirements:** Python 3.11+, IMAP credentials, Google Cloud project with Gmail API and OAuth2 (Web application).

---

## Use case 1: Headless Debian server

You use a **computer with a browser** (to get the token) and a **Debian server** (Odroid, Raspberry Pi, etc.) where the app runs. Follow the steps in order.

### On a computer with a browser (Windows or Linux)

**Step 1. Get credentials.json from Google Cloud**

1. Go to [Google Cloud Console](https://console.cloud.google.com/) → create or select a project.
2. **APIs & Services → Library** → search “Gmail API” → **Enable**.
3. **OAuth consent screen**: External → add app name → **Scopes** → add `https://www.googleapis.com/auth/gmail.modify` → **Test users** → add the Gmail address that will receive the imported mail.
4. **Credentials → Create credentials → OAuth client ID** → Application type **Web application**.
5. **Authorized redirect URIs** → add `http://127.0.0.1:8765/auth/gmail/callback` and `http://localhost:8765/auth/gmail/callback`.
6. Create → download the JSON. Save it as **credentials.json** in a folder (e.g. Desktop or `~/fetch2gmail-auth`).

**Step 2. Install Python 3.11+ and pipx**

- **Windows:** Install [Python 3.11+](https://www.python.org/downloads/) (check “Add Python to PATH”). Open Command Prompt or PowerShell: `pip install pipx` then `pipx ensurepath`. Close and reopen the terminal.
- **Linux:** `sudo apt install pipx` then `pipx ensurepath`. Reopen the terminal (or run `source ~/.bashrc`) so `~/.local/bin` is on PATH.

**Step 3. Install fetch2gmail**

```bash
pipx install fetch2gmail
```

**Step 4. Get the token**

In the **same folder** where **credentials.json** is, run:

```bash
fetch2gmail auth
```

A browser opens. Sign in with the **Gmail account that will receive the imported mail** and click Allow. **token.json** is saved in that folder. Press **Ctrl+C** to stop the auth server.

**Step 5. Copy these two files to the server**

Copy **credentials.json** and **token.json** to your Debian server. You will put them in the app data directory in the next section.

---

### On the Debian server

**Step 6. Create the data directory and add the files**

Pick one directory for all app files (e.g. `/opt/fetch2gmail` or `/home/odroid/fetch2gmail`). Create it and put **credentials.json** and **token.json** there:

```bash
sudo mkdir -p /opt/fetch2gmail
sudo chown "$USER" /opt/fetch2gmail
# Copy credentials.json and token.json into /opt/fetch2gmail (from step 5)
```

Use the same path in the steps below (replace `/opt/fetch2gmail` and the username if you use something else).

**Step 7. Install pipx and fetch2gmail on the server**

Run these from **any directory** (you do not need to be in `/opt/fetch2gmail`):

```bash
sudo apt install pipx
pipx ensurepath
# Log out and back in (or source ~/.bashrc) so ~/.local/bin is on PATH
pipx install fetch2gmail
```

The app will find your token and files in `/opt/fetch2gmail` because in step 9 you install a single systemd service that sets **WorkingDirectory** and **FETCH2GMAIL_CONFIG** to that directory. If you set the UI password from the CLI (step 8), **cd** into `/opt/fetch2gmail` first so **.ui_auth** is created there.

**Step 8. Set the UI username and password**

The web UI is protected by a username and password (stored as a hash in **.ui_auth**). You can set it from the CLI or from the UI:

- **From the CLI:** Run `cd /opt/fetch2gmail` then `fetch2gmail set-ui-password` and enter username and password when prompted.
- **From the UI:** If **.ui_auth** does not exist yet, open the web UI and you will see the Set UI password wizard. Set a username and password there; after that, the UI will require them (HTTP Basic Auth). You cannot create config or use the app until a UI password is set.

**Step 9. Install and enable the systemd service (one service: web UI + background fetch)**

One service runs the web UI and polls your ISP mailbox on a schedule (every 5 minutes by default). Generate the unit file and install it:

```bash
fetch2gmail install-service --user YOUR_USER --dir /opt/fetch2gmail -o /tmp/fetch2gmail.service
sudo mv /tmp/fetch2gmail.service /etc/systemd/system/fetch2gmail.service
sudo systemctl daemon-reload
sudo systemctl enable fetch2gmail
sudo systemctl start fetch2gmail
```

Replace **YOUR_USER** with the user that owns `/opt/fetch2gmail` (e.g. `odroid`). Replace **/opt/fetch2gmail** if you used a different data directory. The command finds `fetch2gmail` on your PATH; if it is elsewhere, add `--exec /path/to/fetch2gmail`.

Alternatively, print the unit file and pipe it into place:

```bash
fetch2gmail install-service --user YOUR_USER --dir /opt/fetch2gmail | sudo tee /etc/systemd/system/fetch2gmail.service > /dev/null
sudo systemctl daemon-reload
sudo systemctl enable fetch2gmail
sudo systemctl start fetch2gmail
```

**Step 10. Configure ISP mail in the web UI**

Open **http://\<server-ip\>:8765** in your browser (e.g. http://192.168.1.10:8765). Log in with the UI username and password from step 8. You will see the **initial setup** form. Enter your IMAP host, username, password, mailbox, and Gmail label, then click **Create config**. The app stores your password securely and will poll your ISP mailbox on a schedule (every 5 minutes by default). You do not need to edit any config file by hand.

**Done.** To watch logs: `journalctl -u fetch2gmail -f`.

---

## Use case 2: Device with a browser (one machine)

Everything runs on **one machine** (laptop or desktop) that has a browser. You get **token.json** via **`fetch2gmail auth`** (CLI); the web UI does not have "Sign in with Google". Then set a UI password and configure ISP mail in the UI. Follow the steps in order.

**Step 1. Get credentials.json from Google Cloud**

Same as Use case 1, step 1. Save **credentials.json** in a folder you will use as the app data directory (e.g. `~/fetch2gmail`).

**Step 2. Install Python 3.11+ and pipx**

Same as Use case 1, step 2 (Windows or Linux).

**Step 3. Install fetch2gmail**

```bash
pipx install fetch2gmail
```

**Step 4. Create the data directory and add credentials**

Create the folder and put **credentials.json** there (you do not have a token yet):

```bash
mkdir -p ~/fetch2gmail
# Copy credentials.json into ~/fetch2gmail
```

Use the same path in the steps below (replace `~/fetch2gmail` if you use something else).

**Step 5. Get token.json (CLI)**

**cd** into your data directory and run **`fetch2gmail auth`**. A browser opens; sign in with the Gmail account that will receive the imported mail and click Allow. **token.json** is saved in that folder. Press **Ctrl+C** to stop the auth server.

**Step 6. Install and enable the systemd service**

Same as Use case 1, step 9: one service (web UI + background fetch). Replace **YOUR_USER** and the path with yours:

```bash
fetch2gmail install-service --user YOUR_USER --dir /home/YOUR_USER/fetch2gmail | sudo tee /etc/systemd/system/fetch2gmail.service > /dev/null
sudo systemctl daemon-reload
sudo systemctl enable fetch2gmail
sudo systemctl start fetch2gmail
```

**Step 7. Set UI password and configure ISP mail**

Open **http://127.0.0.1:8765** in your browser. If **.ui_auth** does not exist yet, you will see the Set UI password wizard; set a username and password there (or run `fetch2gmail set-ui-password` from the CLI). Then use the **initial setup** form to enter your IMAP host, username, password, mailbox, and Gmail label, and click **Create config**. The app stores your password securely and the timer runs the fetch on the schedule you set (every 5 minutes by default).

**Done.**

---

## Reference

### OAuth redirect URI

Your Google OAuth client must use **Web application** (not Desktop) and have these **Authorized redirect URIs**:

- `http://127.0.0.1:8765/auth/gmail/callback`
- `http://localhost:8765/auth/gmail/callback`

Google does not allow redirect URIs that use an IP address. That is why the token must be obtained on a machine where the app can use localhost (Use case 1 steps 1–4 on a PC; Use case 2 on the same machine).

### Primary mailbox

`imap_accounts[].mailbox` (default `INBOX`) is the ISP folder the primary pass polls and IDLE watches. Any folder name works, for example `Work`.

- A blank value falls back to `INBOX`. A non-empty name is used exactly as written (spaces and letter case are kept), because it is part of the watermark key in `state.db`.
- Watermarks are keyed by account, mailbox name, and `UIDVALIDITY`. Changing the primary mailbox does not touch the old folder's watermark. The new folder starts from its own state (it is subject to `since_date`, like a new `INBOX`), and messages already in Gmail are not imported twice.
- When you save a **changed** primary mailbox that is not `INBOX`, the web UI checks that it exists on the server. Saves that leave the mailbox alone do not re-check it.
- If the primary mailbox is the same folder as the junk folder, it is drained once with the primary settings. The junk pass is skipped for it and logs why. Junk-only settings (`spam_policy.labels`, junk move folders) are ignored for that folder, and a warning is logged when they were set.

### Custom Gmail labels

Two optional lists control the labels applied to imported mail:

- `imap_accounts[].labels`: labels for the primary mailbox.
- `imap_accounts[].spam_policy.labels`: labels for the junk folder.

```json
"labels": ["Work", "Clients"]
```

- **Unset or `null`** (the default, and what 1.4.2 configs have): unchanged behavior. Primary messages get `INBOX` and the account ISP label. Junk messages get `SPAM`.
- **A list**: the labels are applied exactly as listed, and no automatic `INBOX` (primary) or `SPAM` (junk) is added. `[]` means no labels at all. Explicit labels win over `use_label` and `label` for the primary mailbox.
- Names are matched the same way as `extra_folders[].labels`: `INBOX`, `SENT`, `SPAM`, and similar built-in names match case-insensitively. Other names are user labels and are created if missing.
- **Junk and `SPAM`:** if junk labels do not include `SPAM`, `never_mark_spam` is forced on for the junk folder. This keeps Gmail's spam classifier from overriding the labels you chose. Listing `SPAM` keeps the account's `never_mark_spam` setting.
- The read/unread state still comes from the ISP read flag, whatever labels are set.

In the web UI, tick **Custom Gmail labels** and enter a comma-separated list. Leaving the box unticked saves `null`. Ticked with an empty list saves `[]`.

### ISP Junk / Spam folder

By default each fetch also drains the ISP junk folder into **Gmail Spam** (`check_spam_folder`, default `true`). The folder is auto-detected (`SPECIAL-USE \Junk`, then common names like `Junk` / `Spam` / `Bulk`). Set `spam_mailbox` to force a name, or set `check_spam_folder` to `false` to disable. Primary-mailbox `never_mark_spam` does not apply to this path. Custom junk labels are set with `spam_policy.labels` (see [Custom Gmail labels](#custom-gmail-labels)).

### Extra ISP folders

`extra_folders` polls additional ISP folders on the same cycle (IDLE stays on the primary mailbox). Each entry has a mailbox name and `labels` (Gmail label names). Built-in labels such as `INBOX`, `SENT`, and `SPAM` are matched by name (any case). Any other name is created as a user label. Labels are applied as listed — `INBOX` is not added unless you include it.

`folder_defaults` supplies never-mark-spam, process-for-calendar, a failed folder, and an archive folder when a folder leaves those blank. The account `never_mark_spam` checkbox still applies to the primary mailbox. `process_for_calendar` is off (No) by default for the primary mailbox and extra folders; leaving it blank/`null` means No. Set `true` on the account (primary), in `folder_defaults`, or on an individual extra folder to turn it on. Precedence is: per-folder (or account-level for the primary) value, then `folder_defaults`, then No. `spam_policy` covers the auto-detected junk folder (defaults: never mark spam on, process for calendar off). Failed and archive names on junk fall through to `folder_defaults` when blank.

- **Failed folder:** where a message Gmail permanently rejects (HTTP 400, or no From/Sender/Reply-To) is moved. The folder is created the first time it is needed, if it does not exist. If it is missing or cannot be created, the message stays on the ISP and is skipped (see [Permanent Gmail rejections](#permanent-gmail-rejections)). Transient errors stay in place and retry later.
- **Archive folder:** after a successful import the message is moved there instead of being deleted. With no archive folder, `delete_after_import` is unchanged. Archive folders are never created automatically; they must already exist, and they are checked when you save.

When junk checking or extra folders are set, IDLE’s scheduled wake is `min(idle_refresh_minutes, poll_interval_minutes)`.

### Permanent Gmail rejections

Gmail sometimes refuses a single message for good (HTTP 400, or no usable From/Sender/Reply-To). Transient errors (such as a 5xx or a dropped connection) are different: they stop the mailbox and are retried on the next cycle, as before.

**Default (`on_permanent_rejection: "skip"`, new in 1.5.0):**

1. If a failed folder is configured, the message is moved there, as in earlier versions. The folder is created if it is missing.
2. If there is no failed folder, or it cannot be created, the message **stays on the ISP**, is recorded in the `rejected_messages` table of `state.db`, and the watermark moves past it. Later messages in the same mailbox still import.
3. A recorded message is never fetched or retried again, including after a restart, until you clear it.
4. Each run reports `rejected` (the count) and `rejection_warning` (text for the UI and logs). A rejection is not counted as imported, and it does not make `error` non-empty.

**Systematic-failure guard:** if 5 permanent rejections happen in a row in one mailbox during a run (for example a bad label name or a broken account), those 5 are not kept. Their records are removed, the watermark goes back to where it was before the streak, the run sets `error`, and the mailbox stops. Fix the cause, then run again. Any successfully imported message between rejections resets the count.

**Old blocking behavior (`on_permanent_rejection: "stop"`):** this matches 1.4.2 exactly. A permanent rejection with no usable failed folder sets an error, leaves the watermark alone, and stops the mailbox so the same message is retried next cycle.

```json
"on_permanent_rejection": "stop"
```

**Clearing rejections** so the next run retries them:

```bash
fetch2gmail rejections list
fetch2gmail rejections clear --all
fetch2gmail rejections clear --account-id default --mailbox INBOX --uid 4212
```

`clear` removes matching records and moves each affected watermark back to just below the lowest cleared UID. Messages in that range that were already imported are skipped as duplicates, so nothing is imported twice. Add `--no-rewind` to skip the watermark change. `clear` refuses to run without a filter, so you must pass `--all`, or any of `--account-id`, `--mailbox`, `--uid`. `--all` clears everything, so it cannot be combined with the narrower filters.

With plain SQL (for example, if the CLI is not available), stop `fetch2gmail` first so an in-flight fetch cannot overwrite the watermark, then delete the records and lower the watermark:

```sql
-- what is recorded
SELECT account_id, mailbox, uid_validity, uid, reason, created_at FROM rejected_messages;

-- retry UIDs >= 4212 in INBOX (uid_validity 12345): remove records and move the watermark back
DELETE FROM rejected_messages
  WHERE account_id = 'default' AND mailbox = 'INBOX' AND uid_validity = 12345 AND uid >= 4212;
UPDATE uid_state SET last_processed_uid = 4211
  WHERE account_id = 'default' AND mailbox = 'INBOX' AND uid_validity = 12345
    AND last_processed_uid >= 4212;
```

Without the watermark change, the next run only sees UIDs above the current watermark, so the cleared messages would not be retried.

The web UI shows the latest run's rejected count and warning on the account card, and the dashboard fetch message includes the count.

### IMAP IDLE and poll interval

The background watcher in the web UI process prefers **IMAP IDLE** (RFC 2177) when the server advertises the `IDLE` capability. New mail can trigger an import immediately instead of waiting for the next poll. When junk checking or extra folders are configured, IDLE’s scheduled refresh is capped at the poll interval so those folders are drained even if the primary inbox is quiet.

- **`imap.use_idle`** (default `true`): enable IDLE when supported. Disable to force polling.
- **`imap.idle_refresh_minutes`** (default `25`): leave IDLE, send `NOOP`, and re-enter IDLE before the typical ~29-minute server timeout. Also enables TCP `SO_KEEPALIVE` and reconnects with exponential backoff on silent drops.
- **`poll_interval_minutes`** (default `5`): used when IDLE is missing or disabled.

All three can be changed in the web UI (Config) or in **config.json**.

**Manual smoke checks:** with IDLE supported, send yourself mail and confirm an import in the UI logs within seconds (look for `IDLE: mailbox update`). Set `use_idle` to `false` (or use a server without IDLE) and confirm fetches still run on the poll interval.

### Data directory

All app files live in **one directory**: **config.json**, **credentials.json**, **token.json**, and optionally **.env** (IMAP password; the UI can store it for you). The app creates **state.db** and **.ui_auth** there. Set **WorkingDirectory** and **FETCH2GMAIL_CONFIG** to this directory in systemd.

### Security

- Do not commit **credentials.json**, **token.json**, or **config.json** with secrets. Restrict file permissions to the user running the service.
- The UI is protected by a username and password in **.ui_auth** (when set). Get **token.json** via **`fetch2gmail auth`** (CLI only; there is no "Sign in with Google" in the UI).
- The Gmail scope requested is **gmail.modify** (read and modify labels/messages only).

### Multiple IMAP accounts (recommended: one process)

One Fetch2Gmail process can watch **multiple IMAP mailboxes** and import into one or more Gmail accounts. Configure this in the UI (**IMAP accounts** section) or in **config.json** via `imap_accounts`.

**Example: 3 IMAP → 1 Gmail**

```json
{
  "imap_accounts": [
    {
      "id": "isp1",
      "host": "imap.isp1.example",
      "port": 993,
      "username": "you@isp1.example",
      "password_env": "IMAP_PASSWORD_ISP1",
      "mailbox": "INBOX",
      "use_ssl": true,
      "delete_after_import": true,
      "gmail_token_paths": []
    },
    {
      "id": "isp2",
      "host": "imap.isp2.example",
      "username": "you@isp2.example",
      "password_env": "IMAP_PASSWORD_ISP2",
      "mailbox": "INBOX"
    },
    {
      "id": "isp3",
      "host": "imap.isp3.example",
      "username": "you@isp3.example",
      "password_env": "IMAP_PASSWORD_ISP3",
      "mailbox": "INBOX"
    }
  ],
  "gmail_accounts": [
    {
      "label": "ISP Mail",
      "credentials_path": "credentials.json",
      "token_path": "token.json"
    }
  ]
}
```

- Leave `gmail_token_paths` empty (or omit it) so that IMAP account imports into **all** configured Gmail accounts.
- To route one IMAP account to a subset of Gmail accounts, set `gmail_token_paths` to the matching `token_path` values (e.g. `["token.json"]`).
- Passwords are stored encrypted in **.env** under each account’s `password_env` key (default `IMAP_PASSWORD` for id `default`, otherwise `IMAP_PASSWORD_<ID>`).
- Legacy configs with a single top-level `"imap"` object still work (treated as one account with id `default`).

In the UI you can add/remove IMAP accounts and pick Gmail destinations per account. One systemd service / one UI port is enough.

### Multiple instances (optional isolation)

You can still run **multiple processes** (separate data directories and ports) when you want isolation across machines or fully separate configs. That is optional now that multi-IMAP works in one process.

**Second instance (example):**

1. Create a second data directory (e.g. `/opt/fetch2gmail2`) with its own **config.json**, credentials, and tokens.
2. Generate a second systemd unit and bind a different port:
   ```bash
   fetch2gmail install-service --user YOUR_USER --dir /opt/fetch2gmail2 -o /tmp/fetch2gmail2.service
   sudo mv /tmp/fetch2gmail2.service /etc/systemd/system/fetch2gmail2.service
   ```
   Edit `ExecStart=` to include `--port 8766`, then enable/start `fetch2gmail2`.
3. Open the first UI at **http://server:8765** and the second at **http://server:8766**.

### Troubleshooting

**"Background fetch skipped: IMAP password could not be decrypted"** — The encrypted IMAP password in **.env** was created with a different encryption key (e.g. different config directory or **.cookie_secret**). Re-enter the IMAP password in the UI (Config section) and Save to re-encrypt it.

To see what the service is doing (background poller, fetch results, errors), stream the logs:

```bash
journalctl -u fetch2gmail -f
```

You’ll see messages like "Poller: next fetch in Xs", "Poller: running fetch now", and "Background fetch: imported=...". Use **Ctrl+C** to stop following. For a second instance (e.g. **fetch2gmail2**), use `journalctl -u fetch2gmail2 -f`.

### CLI

| Command | Purpose |
|--------|---------|
| `fetch2gmail --version` | Show installed version. |
| `fetch2gmail auth` | Get **token.json** on a machine with a browser (opens http://127.0.0.1:8765). |
| `fetch2gmail set-ui-password` | Set UI username and password (hash in **.ui_auth**). |
| `fetch2gmail install-service` | Generate systemd unit file (one service: web UI + background fetch). Use `--user`, `--dir`, and optionally `--output` or pipe to `sudo tee`. |
| `fetch2gmail serve` | Run the web UI. By default uses the **current directory** for config, credentials, and token; use `--port` and `--host` as needed. See below. |
| `fetch2gmail run` | Run one fetch cycle. |
| `fetch2gmail run --dry-run` | Connect to ISP and show what would be imported; no Gmail import, no delete. |
| `fetch2gmail rejections list [--account-id ID] [--mailbox NAME]` | Show messages Gmail permanently rejected (they stay on the ISP and are skipped). |
| `fetch2gmail rejections clear --all` | Forget rejections so the next run retries them. Use `--account-id`, `--mailbox`, and/or `--uid` instead of `--all` to clear a subset (they cannot be combined with `--all`). Also accepts `--no-rewind`. |

**`fetch2gmail serve` — defaults and options**

- **Default:** The app uses the **current working directory** as the data directory: it looks for **config.json**, **credentials.json**, **token.json**, and **.env** in the directory you run the command from. So from a folder that already has those (or at least credentials and token), run `fetch2gmail serve` and open http://127.0.0.1:8765.
- **Options:**
  - **`--port 8766`** — Use a different port (default 8765). Useful if 8765 is in use or you run multiple instances.
  - **`--host 0.0.0.0`** — Bind to all interfaces (e.g. to reach the UI from another device on the LAN). Default is 127.0.0.1 (localhost only).
  - **`FETCH2GMAIL_CONFIG=/path/to/config.json`** — Use a different data directory. The path must be the **full path to config.json** inside that directory; the app will look for credentials, token, and .env in the same directory. Use this when you run `fetch2gmail serve` from one place (e.g. your git clone) but want to use config and data from another (e.g. `/home/sarah/Desktop/config.json`).

### Updating

To check your installed version: **`fetch2gmail --version`**.

**Upgrading to 1.5.0:** the only default behavior change is for permanent Gmail rejections. Before, a rejected message with no usable failed folder blocked its mailbox. Now it is skipped, recorded, and reported (see [Permanent Gmail rejections](#permanent-gmail-rejections)). To keep the old blocking behavior, set `"on_permanent_rejection": "stop"` on that IMAP account. Existing `config.json` and `state.db` files keep working; the new keys are optional and the new `rejected_messages` table is added automatically.

If you installed with **pipx**, upgrade to the latest release with:

```bash
pipx upgrade fetch2gmail
```

You do **not** need to stop the service, remove the systemd unit, or uninstall first. The service will use the new version the next time it runs (e.g. after a reboot), or restart it now to pick up the update:

```bash
sudo systemctl restart fetch2gmail
```

Your config, token, and data directory are unchanged.

### Uninstall

**Machine used only to get the token (no system service):** After copying **credentials.json** and **token.json** to the server, remove the app: `pipx uninstall fetch2gmail`. Reinstall with `pipx install fetch2gmail` if you need to run `fetch2gmail auth` again later.

**Machine where the app runs (system service + app):** To remove everything so you can reinstall or run from source and see your changes:

1. **Stop and disable the systemd service, then remove the unit file:**
   ```bash
   sudo systemctl stop fetch2gmail
   sudo systemctl disable fetch2gmail
   sudo rm /etc/systemd/system/fetch2gmail.service
   sudo systemctl daemon-reload
   ```
   (To confirm the service is gone: `systemctl status fetch2gmail` should report "not found".)

2. **Uninstall the app:**
   - **If you installed with pipx:** `pipx uninstall fetch2gmail`
   - **If you installed from source in a venv:** deactivate the venv (`deactivate`) and delete the project directory (e.g. `rm -rf ~/fetch2gmail`), or just use a different terminal and run from your dev clone with `pip install -e .` so the installed copy is no longer used.

3. **Optionally remove the data directory** (config, credentials, token, state, UI password file):
   ```bash
   rm -rf /opt/fetch2gmail
   ```
   Use the path you used as the data directory (e.g. `/opt/fetch2gmail` or `~/fetch2gmail`). Only do this if you no longer need the config or token; back them up first if you might reuse them.

**To test local changes:** Uninstall the system copy (steps 1 and 2 above), then from your git clone run `python3 -m venv .venv`, `source .venv/bin/activate`, `pip install -e .`. Use that terminal to run `fetch2gmail serve` (or reinstall the system service later with `fetch2gmail install-service` and point it at your data directory).

---

## Development / testing from source

To run from a git clone (e.g. to test changes before pushing):

1. **Clone and go into the repo:**
   ```bash
   git clone https://github.com/yourusername/fetch2gmail.git
   cd fetch2gmail
   ```

2. **Create and activate a virtual environment:**
   - **Linux / macOS:** `python3 -m venv .venv` then `source .venv/bin/activate`
   - **Windows (PowerShell):** `python -m venv .venv` then `.venv\Scripts\Activate.ps1`
   - **Windows (Command Prompt):** `python -m venv .venv` then `.venv\Scripts\activate.bat`

3. **Install the package in editable mode** (so changes in the repo are used when you run the app):
   ```bash
   pip install -e .
   ```
   Optional, for tests: `pip install -e ".[dev]"`

4. **Run and test** (use the same terminal with the venv active; no pipx needed—the editable install provides the `fetch2gmail` command):
   - **`fetch2gmail serve`** — Run the web UI. **Default: uses the current directory** for config, credentials, and token. So put **credentials.json** and **token.json** in your project directory (or any folder), **cd** there, run `fetch2gmail serve`, and open http://127.0.0.1:8765. Optionally add **`--port 8766`** to use another port. No need to set `FETCH2GMAIL_CONFIG` when you run from the directory that has your data.
   - **`fetch2gmail auth`** — Get token. **cd** into the directory that has **credentials.json** (or pass `--credentials` and `--token`), then run it; a browser opens for Google sign-in and **token.json** is written there. Use **`--port 8766`** if 8765 is in use.
   - **`fetch2gmail run`** or **`fetch2gmail run --dry-run`** — If you have **config.json** and secrets set up (again, run from the data directory or set `FETCH2GMAIL_CONFIG`).

**Using a different data directory:** If you want to run `fetch2gmail serve` from your git clone but use config and data from another folder (e.g. **credentials.json** and **token.json** on your Desktop), set **`FETCH2GMAIL_CONFIG`** to the full path to **config.json** in that folder (e.g. `FETCH2GMAIL_CONFIG=/home/sarah/Desktop/config.json`). **config.json** does not need to exist yet—the UI creates it when you complete the setup form.

5. **Before pushing: test the build** so the package still builds and you catch errors:
   ```bash
   pip install build
   python -m build
   ```
   This creates `dist/` with the sdist and wheel. See **docs/PUBLISHING.md** for Test PyPI and release steps.

---

## License

MIT. See **LICENSE**.

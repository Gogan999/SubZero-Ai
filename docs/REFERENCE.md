# SubZero Hub reference

## Develop and release

- Python 3.12/3.13, Starlette, Jinja2, SQLite, plain JS/CSS. Tests: `pip install -r requirements-dev.txt`, then
  `python -m unittest discover -s tests -t .`; gateway tests: `cd pi_gateway && node --test` (Node 22).
- Test mode: `start-test-mode.cmd` (Windows) or `scripts/run.sh --test-mode --open`. `FAKE_CLAUDE=1` gives canned
  replies; `ALERT-TEST` and `ERROR-TEST` in a message trigger an alert or a failure.
- Layout: `subzero_ai/web.py` (pages), `hub/` (core: roles, permissions, Slack router), `modules/` (tools),
  `approvals.py`, `generation.py`, `slack_*.py`, `store.py`/`db.py`, `pi_gateway/` (non-Anthropic models).
- Build: `python packaging/build_windows.py` makes `dist/SubZeroAI-windows.zip` (about 255 MB; every download pinned
  by SHA-256). Windows scripts are PowerShell 5.1, ASCII only.
- Release: bump `__version__` in `subzero_ai/__init__.py`, then publish a GitHub release with a new tag `v<version>`
  (lowercase v) targeting the branch that holds that version. `.github/workflows/release.yml` tests, builds and
  attaches the zip; `setup.cmd` installs the latest release.
- Live updates use server-sent events held in memory: run one copy of the app per database.

## Adding a tool

A tool is a folder in `subzero_ai/modules/` with one `Module` subclass, listed in `modules/__init__.py`. See
`modules/calendar/` (small) and `modules/timeclock/` (every hook).

```python
class NotesModule(Module):
    key = "notes"   # URL prefix, permission prefix, table prefix
    name = "Notes"
    permissions = (Permission("notes.view", "Read notes", frozenset({"admin", "mentor", "lead", "student"})),)
    migrations = ("CREATE TABLE notes_items (...);",)   # append only
```

Optional hooks: `routes()`, `nav(viewer)`, `home_card(services, viewer)`, `slack_home_blocks(services, viewer)`,
`on_dm(services, event, text)` (claim with `services.store.claim_dm_event`; return True to handle), `dm_help(services,
viewer)`, `on_action(...)` for action IDs starting `<key>:`, `commands` + `on_command(...)` (also add them to
`slack-manifest.yaml` and `setup_flow.slack_manifest`), and `tick(services)` every minute.

Rules: check permissions with `@page(require="notes.view")` or `viewer.can()`; `never_roles` for anything students must
never get. Templates go in `templates/<key>/`, extend `base.html`, and start with `{% block notice %}{% endblock %}`.
Session values that must survive sign-in are named `carry_*`. Tests go in `tests/test_<key>.py` with `Harness`.

## Look and feel

Use the classes and color tokens in `static/app.css` (`page`, `panel`, `subnav`, `data`, `who-in`, `button`); no
inline styles or raw colors. Check light and dark mode, 320 px and desktop widths, keyboard use and AA contrast.
Show status in words, not only color. Plain language for high-school students. Never show the team's name or number.

## Settings

Admins change everything on the **Settings** page. Database settings win over `config.env` and apply at once;
`config.env` settings marked restart wait for **Restart now**; a Windows environment variable beats both. Secrets live
only in `config.env`, are shown as their last four characters, and are left out of backups.

Code session settings (`config.env` keys):

| Key | Meaning |
| --- | --- |
| `CODE_COMMANDS`, `CODE_SANDBOX_COMMANDS` | Programs Claude may run on the PC, and also in a sandbox |
| `CODE_STUDENT_ACCESS` | Students may ask for Code sessions (needs a sandbox; off by default) |
| `CODE_STUDENT_FREE_REIN`, `CODE_MENTOR_FREE_REIN` | Changes and commands run in the sandbox without a click |
| `CODE_STUDENT_MAX_OPEN`, `CODE_STUDENT_DAILY_SESSIONS` | Open sessions per student, requests per 24 hours |
| `CODE_STUDENT_MAX_TURNS`, `CODE_STUDENT_COMMAND_TIMEOUT` | Replies per run, seconds per command |
| `CODE_SANDBOX` | `off`, `hyperv` or `fake` (testing only) |
| `SANDBOX_TTL_HOURS`, `SANDBOX_MAX_SESSIONS` | Sandbox lifetime and how many run at once |
| `SANDBOX_MEMORY_MB`, `SANDBOX_CPUS`, `SANDBOX_DISK_GB`, `SANDBOX_DISK_CAP_GB`, `SANDBOX_MIN_FREE_GB` | Sizes and disk limits |
| `SANDBOX_BASE_IMAGE`, `SANDBOX_SWITCH` | Base `.vhdx` and internal switch (`szsandbox-internal`) |
| `SANDBOX_HOST_ADDRESS`, `SANDBOX_PROXY_PORT` | Where the egress proxy listens (10.77.0.1:3128); restart after changing |
| `SANDBOX_ALLOWED_HOSTS`, `SANDBOX_ALLOWED_PORTS` | Sites and ports a sandbox may reach through the proxy |
| `SANDBOX_PROXY_MB_LIMIT`, `SANDBOX_PROXY_MAX_PER_SANDBOX` | Data per sandbox lifetime, open connections at once |
| `SANDBOX_GUEST_SUDO` | Passwordless sudo inside the sandbox only (off by default) |

## Slack app

`slack-manifest.yaml` (and **Create Slack app**) sets it up. Bot scopes: `chat:write`, `im:write`, `im:history`,
`groups:read`, `users:read`, `commands`. Events over Socket Mode: `message.im`, `app_home_opened`; Messages and Home
tabs on. Sign-in scopes: `openid`, `email`, `profile`. App-level token: `connections:write`. After changing scopes,
reinstall the app and re-copy the bot token.

DM commands: `in`, `out`, `status`, `hours`, `ask <question>` (starts an AI chat; thread replies continue it) and
`help`. Anything else gets the help list.

## Time Clock Shortcut API

`POST /timeclock/api/event` with `Authorization: Bearer <key>` (made on Phone setup, stored hashed) and JSON
`{"event": ...}`: empty or `toggle` and `nfc` clock in or out (or cancel a pending leave), `in`, `out`, and `leave`
(clocks out at that time once the grace period passes, unless the person is seen again). Replies are
`{"ok", "message", "action"}`; 401 for a bad key, 400 for an unknown event.

## Code sandboxes (one-time administrator steps)

Run these in an administrator PowerShell on the mini PC, from `C:\Program Files\SubZeroAI`. The app never runs them.

**Network.** `powershell -ExecutionPolicy Bypass -File scripts\sandbox-network.ps1 -Action Install` creates the
internal switch, gives the host 10.77.0.1/24 on it (Public profile, private VLAN), and adds the firewall rules that
let sandboxes reach only the proxy port. `-Action Check` lists anything missing; `-Action Remove` undoes it. Windows
Firewall's Public profile must be on. Sandbox creation refuses until the check passes.

### Base image signature check (Build)

Build checks `SHA256SUMS.gpg` with `gpg.exe` (Gpg4win). Import the Ubuntu cloud image key once, as the admin account,
after checking the fingerprint against https://ubuntu.com/tutorials/how-to-verify-ubuntu:

```
gpg --keyserver hkps://keyserver.ubuntu.com --recv-keys 0xD2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81
gpg --fingerprint 1A5D6C4C7DB87C81
```

The printed fingerprint must be `D2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81` (pinned in `sandbox-image.ps1`).

## Sandbox base image

```
powershell -ExecutionPolicy Bypass -File scripts\sandbox-image.ps1 -Action Build -ReleaseDate 20261015
```

A one-time administrator step that sets `SANDBOX_BASE_IMAGE`. Use the newest dated folder under
https://cloud-images.ubuntu.com/noble/ (`current` isn't accepted; needs 45 GB free); Build never overwrites an existing
disk. Its boot menu keeps the image's `search.fs_uuid` line and finds the root by PARTUUID, so cloud-init reads the
sandbox's seed (`ci.ds=NoCloud`). The app's user-data does not turn IPv6 off inside the guest; the host's adapter rules
deny all IPv6. Build downloads the image,
checks it against `SHA256SUMS` and `SHA256SUMS.gpg` (`-VerifySignature:$false` skips the signature, for tests only),
converts it to a read-only disk at `C:\ProgramData\SubZeroAI\sandbox\images\sandbox-base.vhdx`, saves its hash in
`sandbox-base.vhdx.sha256`, and prints the path to put in `SANDBOX_BASE_IMAGE`. `-Action Check` reports on the disk
(`-Action Check -Deep` also compares the hash); `-Action Remove` deletes it when no sandbox uses it. If a create fails
with "Access is denied", restore Hyper-V's read access:

```
icacls C:\ProgramData\SubZeroAI\sandbox\images\sandbox-base.vhdx /grant "*S-1-5-83-0:(R)"
```

## Known limits

- **Uploads as well as downloads.** The proxy allows listed sites (github.com and pypi.org by default) both ways.
- **No WSL fallback.** Only Hyper-V sandboxes exist.
- **The boot menu picks the last kernel alphabetically**, the newest only while version numbers have the same length.
  Check it after each new base image.
- **`ci.ds=NoCloud`** is the tested kernel argument; cloud-init 23.2 and later warn about it. Re-test a sandbox's
  start with each new Ubuntu release.

## Data and troubleshooting

Data lives in `C:\ProgramData\SubZeroAI`: `config.env`, `data\subzero.db`, `files\`, `prompts\`, `backups\`, `logs\`
(`subzero.log` and the service logs). `http://localhost:8787/healthz` reports status on the mini PC.

- Service didn't start: read `logs\subzero.log` and `SubZeroAI.err.log`, fix, run `setup.cmd` again.
- Cloudflare error page: the service is stopped, or the tunnel URL isn't `127.0.0.1:8787`.
- Sign-in fails: check the PC's clock and that `PUBLIC_URL` matches the address exactly; Slack's redirect URL is
  `PUBLIC_URL` + `/auth/slack/callback`.
- No approval cards or dead buttons: run `check-settings.cmd`; usually the bot isn't in the channel or
  `SLACK_APP_TOKEN` is wrong.
- Locked out of Slack sign-in: `http://localhost:8787/auth/recovery` with the recovery code, on the mini PC.

# SubZero Hub

The team's tools behind one Sign in with Slack, self-hosted on a Windows mini PC behind a Cloudflare Tunnel.

- **SubZero AI**: a chat with an AI (Claude by default). Students' messages wait for a mentor to approve them in
  Slack; the team can read approved chats. Mentors can run Code sessions against the team's repository.
- **Time Clock**: clock in and out from Slack (`in`, `out`, `/clock`, the Home tab), the website, a kiosk QR code, a
  Google Slides QR code or an iPhone Shortcut. Reminders and a nightly clock-out catch forgotten punches. CSV export,
  and import from Attendance Bot.
- **Calendar**: Google Calendar or `.ics` calendars, an agenda and month view; events can open the time clock.
- **Roles**: Coach, Mentor, Lead and Student, with permissions set on the Permissions page.

Developer and admin details are in [docs/REFERENCE.md](docs/REFERENCE.md).

## Install

You need: the mini PC (sleep off, "restore on AC power loss" on), a Cloudflare account with the team domain, a Slack
account that can install apps, and a Claude Console account. Allow about an hour.

1. **Tunnel.** In Cloudflare Zero Trust, go to **Networks → Tunnels**, create a tunnel, choose Windows and copy its
   token. Add a public hostname such as `hub.yourdomain.org`, type **HTTP**, URL **127.0.0.1:8787**.
2. **Installer.** Download `SubZeroAI-windows.zip` from the
   [latest release](https://github.com/Gogan999/SubZero-Ai/releases/latest), **Extract All**, and run `setup.cmd`.
   It installs the app and the tunnel as Windows services and opens the setup page.
3. **Setup page** (`http://localhost:8787/setup`, on the mini PC only):
   1. Enter the site address.
   2. Click **Create Slack app**, install it, make an app-level token with `connections:write`, and paste the tokens.
   3. Create the private **#claude-approvals** channel with the mentors, `/invite @SubZero Hub`, and pick it.
   4. Paste a Claude API key from a Console workspace with a spend limit.
   5. Add the coaches' Slack member IDs as admins.
   6. Keep the recovery code it shows.
4. **Check.** Sign in on a phone as a coach. **Settings** should show Slack working and a backup listed.

## Run and update

| On the mini PC, in `C:\Program Files\SubZeroAI` | |
| --- | --- |
| `setup.cmd` | Updates to the newest release (backs up first, rolls back if it fails), or repairs the install. |
| `back-up-now.cmd` / `restore.cmd` | Make a backup now / put one back. Backups run nightly and keep 14 days. |
| `check-settings.cmd` | Checks Slack and Claude and says what to fix. |
| `recovery-code.cmd` | Makes a new recovery code for `http://localhost:8787/auth/recovery`. |
| `uninstall.cmd` | Removes the app; keeps the data in `C:\ProgramData\SubZeroAI`. |

To try it without accounts, run `start-test-mode.cmd` from the extracted zip: it has sample people and a pretend AI.

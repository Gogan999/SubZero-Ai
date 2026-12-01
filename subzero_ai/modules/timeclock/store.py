"""Time clock data: entries, their edit log, personal keys for Shortcuts, and kiosks."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from ...db import Database
from . import rules

SETTINGS_KEY = "timeclock.settings"
SHORTCUT_KEY = "timeclock.shortcut_link"
SHORTCUT_LINK = re.compile(r"https://www\.icloud\.com/shortcuts/[A-Za-z0-9]{8,64}")
MAX_ENTRY = timedelta(hours=24)
KIOSK_SLOT_SECONDS = 30
SLIDES_SWITCH_HOURS = (3, 15)
SLIDES_GRACE = timedelta(minutes=20)
PAIR_MINUTES = 30

MIGRATIONS = (
    # Version 1: entries, their edit log, personal keys and kiosks
    """
    CREATE TABLE tc_entries (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id),
        clock_in TEXT NOT NULL,
        clock_out TEXT,
        in_source TEXT NOT NULL,
        out_source TEXT,
        flag TEXT,
        note TEXT,
        last_seen TEXT,
        next_reminder TEXT,
        leave_at TEXT,
        import_batch TEXT,
        deleted INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE UNIQUE INDEX tc_one_open ON tc_entries(user_id) WHERE clock_out IS NULL AND deleted = 0;
    CREATE INDEX tc_entries_user_in ON tc_entries(user_id, clock_in);

    CREATE TABLE tc_edits (
        id INTEGER PRIMARY KEY,
        entry_id INTEGER NOT NULL REFERENCES tc_entries(id),
        editor_id INTEGER REFERENCES users(id),
        action TEXT NOT NULL,
        before TEXT,
        after TEXT,
        created_at TEXT NOT NULL
    );

    CREATE TABLE tc_tokens (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id),
        token_hash TEXT NOT NULL UNIQUE,
        label TEXT NOT NULL,
        created_at TEXT NOT NULL,
        last_used_at TEXT,
        revoked_at TEXT
    );

    CREATE TABLE tc_kiosks (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        secret TEXT NOT NULL,
        pair_hash TEXT,
        pair_expires TEXT,
        created_at TEXT NOT NULL,
        last_seen_at TEXT,
        revoked_at TEXT
    );
    """,
    # Version 2: Slides codes, which change twice a day and are fetched from a secret image link
    """
    ALTER TABLE tc_kiosks ADD COLUMN kind TEXT NOT NULL DEFAULT 'screen';
    ALTER TABLE tc_kiosks ADD COLUMN image_hash TEXT;
    """,
)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(text: str) -> datetime:
    return datetime.fromisoformat(text)


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class Outcome:
    ok: bool
    message: str
    entry_id: int | None = None
    action: str = ""  # "in", "out", "stay" (a leave cancelled), or "" when nothing changed


class EntryError(ValueError):
    """An entry change that isn't allowed, with a sentence to show."""


class TimeClock:
    def __init__(self, db: Database, timezone_name: str, *, clock: Callable[[], datetime] | None = None,
                 events_open: Callable[[datetime], bool] | None = None):
        self.db = db
        self.tz = ZoneInfo(timezone_name)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.events_open = events_open or (lambda moment: False)

    # ------------------------------------------------------------------ settings and time
    def settings(self) -> rules.Settings:
        raw = self.db.get_kv(SETTINGS_KEY)
        return rules.Settings.from_dict(json.loads(raw) if raw else None)

    def save_settings(self, settings: rules.Settings, *, actor_id: int | None) -> None:
        self.db.set_kv(SETTINGS_KEY, json.dumps(settings.to_dict()))
        self.db.audit("timeclock_settings_changed", actor_id=actor_id, details=settings.to_dict())

    def shortcut_link(self) -> str:
        """The iCloud link of the shared Time Clock Shortcut, or ""."""
        return self.db.get_kv(SHORTCUT_KEY) or ""

    def set_shortcut_link(self, link: str, *, actor_id: int | None) -> None:
        """Saves or clears the shared Shortcut's iCloud link. Raises ValueError for anything else."""
        link = link.strip().split("#")[0].split("?")[0]
        if link and not SHORTCUT_LINK.fullmatch(link):
            raise ValueError("Paste the link from Share, then Copy iCloud Link. It starts with "
                             "https://www.icloud.com/shortcuts/")
        if link:
            self.db.set_kv(SHORTCUT_KEY, link)
        else:
            self.db.delete_kv(SHORTCUT_KEY)
        self.db.audit("timeclock_shortcut_link", actor_id=actor_id, details={"link": link})

    def now(self) -> datetime:
        return self.clock()

    def local(self, moment: datetime | str) -> datetime:
        if isinstance(moment, str):
            moment = parse_iso(moment)
        return moment.astimezone(self.tz)

    def from_local(self, day: date, at: time) -> datetime:
        return datetime.combine(day, at, tzinfo=self.tz).astimezone(timezone.utc)

    def window_open(self, moment: datetime | None = None) -> bool:
        moment = moment or self.now()
        return rules.window_open(self.settings(), self.local(moment)) or self.events_open(moment)

    def closed_message(self) -> str:
        now_local = self.local(self.now())
        return rules.opening_text(rules.next_opening(self.settings(), now_local), now_local.date())

    # ------------------------------------------------------------------ reading
    def entry(self, entry_id: int) -> sqlite3.Row | None:
        return self.db.one("SELECT * FROM tc_entries WHERE id = ? AND deleted = 0", (entry_id,))

    def open_entry(self, user_id: int) -> sqlite3.Row | None:
        return self.db.one("SELECT * FROM tc_entries WHERE user_id = ? AND clock_out IS NULL AND deleted = 0",
                           (user_id,))

    def entries(self, user_id: int, start: datetime, end: datetime) -> list[sqlite3.Row]:
        """A person's entries that started in [start, end), newest first."""
        return self.db.all("SELECT * FROM tc_entries WHERE user_id = ? AND deleted = 0 AND clock_in >= ? "
                           "AND clock_in < ? ORDER BY clock_in DESC", (user_id, iso(start), iso(end)))

    def seconds(self, row: sqlite3.Row) -> float:
        end = parse_iso(row["clock_out"]) if row["clock_out"] else self.now()
        return max((end - parse_iso(row["clock_in"])).total_seconds(), 0)

    def totals(self, start: datetime, end: datetime, user_id: int | None = None) -> dict[int, float]:
        """Seconds per person for entries that started in [start, end)."""
        sql = "SELECT * FROM tc_entries WHERE deleted = 0 AND clock_in >= ? AND clock_in < ?"
        params: tuple = (iso(start), iso(end))
        if user_id is not None:
            sql += " AND user_id = ?"
            params += (user_id,)
        result: dict[int, float] = {}
        for row in self.db.all(sql, params):
            result[row["user_id"]] = result.get(row["user_id"], 0) + self.seconds(row)
        return result

    def who_is_in(self) -> list[sqlite3.Row]:
        return self.db.all("SELECT e.*, u.name FROM tc_entries e JOIN users u ON u.id = e.user_id "
                           "WHERE e.clock_out IS NULL AND e.deleted = 0 ORDER BY u.name COLLATE NOCASE")

    def flagged(self) -> list[sqlite3.Row]:
        return self.db.all("SELECT e.*, u.name FROM tc_entries e JOIN users u ON u.id = e.user_id "
                           "WHERE e.flag IS NOT NULL AND e.deleted = 0 ORDER BY e.clock_in DESC")

    def edited_ids(self, entry_ids: list[int]) -> set[int]:
        """Which of these entries were changed after they were recorded."""
        if not entry_ids:
            return set()
        marks = ",".join("?" * len(entry_ids))
        return {r["entry_id"] for r in self.db.all(
            f"SELECT DISTINCT entry_id FROM tc_edits WHERE action = 'edit' AND entry_id IN ({marks})",
            tuple(entry_ids))}

    def week_start(self) -> datetime:
        today = self.local(self.now()).date()
        return self.from_local(today - timedelta(days=today.weekday()), time())

    def summary(self, user_id: int) -> dict[str, float]:
        """Seconds this week, in the last 30 days and this season."""
        now = self.now()
        today = self.local(now).date()
        season = self.from_local(rules.season_start(self.settings(), today), time())
        end = now + timedelta(days=1)
        return {
            "week": self.totals(self.week_start(), end, user_id).get(user_id, 0),
            "month": self.totals(now - timedelta(days=30), end, user_id).get(user_id, 0),
            "season": self.totals(season, end, user_id).get(user_id, 0),
        }

    # ------------------------------------------------------------------ clocking in and out
    def clock_in(self, user_id: int, source: str, *, any_time: bool = False) -> Outcome:
        now = self.now()
        current = self.open_entry(user_id)
        if current is not None:
            if current["leave_at"]:
                self.db.execute("UPDATE tc_entries SET leave_at = NULL, last_seen = ?, updated_at = ? WHERE id = ?",
                                (iso(now), iso(now), current["id"]))
            since = rules.when_text(self.local(current["clock_in"]), self.local(now).date())
            return Outcome(True, f"You've been clocked in since {since}.", current["id"])
        if not any_time and not self.window_open(now):
            return Outcome(False, self.closed_message())
        hours = self.settings().reminder_hours
        try:
            with self.db.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO tc_entries (user_id, clock_in, in_source, last_seen, next_reminder, created_at, "
                    "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (user_id, iso(now), source, iso(now), iso(now + timedelta(hours=hours)), iso(now), iso(now)))
                entry_id = cur.lastrowid
        except sqlite3.IntegrityError:
            current = self.open_entry(user_id)
            return Outcome(True, "You're already clocked in.", current["id"] if current else None)
        return Outcome(True, f"Clocked in at {rules.clock_text(self.local(now))}.", entry_id, "in")

    def clock_out(self, user_id: int, source: str, *, at: datetime | None = None, flag: str | None = None) -> Outcome:
        now = self.now()
        current = self.open_entry(user_id)
        if current is None:
            return Outcome(True, "You're not clocked in.")
        out = max(at or now, parse_iso(current["clock_in"]))
        self.db.execute("UPDATE tc_entries SET clock_out = ?, out_source = ?, flag = ?, leave_at = NULL, "
                        "next_reminder = NULL, updated_at = ? WHERE id = ?",
                        (iso(out), source, flag, iso(now), current["id"]))
        total = rules.duration_text((out - parse_iso(current["clock_in"])).total_seconds())
        message = f"Clocked out at {rules.clock_text(self.local(out))}. That's {total}."
        return Outcome(True, message, current["id"], "out")

    def toggle(self, user_id: int, source: str, *, any_time: bool = False, here: bool = False) -> Outcome:
        """Clocks in, or out. With here=True (a kiosk scan or NFC tap) during a Leave event's grace period, it cancels
        the leave and stays clocked in."""
        current = self.open_entry(user_id)
        if current is None:
            return self.clock_in(user_id, source, any_time=any_time)
        if here and current["leave_at"]:
            self.clock_in(user_id, source)
            return Outcome(True, "Welcome back. Leaving the building earlier won't clock you out.", current["id"],
                           "stay")
        return self.clock_out(user_id, source)

    def left(self, user_id: int) -> Outcome:
        """A Shortcuts "Leave" event: the entry closes at this time once the grace period passes."""
        current = self.open_entry(user_id)
        if current is None:
            return Outcome(True, "Not clocked in.")
        if not current["leave_at"]:
            now = self.now()
            self.db.execute("UPDATE tc_entries SET leave_at = ?, updated_at = ? WHERE id = ?",
                            (iso(now), iso(now), current["id"]))
        return Outcome(True, "Leaving noted.", current["id"])

    def still_here(self, entry_id: int) -> None:
        now = self.now()
        repeat = self.settings().reminder_repeat_hours
        self.db.execute("UPDATE tc_entries SET last_seen = ?, next_reminder = ?, updated_at = ? "
                        "WHERE id = ? AND clock_out IS NULL", (iso(now), iso(now + timedelta(hours=repeat)),
                                                                iso(now), entry_id))

    # ------------------------------------------------------------------ minute jobs
    def forget_old_imports(self, days: int = 1) -> int:
        """Deletes import previews nobody confirmed or cancelled within `days` days."""
        cutoff = (self.now() - timedelta(days=days)).isoformat()
        stale = []
        for row in self.db.all("SELECT key, value FROM kv WHERE key LIKE 'timeclock.import.%'"):
            try:
                created = json.loads(row["value"]).get("created", "")
            except ValueError:
                created = ""
            if created < cutoff:
                stale.append(row["key"])
        for key in stale:
            self.db.delete_kv(key)
        return len(stale)

    def reminders_due(self) -> list[sqlite3.Row]:
        """Open entries whose reminder time has come; each is returned once."""
        now = iso(self.now())
        rows = self.db.all("SELECT e.*, u.slack_user_id, u.name FROM tc_entries e JOIN users u ON u.id = e.user_id "
                           "WHERE e.clock_out IS NULL AND e.deleted = 0 AND e.next_reminder IS NOT NULL "
                           "AND e.next_reminder <= ?", (now,))
        for row in rows:
            self.db.execute("UPDATE tc_entries SET next_reminder = NULL WHERE id = ?", (row["id"],))
        return rows

    def close_departed(self) -> list[int]:
        """Closes entries whose Leave event is older than the grace period, at the time they left."""
        cutoff = self.now() - timedelta(minutes=self.settings().leave_grace_minutes)
        closed = []
        for row in self.db.all("SELECT * FROM tc_entries WHERE clock_out IS NULL AND deleted = 0 "
                               "AND leave_at IS NOT NULL AND leave_at <= ?", (iso(cutoff),)):
            self.clock_out(row["user_id"], "shortcut_leave", at=parse_iso(row["leave_at"]))
            closed.append(row["id"])
        return closed

    def auto_close(self) -> list[sqlite3.Row]:
        """Once a night, after the nightly time: closes entries opened before it at the last time each person was
        seen, flagged for a fix. Returns the entries it closed."""
        now_local = self.local(self.now())
        at = rules.parse_time(self.settings().auto_close)
        today = now_local.date().isoformat()
        if at is None or now_local.time() < at or self.db.get_kv("timeclock.auto_closed_on") == today:
            return []
        self.db.set_kv("timeclock.auto_closed_on", today)
        cutoff = iso(self.from_local(now_local.date(), at))
        rows = self.db.all("SELECT e.*, u.slack_user_id, u.name FROM tc_entries e JOIN users u ON u.id = e.user_id "
                           "WHERE e.clock_out IS NULL AND e.deleted = 0 AND e.clock_in < ?", (cutoff,))
        for row in rows:
            seen = max(parse_iso(row["clock_in"]), parse_iso(row["last_seen"] or row["clock_in"]))
            self.clock_out(row["user_id"], "auto_close", at=seen, flag="auto_closed")
        return rows

    # ------------------------------------------------------------------ editing
    def _check(self, user_id: int, start: datetime, end: datetime | None, skip_id: int | None) -> None:
        now = self.now()
        if start > now + timedelta(minutes=1):
            raise EntryError("The start time is in the future.")
        if end is not None:
            if end <= start:
                raise EntryError("The end time must be after the start time.")
            if end > now + timedelta(minutes=1):
                raise EntryError("The end time is in the future.")
            if end - start > MAX_ENTRY:
                raise EntryError("An entry can be at most 24 hours long.")
        overlap = self.db.one(
            "SELECT id FROM tc_entries WHERE user_id = ? AND deleted = 0 AND id != ? AND clock_in < ? "
            "AND COALESCE(clock_out, ?) > ?",
            (user_id, skip_id or 0, iso(end or now), iso(now), iso(start)))
        if overlap is not None:
            raise EntryError("That overlaps another entry.")

    def _log(self, conn: sqlite3.Connection, entry_id: int, editor_id: int | None, action: str,
             before: dict | None, after: dict | None) -> None:
        conn.execute("INSERT INTO tc_edits (entry_id, editor_id, action, before, after, created_at) "
                     "VALUES (?, ?, ?, ?, ?, ?)", (entry_id, editor_id, action,
                                                   json.dumps(before) if before else None,
                                                   json.dumps(after) if after else None, iso(self.now())))

    @staticmethod
    def _snapshot(row: sqlite3.Row) -> dict:
        return {"clock_in": row["clock_in"], "clock_out": row["clock_out"], "note": row["note"]}

    def add_entry(self, user_id: int, start: datetime, end: datetime, note: str, *, editor_id: int | None,
                  source: str = "edit", batch: str | None = None, flag: str | None = None) -> int:
        self._check(user_id, start, end, None)
        now = iso(self.now())
        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO tc_entries (user_id, clock_in, clock_out, in_source, out_source, note, import_batch, "
                "flag, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, iso(start), iso(end), source, source, note or None, batch, flag, now, now))
            self._log(conn, cur.lastrowid, editor_id, "import" if batch else "add", None,
                      {"clock_in": iso(start), "clock_out": iso(end), "note": note or None})
            return cur.lastrowid

    def edit_entry(self, entry_id: int, start: datetime, end: datetime | None, note: str, *,
                   editor_id: int | None) -> None:
        row = self.entry(entry_id)
        if row is None:
            raise EntryError("That entry doesn't exist.")
        if end is None and row["clock_out"] is not None:
            raise EntryError("Give the entry an end time.")
        self._check(row["user_id"], start, end, entry_id)
        after = {"clock_in": iso(start), "clock_out": iso(end) if end else None, "note": note or None}
        with self.db.transaction() as conn:
            closing = row["clock_out"] is None and end is not None
            conn.execute("UPDATE tc_entries SET clock_in = ?, clock_out = ?, note = ?, flag = NULL, out_source = ?, "
                         "leave_at = CASE WHEN ? THEN NULL ELSE leave_at END, "
                         "next_reminder = CASE WHEN ? THEN NULL ELSE next_reminder END, updated_at = ? WHERE id = ?",
                         (after["clock_in"], after["clock_out"], after["note"],
                          "edit" if closing else row["out_source"], closing, closing, iso(self.now()), entry_id))
            self._log(conn, entry_id, editor_id, "edit", self._snapshot(row), after)

    def delete_entry(self, entry_id: int, *, editor_id: int | None) -> None:
        row = self.entry(entry_id)
        if row is None:
            raise EntryError("That entry doesn't exist.")
        with self.db.transaction() as conn:
            conn.execute("UPDATE tc_entries SET deleted = 1, updated_at = ? WHERE id = ?", (iso(self.now()), entry_id))
            self._log(conn, entry_id, editor_id, "delete", self._snapshot(row), None)

    def history(self, entry_id: int) -> list[sqlite3.Row]:
        return self.db.all("SELECT ed.*, u.name AS editor FROM tc_edits ed LEFT JOIN users u ON u.id = ed.editor_id "
                           "WHERE ed.entry_id = ? ORDER BY ed.id", (entry_id,))

    def undo_import(self, batch: str, *, editor_id: int | None) -> int:
        rows = self.db.all("SELECT id FROM tc_entries WHERE import_batch = ? AND deleted = 0", (batch,))
        for row in rows:
            self.delete_entry(row["id"], editor_id=editor_id)
        return len(rows)

    # ------------------------------------------------------------------ personal keys
    def create_token(self, user_id: int, label: str) -> str:
        token = "tc_" + secrets.token_urlsafe(24)
        self.db.execute("INSERT INTO tc_tokens (user_id, token_hash, label, created_at) VALUES (?, ?, ?, ?)",
                        (user_id, digest(token), label.strip()[:60] or "Phone", iso(self.now())))
        return token

    def tokens(self, user_id: int) -> list[sqlite3.Row]:
        return self.db.all("SELECT * FROM tc_tokens WHERE user_id = ? AND revoked_at IS NULL ORDER BY id", (user_id,))

    def revoke_token(self, user_id: int, token_id: int) -> bool:
        cur = self.db.execute("UPDATE tc_tokens SET revoked_at = ? WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
                              (iso(self.now()), token_id, user_id))
        return cur.rowcount > 0

    def user_for_token(self, token: str) -> int | None:
        row = self.db.one("SELECT * FROM tc_tokens WHERE token_hash = ? AND revoked_at IS NULL", (digest(token),))
        if row is None:
            return None
        self.db.execute("UPDATE tc_tokens SET last_used_at = ? WHERE id = ?", (iso(self.now()), row["id"]))
        return row["user_id"]

    # ------------------------------------------------------------------ kiosks
    def kiosks(self) -> list[sqlite3.Row]:
        return self.db.all("SELECT * FROM tc_kiosks WHERE revoked_at IS NULL ORDER BY id")

    def kiosk(self, kiosk_id: int) -> sqlite3.Row | None:
        return self.db.one("SELECT * FROM tc_kiosks WHERE id = ? AND revoked_at IS NULL", (kiosk_id,))

    def create_kiosk(self, name: str) -> tuple[int, str]:
        """A new kiosk and its one-time pairing code."""
        now = self.now()
        code = secrets.token_urlsafe(16)
        cur = self.db.execute(
            "INSERT INTO tc_kiosks (name, secret, pair_hash, pair_expires, created_at) VALUES (?, ?, ?, ?, ?)",
            (name.strip()[:60] or "Shop door", secrets.token_hex(32), digest(code),
             iso(now + timedelta(minutes=PAIR_MINUTES)), iso(now)))
        return cur.lastrowid, code

    def create_slides(self, name: str) -> tuple[int, str]:
        """A new Slides code and its secret image link token."""
        token = secrets.token_urlsafe(24)
        cur = self.db.execute(
            "INSERT INTO tc_kiosks (name, kind, secret, image_hash, created_at) VALUES (?, 'slides', ?, ?, ?)",
            (name.strip()[:60] or "Slides", secrets.token_hex(32), digest(token), iso(self.now())))
        return cur.lastrowid, token

    def new_image_token(self, kiosk_id: int) -> str:
        """A new image link token for a Slides code; the old link stops working."""
        token = secrets.token_urlsafe(24)
        self.db.execute("UPDATE tc_kiosks SET image_hash = ? WHERE id = ? AND kind = 'slides'",
                        (digest(token), kiosk_id))
        return token

    def slides_for_image(self, kiosk_id: int, token: str) -> sqlite3.Row | None:
        """The Slides code an image link token belongs to."""
        row = self.kiosk(kiosk_id)
        if row is None or row["kind"] != "slides" or not row["image_hash"]:
            return None
        return row if hmac.compare_digest(row["image_hash"], digest(token)) else None

    def new_pairing_code(self, kiosk_id: int) -> str:
        code = secrets.token_urlsafe(16)
        self.db.execute("UPDATE tc_kiosks SET pair_hash = ?, pair_expires = ? WHERE id = ?",
                        (digest(code), iso(self.now() + timedelta(minutes=PAIR_MINUTES)), kiosk_id))
        return code

    def pair(self, code: str) -> int | None:
        """The kiosk a pairing code belongs to; each code works once, before it expires."""
        row = self.db.one("SELECT * FROM tc_kiosks WHERE pair_hash = ? AND kind = 'screen' AND revoked_at IS NULL",
                          (digest(code),))
        if row is None or row["pair_expires"] < iso(self.now()):
            return None
        self.db.execute("UPDATE tc_kiosks SET pair_hash = NULL, pair_expires = NULL WHERE id = ?", (row["id"],))
        return row["id"]

    def revoke_kiosk(self, kiosk_id: int) -> None:
        self.db.execute("UPDATE tc_kiosks SET revoked_at = ? WHERE id = ?", (iso(self.now()), kiosk_id))

    def kiosk_seen(self, kiosk_id: int) -> None:
        self.db.execute("UPDATE tc_kiosks SET last_seen_at = ? WHERE id = ?", (iso(self.now()), kiosk_id))

    def slides_period(self, moment: datetime | None = None) -> datetime:
        """When the Slides code in use at `moment` started: the last switch hour, local time."""
        local = self.local(moment or self.now())
        for hour in sorted(SLIDES_SWITCH_HOURS, reverse=True):
            start = local.replace(hour=hour, minute=0, second=0, microsecond=0)
            if start <= local:
                return start
        yesterday = local - timedelta(days=1)
        return yesterday.replace(hour=max(SLIDES_SWITCH_HOURS), minute=0, second=0, microsecond=0)

    def code_slot(self, kiosk: sqlite3.Row, moment: datetime) -> str:
        """A screen's 30-second slot, or a Slides code's half day."""
        if kiosk["kind"] == "slides":
            return "slides " + self.slides_period(moment).strftime("%Y-%m-%dT%H")
        return str(int(moment.timestamp()) // KIOSK_SLOT_SECONDS)

    def kiosk_code(self, kiosk: sqlite3.Row, slot: str | None = None) -> str:
        """The code in the kiosk's QR link for a slot (the current one by default)."""
        slot = self.code_slot(kiosk, self.now()) if slot is None else slot
        return hmac.new(kiosk["secret"].encode(), str(slot).encode(), hashlib.sha256).hexdigest()[:16]

    def kiosk_code_ok(self, kiosk: sqlite3.Row, code: str) -> bool:
        """True for the current code, or the one in use a slot ago (a screen) or SLIDES_GRACE ago (Slides)."""
        now = self.now()
        back = SLIDES_GRACE if kiosk["kind"] == "slides" else timedelta(seconds=KIOSK_SLOT_SECONDS)
        slots = {self.code_slot(kiosk, now), self.code_slot(kiosk, now - back)}
        return any(hmac.compare_digest(self.kiosk_code(kiosk, slot), code) for slot in slots)

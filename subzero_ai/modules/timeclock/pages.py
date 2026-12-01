"""The Time Clock's web pages, the kiosk, and the API that Shortcuts calls."""

from __future__ import annotations

import csv
import io
import json
import logging
import secrets
from datetime import date, datetime, time, timedelta
from typing import Any

import segno
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from ...roles import is_builtin_user, is_dev_user
from ...store import Viewer
from ...web import current_viewer, error_page, page, render, services
from . import EDIT_OTHERS, EDIT_OWN, USE, VIEW_ALL, clock_for, rules
from .importer import CsvImportError, match, parse_csv
from .store import EntryError, TimeClock, iso, parse_iso

log = logging.getLogger("subzero.timeclock")
NO_STORE = {"Cache-Control": "no-store"}

SOURCES = {"slack": "Slack", "web": "Website", "kiosk": "Kiosk", "nfc": "NFC tag", "shortcut": "Shortcut",
           "shortcut_leave": "Left the building", "auto_close": "Nightly clock-out", "edit": "Edited",
           "import": "Imported"}


# ---------------------------------------------------------------------- helpers
def flash(request: Request, text: str) -> None:
    request.session["flash"] = text


def target(request: Request, viewer: Viewer) -> tuple[Any, bool]:
    """The person a page is about (?user=), and whether the viewer may edit their time. None if not allowed."""
    s = services(request)
    raw = request.query_params.get("user", "")
    if not raw.isdigit() or int(raw) == viewer.id:
        return s.store.user(viewer.id), viewer.can(EDIT_OWN)
    row = s.store.user(int(raw))
    if row is None or not (viewer.can(VIEW_ALL) or viewer.can(EDIT_OTHERS)):
        return None, False
    return row, viewer.can(EDIT_OTHERS)


def may_edit(viewer: Viewer, user_id: int) -> bool:
    return viewer.can(EDIT_OWN) if user_id == viewer.id else viewer.can(EDIT_OTHERS)


def entry_view(clock: TimeClock, row, edited: set[int]) -> dict[str, Any]:
    start = clock.local(row["clock_in"])
    end = clock.local(row["clock_out"]) if row["clock_out"] else None
    return {"id": row["id"], "day": f"{start:%a %b} {start.day}", "start": rules.clock_text(start),
            "end": (rules.clock_text(end) + ("" if end.date() == start.date() else f" ({end:%b} {end.day})"))
            if end else "", "open": end is None, "duration": rules.duration_text(clock.seconds(row)),
            "how": SOURCES.get(row["in_source"], row["in_source"]),
            "how_out": SOURCES.get(row["out_source"] or "", row["out_source"] or ""),
            "flag": row["flag"], "edited": row["id"] in edited, "note": row["note"] or ""}


def entry_values(clock: TimeClock, row) -> dict[str, Any]:
    """The entry form's fields for an entry (or a new one today): a date, two times, and whether it ends the next
    day."""
    if row is None:
        return {"date": clock.local(clock.now()).date().isoformat(), "start": "", "end": "", "next_day": False,
                "note": ""}
    start = clock.local(row["clock_in"])
    end = clock.local(row["clock_out"]) if row["clock_out"] else None
    return {"date": start.date().isoformat(), "start": f"{start:%H:%M}", "end": f"{end:%H:%M}" if end else "",
            "next_day": bool(end and end.date() > start.date()), "note": row["note"] or ""}


def form_values(form) -> dict[str, Any]:
    """The entry form's fields as sent. Two date-times (start and end, without a date) become a date and two
    times."""
    values = {"date": str(form.get("date", "")).strip(), "start": str(form.get("start", "")).strip(),
              "end": str(form.get("end", "")).strip(), "next_day": form.get("next_day") == "1",
              "note": str(form.get("note", ""))}
    if not values["date"] and "T" in values["start"]:
        day, values["start"] = values["start"].split("T", 1)
        end_day, _, values["end"] = values["end"].partition("T") if "T" in values["end"] else ("", "", "")
        values["date"], values["next_day"] = day, bool(end_day and end_day > day)
    return values


def entry_times(clock: TimeClock, values: dict[str, Any]) -> tuple[datetime | None, datetime | None]:
    """The clock-in and clock-out from the form's date and times. None for one that's missing or can't be read."""
    try:
        day = date.fromisoformat(values["date"])
    except ValueError:
        return None, None
    start_at, end_at = rules.parse_time(values["start"][:5]), rules.parse_time(values["end"][:5])
    if not rules.sensible(day) or start_at is None:
        return None, None
    end = clock.from_local(day + timedelta(days=1 if values["next_day"] else 0), end_at) if end_at else None
    return clock.from_local(day, start_at), end


def day_range(request: Request, clock: TimeClock, days: int | None = None) -> tuple[date, date]:
    """The ?start= and ?end= dates (inclusive), defaulting to the last `days` days, or to this week so far."""
    today = clock.local(clock.now()).date()
    default = (today - timedelta(days=days - 1) if days else today - timedelta(days=today.weekday()), today)
    start, end = default
    try:
        if request.query_params.get("start"):
            start = date.fromisoformat(request.query_params["start"])
        if request.query_params.get("end"):
            end = date.fromisoformat(request.query_params["end"])
    except ValueError:
        pass
    if not (rules.sensible(start) and rules.sensible(end)):
        start, end = default
    return (start, end) if start <= end else (end, start)


def cell(text: str) -> str:
    """A CSV cell that a spreadsheet won't run as a formula."""
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def span(clock: TimeClock, start: date, end: date) -> tuple[datetime, datetime]:
    return clock.from_local(start, time()), clock.from_local(end + timedelta(days=1), time())


# ---------------------------------------------------------------------- my time
@page(require=USE)
async def my_time(request: Request, viewer: Viewer) -> Response:
    s = services(request)
    clock = clock_for(s)
    person, editable = target(request, viewer)
    if person is None:
        return error_page(request, viewer, 403, "Not allowed", "You can only see your own time.")
    now = clock.now()
    rows = clock.entries(person["id"], now - timedelta(days=60), now + timedelta(days=1))
    edited = clock.edited_ids([r["id"] for r in rows])
    current = clock.open_entry(person["id"])
    summary = clock.summary(person["id"])
    today = clock.local(now).date()
    return render(request, "timeclock/my.html", viewer, person=person, own=person["id"] == viewer.id,
                  editable=editable, entries=[entry_view(clock, r, edited) for r in rows],
                  current=current, since=rules.when_text(clock.local(current["clock_in"]), today) if current else "",
                  running=rules.duration_text(clock.seconds(current)) if current else "",
                  summary={k: rules.duration_text(v) for k, v in summary.items()},
                  open=clock.window_open() or viewer.can(EDIT_OTHERS), closed_message=clock.closed_message(),
                  flash=request.session.pop("flash", None), tools=tool_links(viewer))


def tool_links(viewer: Viewer) -> list[tuple[str, str]]:
    links = [("/timeclock", "My time"), ("/timeclock/phone", "Phone setup")]
    if viewer.can(VIEW_ALL) or viewer.can(EDIT_OTHERS):
        links.append(("/timeclock/team", "Team"))
    if viewer.can(EDIT_OTHERS):
        links.append(("/timeclock/admin", "Admin"))
    return links


@page(require=USE)
async def toggle(request: Request, viewer: Viewer) -> Response:
    s = services(request)
    outcome = clock_for(s).toggle(viewer.id, "web", any_time=viewer.can(EDIT_OTHERS))
    flash(request, outcome.message)
    if outcome.action:
        s.tasks.spawn(s.slack_router.publish_home(viewer.slack_user_id), name="slack-home")
    form = await request.form()
    back = str(form.get("next", ""))
    return RedirectResponse(back if back in ("/", "/timeclock") else "/timeclock", status_code=303)


# ---------------------------------------------------------------------- editing entries
@page(require=USE)
async def entry_form(request: Request, viewer: Viewer) -> Response:
    s = services(request)
    clock = clock_for(s)
    entry_id = request.path_params.get("eid")
    if entry_id is None:
        person, editable = target(request, viewer)
        if person is None or not editable:
            return error_page(request, viewer, 403, "Not allowed", "You can't add time for this person.")
        row, history = None, []
    else:
        row = clock.entry(entry_id)
        if row is None or not may_edit(viewer, row["user_id"]):
            return error_page(request, viewer, 404, "Not found", "That entry doesn't exist or isn't yours to edit.")
        person, history = s.store.user(row["user_id"]), clock.history(entry_id)
    dialog = request.query_params.get("partial") == "1"
    error = None if dialog else request.session.pop("tc_error", None)
    values = (None if dialog else request.session.pop("tc_values", None)) or entry_values(clock, row)
    action = f"/timeclock/entries/{row['id']}" if row else f"/timeclock/entries/new?user={person['id']}"
    return render(request, "timeclock/_entry_form.html" if dialog else "timeclock/entry.html", viewer,
                  person=person, row=row, values=values, error=error, dialog=dialog, action=action,
                  history=[{"who": h["editor"] or "System", "what": h["action"], "when": rules.when_text(
                      clock.local(h["created_at"]), clock.local(clock.now()).date())} for h in history],
                  back=back_link(viewer, person["id"]), tools=tool_links(viewer))


def from_dialog(request: Request) -> bool:
    """True for a save or delete sent by the pop-out editor, which wants JSON instead of a redirect."""
    return request.headers.get("x-requested-with") == "fetch"


def back_link(viewer: Viewer, user_id: int) -> str:
    return "/timeclock" if user_id == viewer.id else f"/timeclock?user={user_id}"


@page(require=USE)
async def entry_save(request: Request, viewer: Viewer) -> Response:
    s = services(request)
    clock = clock_for(s)
    form = await request.form()
    values = form_values(form)
    entry_id = request.path_params.get("eid")
    start, end = entry_times(clock, values)
    if entry_id is None:
        person, editable = target(request, viewer)
        if person is None or not editable:
            return error_page(request, viewer, 403, "Not allowed", "You can't add time for this person.")
        user_id, here = person["id"], f"/timeclock/entries/new?user={person['id']}"
    else:
        row = clock.entry(entry_id)
        if row is None or not may_edit(viewer, row["user_id"]):
            return error_page(request, viewer, 404, "Not found", "That entry doesn't exist or isn't yours to edit.")
        user_id, here = row["user_id"], f"/timeclock/entries/{entry_id}"
    try:
        if start is None or (values["end"] and end is None):
            raise EntryError("Pick a date and the times you clocked in and out.")
        if entry_id is None:
            if end is None:
                raise EntryError("Give the entry an end time.")
            clock.add_entry(user_id, start, end, values["note"].strip()[:300], editor_id=viewer.id)
        else:
            clock.edit_entry(entry_id, start, end, values["note"].strip()[:300], editor_id=viewer.id)
    except EntryError as exc:
        if from_dialog(request):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        request.session["tc_error"], request.session["tc_values"] = str(exc), values
        return RedirectResponse(here, status_code=303)
    flash(request, "Saved.")
    if from_dialog(request):
        return JSONResponse({"ok": True})
    return RedirectResponse(back_link(viewer, user_id), status_code=303)


@page(require=USE)
async def entry_delete(request: Request, viewer: Viewer) -> Response:
    clock = clock_for(services(request))
    row = clock.entry(request.path_params["eid"])
    if row is None or not may_edit(viewer, row["user_id"]):
        return error_page(request, viewer, 404, "Not found", "That entry doesn't exist or isn't yours to edit.")
    clock.delete_entry(row["id"], editor_id=viewer.id)
    flash(request, "Deleted the entry.")
    if from_dialog(request):
        return JSONResponse({"ok": True})
    return RedirectResponse(back_link(viewer, row["user_id"]), status_code=303)


# ---------------------------------------------------------------------- team
@page(require=VIEW_ALL)
async def team(request: Request, viewer: Viewer) -> Response:
    s = services(request)
    clock = clock_for(s)
    start, end = day_range(request, clock, days=7)
    totals = clock.totals(*span(clock, start, end))
    people = s.db.all("SELECT id, name FROM users WHERE active = 1 ORDER BY name COLLATE NOCASE")
    today = clock.local(clock.now()).date()
    inside = [{"id": r["user_id"], "name": r["name"],
               "since": rules.when_text(clock.local(r["clock_in"]), today),
               "for": rules.duration_text(clock.seconds(r))} for r in clock.who_is_in()]
    rows = [{"id": p["id"], "name": p["name"], "hours": rules.hours_text(totals.get(p["id"], 0)),
             "seconds": totals[p["id"]]} for p in people if p["id"] in totals]
    rows.sort(key=lambda r: -r["seconds"])
    return render(request, "timeclock/team.html", viewer, inside=inside, rows=rows, start=start, end=end,
                  total=rules.hours_text(sum(totals.values())), tools=tool_links(viewer),
                  can_edit=viewer.can(EDIT_OTHERS))


# ---------------------------------------------------------------------- admin
@page(require=EDIT_OTHERS)
async def admin(request: Request, viewer: Viewer) -> Response:
    return admin_view(request, viewer)


def admin_view(request: Request, viewer: Viewer, pairing: dict | None = None) -> Response:
    """The Admin page. A new pairing or image link is shown once, on a page the browser doesn't store."""
    s = services(request)
    clock = clock_for(s)
    settings = clock.settings()
    today = clock.local(clock.now()).date()
    flagged = [{"id": r["id"], "user_id": r["user_id"], "name": r["name"], **entry_view(clock, r, set())}
               for r in clock.flagged()]
    kiosks = [{"id": k["id"], "name": k["name"], "slides": k["kind"] == "slides",
               "seen": rules.when_text(clock.local(k["last_seen_at"]), today) if k["last_seen_at"] else "never"}
              for k in clock.kiosks()]
    batches = s.db.all("SELECT import_batch, COUNT(*) AS n, MIN(created_at) AS at FROM tc_entries WHERE "
                       "import_batch IS NOT NULL AND deleted = 0 GROUP BY import_batch ORDER BY at DESC")
    return render(request, "timeclock/admin.html", viewer, settings=settings, days=rules.DAYS, flagged=flagged,
                  kiosks=kiosks, batches=batches, pairing=pairing, shortcut_link=clock.shortcut_link(),
                  shortcut_error=request.session.pop("tc_shortcut_error", None),
                  api_url=s.settings.url("/timeclock/api/event"),
                  errors=request.session.pop("tc_errors", None), flash=request.session.pop("flash", None),
                  people=s.db.all("SELECT id, name FROM users WHERE active = 1 ORDER BY name COLLATE NOCASE"),
                  week_start=today - timedelta(days=today.weekday()), today=today,
                  season=rules.season_start(settings, today), tools=tool_links(viewer),
                  headers=NO_STORE if pairing else None)


@page(require=EDIT_OTHERS)
async def admin_settings(request: Request, viewer: Viewer) -> Response:
    form = await request.form()
    settings, errors = rules.validate_settings(dict(form))
    if errors:
        request.session["tc_errors"] = errors
    else:
        clock_for(services(request)).save_settings(settings, actor_id=viewer.id)
        flash(request, "Saved the time clock settings.")
    return RedirectResponse("/timeclock/admin#settings", status_code=303)


@page(require=EDIT_OTHERS)
async def shortcut_link(request: Request, viewer: Viewer) -> Response:
    form = await request.form()
    try:
        clock_for(services(request)).set_shortcut_link(str(form.get("link", "")), actor_id=viewer.id)
    except ValueError as exc:
        request.session["tc_shortcut_error"] = str(exc)
        return RedirectResponse("/timeclock/admin#shortcut", status_code=303)
    flash(request, "Saved the Shortcut link." if form.get("link") else "Removed the Shortcut link.")
    return RedirectResponse("/timeclock/admin#shortcut", status_code=303)


@page(require=EDIT_OTHERS)
async def kiosk_add(request: Request, viewer: Viewer) -> Response:
    s = services(request)
    form = await request.form()
    if form.get("kind") == "slides":
        kiosk_id, token = clock_for(s).create_slides(str(form.get("name", "")))
        s.db.audit("kiosk_added", actor_id=viewer.id, target_type="kiosk", target_id=kiosk_id)
        return admin_view(request, viewer, slides_link(s, kiosk_id, token))
    kiosk_id, code = clock_for(s).create_kiosk(str(form.get("name", "")))
    s.db.audit("kiosk_added", actor_id=viewer.id, target_type="kiosk", target_id=kiosk_id)
    return admin_view(request, viewer, {"id": kiosk_id, "url": s.settings.url(f"/timeclock/kiosk/pair/{code}")})


def slides_link(s, kiosk_id: int, token: str) -> dict:
    return {"id": kiosk_id, "slides": True, "url": s.settings.url(f"/timeclock/slides/{kiosk_id}/{token}.png")}


@page(require=EDIT_OTHERS)
async def kiosk_repair(request: Request, viewer: Viewer) -> Response:
    s = services(request)
    clock = clock_for(s)
    kiosk = clock.kiosk(request.path_params["kid"])
    if kiosk is None:
        return RedirectResponse("/timeclock/admin#kiosks", status_code=303)
    if kiosk["kind"] == "slides":
        token = clock.new_image_token(kiosk["id"])
        s.db.audit("kiosk_image_link", actor_id=viewer.id, target_type="kiosk", target_id=kiosk["id"])
        return admin_view(request, viewer, slides_link(s, kiosk["id"], token))
    code = clock.new_pairing_code(kiosk["id"])
    s.db.audit("kiosk_pairing_link", actor_id=viewer.id, target_type="kiosk", target_id=kiosk["id"])
    return admin_view(request, viewer, {"id": kiosk["id"], "url": s.settings.url(f"/timeclock/kiosk/pair/{code}")})


@page(require=EDIT_OTHERS)
async def kiosk_remove(request: Request, viewer: Viewer) -> Response:
    s = services(request)
    clock_for(s).revoke_kiosk(request.path_params["kid"])
    s.db.audit("kiosk_removed", actor_id=viewer.id, target_type="kiosk", target_id=request.path_params["kid"])
    flash(request, "Removed it. Its QR code stops working at once.")
    return RedirectResponse("/timeclock/admin#kiosks", status_code=303)


@page(require=EDIT_OTHERS)
async def export_csv(request: Request, viewer: Viewer) -> Response:
    s = services(request)
    clock = clock_for(s)
    start, end = day_range(request, clock)
    lo, hi = span(clock, start, end)
    out = io.StringIO()
    writer = csv.writer(out)
    if request.query_params.get("kind") == "totals":
        writer.writerow(["Name", "Slack ID", "Hours"])
        totals = clock.totals(lo, hi)
        for person in s.db.all("SELECT id, name, slack_user_id FROM users ORDER BY name COLLATE NOCASE"):
            if person["id"] in totals:
                writer.writerow([cell(person["name"]), person["slack_user_id"], rules.hours_text(totals[person["id"]])])
    else:
        writer.writerow(["Name", "Slack ID", "Clock in", "Clock out", "Hours", "Clocked in by", "Clocked out by",
                         "Flag", "Note"])
        rows = s.db.all("SELECT e.*, u.name, u.slack_user_id FROM tc_entries e JOIN users u ON u.id = e.user_id "
                        "WHERE e.deleted = 0 AND e.clock_in >= ? AND e.clock_in < ? ORDER BY u.name, e.clock_in",
                        (iso(lo), iso(hi)))
        for r in rows:
            writer.writerow([cell(r["name"]), r["slack_user_id"], clock.local(r["clock_in"]).strftime("%Y-%m-%d %H:%M"),
                             clock.local(r["clock_out"]).strftime("%Y-%m-%d %H:%M") if r["clock_out"] else "",
                             rules.hours_text(clock.seconds(r)), SOURCES.get(r["in_source"], r["in_source"]),
                             SOURCES.get(r["out_source"] or "", r["out_source"] or ""), r["flag"] or "",
                             cell(r["note"] or "")])
    s.db.audit("timeclock_exported", actor_id=viewer.id, details={"start": start.isoformat(),
                                                                  "end": end.isoformat()})
    name = f"time-{request.query_params.get('kind') or 'entries'}-{start}-to-{end}.csv"
    return PlainTextResponse(out.getvalue(), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---------------------------------------------------------------------- import
async def import_people(s) -> list[dict]:
    """Everyone a row can be matched to: people who have signed in, then Slack members who haven't yet."""
    people, known = [], set()
    for row in s.db.all("SELECT id, name, email, slack_user_id FROM users WHERE active = 1"):
        if is_builtin_user(row["slack_user_id"]) and not is_dev_user(row["slack_user_id"]):
            continue
        known.add(row["slack_user_id"])
        people.append({"key": f"u:{row['id']}", "name": row["name"],
                       "aliases": [row["name"], row["email"] or "", row["slack_user_id"]]})
    if s.slack is not None:
        try:
            members = await s.slack.workspace_members()
        except Exception:
            log.warning("Couldn't list the Slack workspace's members for an import", exc_info=True)
            members = []
        for m in members:
            guest = m.get("is_restricted") or m.get("is_ultra_restricted")
            if (m.get("deleted") or m.get("is_bot") or m.get("id") in known or m.get("id") == "USLACKBOT"
                    or (guest and not s.settings.allow_slack_guests)):
                continue
            profile = m.get("profile") or {}
            names = [profile.get("real_name"), profile.get("display_name"), m.get("real_name"), m.get("name")]
            names = [n for n in names if n]
            if names:
                people.append({"key": f"s:{m['id']}", "name": names[0],
                               "aliases": names + [profile.get("email") or "", m["id"]]})
    return people


def saved_preview(request: Request) -> tuple[str | None, dict | None]:
    key = request.session.get("tc_import")
    raw = services(request).db.get_kv(f"timeclock.import.{key}") if key else None
    return (key, json.loads(raw)) if raw else (None, None)


@page(require=EDIT_OTHERS)
async def import_page(request: Request, viewer: Viewer) -> Response:
    _, preview = saved_preview(request)
    return render(request, "timeclock/import.html", viewer, preview=preview, tools=tool_links(viewer),
                  error=request.session.pop("tc_error", None), flash=request.session.pop("flash", None))


@page(require=EDIT_OTHERS)
async def import_upload(request: Request, viewer: Viewer) -> Response:
    s = services(request)
    form = await request.form()
    upload = form.get("file")
    data = await upload.read() if upload is not None and hasattr(upload, "read") else b""
    try:
        preview = parse_csv(data[:5_000_000], clock_for(s), await import_people(s))
    except CsvImportError as exc:
        request.session["tc_error"] = str(exc)
        return RedirectResponse("/timeclock/import", status_code=303)
    old = request.session.get("tc_import")
    if old:
        s.db.delete_kv(f"timeclock.import.{old}")
    key = secrets.token_hex(8)
    preview["created"] = clock_for(s).now().isoformat()
    s.db.set_kv(f"timeclock.import.{key}", json.dumps(preview))
    request.session["tc_import"] = key
    return RedirectResponse("/timeclock/import", status_code=303)


@page(require=EDIT_OTHERS)
async def import_match(request: Request, viewer: Viewer) -> Response:
    s = services(request)
    key, preview = saved_preview(request)
    if preview is None:
        return RedirectResponse("/timeclock/import", status_code=303)
    form = await request.form()
    for index in range(len(preview["people"])):
        who = str(form.get(f"w{index}", ""))
        if f"p{index}" in form and any(p["who"] == who for p in preview["people"]):
            preview = match(preview, who, str(form.get(f"p{index}", "")))
    s.db.set_kv(f"timeclock.import.{key}", json.dumps(preview))
    flash(request, "Saved the matches.")
    return RedirectResponse("/timeclock/import", status_code=303)


@page(require=EDIT_OTHERS)
async def import_confirm(request: Request, viewer: Viewer) -> Response:
    s = services(request)
    clock = clock_for(s)
    key, preview = saved_preview(request)
    if preview is None:
        return RedirectResponse("/timeclock/import", status_code=303)
    request.session.pop("tc_import", None)
    s.db.delete_kv(f"timeclock.import.{key}")
    batch = f"import-{key}"
    names = dict(map(tuple, preview["options"]))
    users: dict[str, int] = {}
    added, skipped = 0, 0
    for row in preview["rows"]:
        if not row["key"] or row["problem"]:
            continue
        if row["key"] not in users:
            kind, _, ident = row["key"].partition(":")
            if kind == "s":
                users[row["key"]] = s.store.upsert_user(slack_user_id=ident, name=names.get(row["key"], ident),
                                                        role="student")["id"]
            else:
                users[row["key"]] = int(ident)
        try:
            clock.add_entry(users[row["key"]], parse_iso(row["start"]), parse_iso(row["end"]), row["note"],
                            editor_id=viewer.id, source="import", batch=batch, flag="long" if row["long"] else None)
            added += 1
        except EntryError:
            skipped += 1
    s.db.audit("timeclock_imported", actor_id=viewer.id, details={"batch": batch, "added": added, "skipped": skipped})
    flash(request, f"Imported {added} entries." + (f" Skipped {skipped} that overlapped others." if skipped else ""))
    return RedirectResponse("/timeclock/admin#import", status_code=303)


@page(require=EDIT_OTHERS)
async def import_cancel(request: Request, viewer: Viewer) -> Response:
    s = services(request)
    key = request.session.pop("tc_import", None)
    if key:
        s.db.delete_kv(f"timeclock.import.{key}")
    return RedirectResponse("/timeclock/import", status_code=303)


@page(require=EDIT_OTHERS)
async def import_undo(request: Request, viewer: Viewer) -> Response:
    count = clock_for(services(request)).undo_import(request.path_params["batch"], editor_id=viewer.id)
    flash(request, f"Removed {count} imported entries.")
    return RedirectResponse("/timeclock/admin#import", status_code=303)


# ---------------------------------------------------------------------- phone setup
@page(require=USE)
async def phone(request: Request, viewer: Viewer) -> Response:
    return phone_view(request, viewer)


def phone_view(request: Request, viewer: Viewer, new_key: str | None = None) -> Response:
    """The Phone setup page. A new key is shown once, on a page the browser doesn't store."""
    s = services(request)
    clock = clock_for(s)
    today = clock.local(clock.now()).date()
    keys = [{"id": k["id"], "label": k["label"],
             "used": rules.when_text(clock.local(k["last_used_at"]), today) if k["last_used_at"] else "Not yet"}
            for k in clock.tokens(viewer.id)]
    return render(request, "timeclock/phone.html", viewer, keys=keys, new_key=new_key,
                  api_url=s.settings.url("/timeclock/api/event"), shortcut_link=clock.shortcut_link(),
                  tools=tool_links(viewer),
                  flash=request.session.pop("flash", None), headers=NO_STORE if new_key else None)


@page(require=USE)
async def phone_key(request: Request, viewer: Viewer) -> Response:
    form = await request.form()
    return phone_view(request, viewer, clock_for(services(request)).create_token(viewer.id, str(form.get("label", ""))))


@page(require=USE)
async def phone_key_revoke(request: Request, viewer: Viewer) -> Response:
    if clock_for(services(request)).revoke_token(viewer.id, request.path_params["kid"]):
        flash(request, "Turned that key off. Shortcuts using it stop working.")
    return RedirectResponse("/timeclock/phone", status_code=303)


async def api_event(request: Request) -> Response:
    """POST from a Shortcut: Authorization: Bearer <key>, and {"event": "in" | "out" | "toggle" | "leave" | "nfc"}."""
    s = services(request)
    clock = clock_for(s)
    auth = request.headers.get("authorization", "")
    user_id = clock.user_for_token(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
    row = s.store.user(user_id) if user_id else None
    if row is None or not row["active"]:
        return JSONResponse({"ok": False, "message": "That key doesn't work. Make a new one on the Phone setup page."},
                            status_code=401)
    role = await s.directory.role_for(row["slack_user_id"])
    viewer = Viewer(id=row["id"], slack_user_id=row["slack_user_id"], name=row["name"], role=role,
                    permissions=s.directory.permissions_for(role))
    if not viewer.can(USE):
        return JSONResponse({"ok": False, "message": "You can't use the time clock."}, status_code=403)
    try:
        body = await request.json() if "json" in request.headers.get("content-type", "") else dict(await request.form())
    except ValueError:
        body = {}
    event = str(body.get("event") or "").strip().lower() or "toggle"
    any_time = viewer.can(EDIT_OTHERS)
    if event == "leave":
        outcome = clock.left(viewer.id)
    elif event == "in":
        outcome = clock.clock_in(viewer.id, "shortcut", any_time=any_time)
    elif event == "out":
        outcome = clock.clock_out(viewer.id, "shortcut")
    elif event in ("toggle", "nfc"):
        outcome = clock.toggle(viewer.id, "nfc" if event == "nfc" else "shortcut", any_time=any_time, here=True)
    else:
        return JSONResponse({"ok": False, "message": "The Shortcut sent something the Hub doesn't know. Send nothing "
                                                    "to clock in or out, or leave or nfc."}, status_code=400)
    if outcome.action:
        s.tasks.spawn(s.slack_router.publish_home(viewer.slack_user_id), name="slack-home")
    return JSONResponse({"ok": outcome.ok, "message": outcome.message, "action": outcome.action})


# ---------------------------------------------------------------------- kiosk
def kiosk_of(request: Request):
    kiosk_id = request.session.get("tc_kiosk")
    return clock_for(services(request)).kiosk(kiosk_id) if isinstance(kiosk_id, int) else None


async def kiosk_pair(request: Request) -> Response:
    kiosk_id = clock_for(services(request)).pair(request.path_params["code"])
    if kiosk_id is None:
        return error_page(request, None, 404, "Pairing link expired",
                          "Ask a coach for a new pairing link on the Time Clock's Admin page.")
    request.session.clear()
    request.session["tc_kiosk"] = kiosk_id
    return RedirectResponse("/timeclock/kiosk", status_code=303)


def kiosk_state(request: Request, kiosk) -> dict[str, Any]:
    s = services(request)
    clock = clock_for(s)
    clock.kiosk_seen(kiosk["id"])
    url = s.settings.url(f"/timeclock/k/{kiosk['id']}/{clock.kiosk_code(kiosk)}")
    svg = segno.make(url, error="m").svg_inline(dark="#142231", light="#ffffff", border=2, omitsize=True)
    names = [r["name"].split(" ")[0] for r in clock.who_is_in()]
    return {"svg": svg, "inside": names, "open": clock.window_open(), "closed_message": clock.closed_message()}


async def slides_image(request: Request) -> Response:
    """The current QR code of a Slides code, as a PNG, for the deck's script to fetch."""
    s = services(request)
    clock = clock_for(s)
    kiosk = clock.slides_for_image(request.path_params["kid"], request.path_params["token"])
    if kiosk is None:
        return PlainTextResponse("Not found.", status_code=404, headers=NO_STORE)
    clock.kiosk_seen(kiosk["id"])
    out = io.BytesIO()
    segno.make(s.settings.url(f"/timeclock/k/{kiosk['id']}/{clock.kiosk_code(kiosk)}"), error="m").save(
        out, kind="png", scale=12, border=2, dark="#142231")
    return Response(out.getvalue(), media_type="image/png",
                    headers={**NO_STORE, "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"})


async def kiosk_page(request: Request) -> Response:
    kiosk = kiosk_of(request)
    if kiosk is None:
        return error_page(request, None, 403, "This screen isn't a kiosk",
                          "A coach makes a pairing link on the Time Clock's Admin page and opens it here.")
    return render(request, "timeclock/kiosk.html", None, kiosk=kiosk, **kiosk_state(request, kiosk))


async def kiosk_code(request: Request) -> Response:
    kiosk = kiosk_of(request)
    if kiosk is None:
        return JSONResponse({"ok": False}, status_code=403)
    return JSONResponse({"ok": True, **kiosk_state(request, kiosk)}, headers={"Cache-Control": "no-store"})


async def scan(request: Request) -> Response:
    """A phone opened a kiosk's QR link. A sign-in in between keeps the scan for five minutes."""
    s = services(request)
    clock = clock_for(s)
    kiosk = clock.kiosk(request.path_params["kid"])
    code = request.path_params["code"]
    if code != "done":
        if kiosk is None or not clock.kiosk_code_ok(kiosk, code):
            again = ("Scan the code on the slide again. It changes at 3 am and 3 pm." if kiosk and
                     kiosk["kind"] == "slides" else "Scan the code on the screen again. It changes every 30 seconds.")
            return error_page(request, await current_viewer(request), 410, "That code has expired", again)
        request.session["carry_tc_scan"] = {"kiosk": kiosk["id"], "at": clock.now().timestamp()}
    pending = request.session.get("carry_tc_scan") or {}
    if kiosk is None or pending.get("kiosk") != kiosk["id"] or clock.now().timestamp() - pending.get("at", 0) > 300:
        return error_page(request, await current_viewer(request), 410, "That code has expired",
                          "Scan the code on the screen again.")
    viewer = await current_viewer(request)
    if viewer is None:
        request.session["next"] = f"/timeclock/k/{kiosk['id']}/done"
        return RedirectResponse("/login", status_code=303)
    request.session.pop("carry_tc_scan", None)
    if not viewer.can(USE):
        return error_page(request, viewer, 403, "Not allowed", "Your account can't use the time clock.")
    outcome = clock.toggle(viewer.id, "kiosk", any_time=viewer.can(EDIT_OTHERS), here=True)
    if outcome.action:
        s.tasks.spawn(s.slack_router.publish_home(viewer.slack_user_id), name="slack-home")
    return render(request, "timeclock/scan.html", viewer, outcome=outcome, tools=tool_links(viewer))


routes = [
    Route("/timeclock", my_time),
    Route("/timeclock/toggle", toggle, methods=["POST"]),
    Route("/timeclock/entries/new", entry_form),
    Route("/timeclock/entries/new", entry_save, methods=["POST"]),
    Route("/timeclock/entries/{eid:int}", entry_form),
    Route("/timeclock/entries/{eid:int}", entry_save, methods=["POST"]),
    Route("/timeclock/entries/{eid:int}/delete", entry_delete, methods=["POST"]),
    Route("/timeclock/team", team),
    Route("/timeclock/admin", admin),
    Route("/timeclock/admin/settings", admin_settings, methods=["POST"]),
    Route("/timeclock/admin/shortcut", shortcut_link, methods=["POST"]),
    Route("/timeclock/admin/kiosks", kiosk_add, methods=["POST"]),
    Route("/timeclock/admin/kiosks/{kid:int}/pair", kiosk_repair, methods=["POST"]),
    Route("/timeclock/admin/kiosks/{kid:int}/remove", kiosk_remove, methods=["POST"]),
    Route("/timeclock/export.csv", export_csv),
    Route("/timeclock/import", import_page),
    Route("/timeclock/import", import_upload, methods=["POST"]),
    Route("/timeclock/import/match", import_match, methods=["POST"]),
    Route("/timeclock/import/confirm", import_confirm, methods=["POST"]),
    Route("/timeclock/import/cancel", import_cancel, methods=["POST"]),
    Route("/timeclock/import/{batch:str}/undo", import_undo, methods=["POST"]),
    Route("/timeclock/phone", phone),
    Route("/timeclock/phone/keys", phone_key, methods=["POST"]),
    Route("/timeclock/phone/keys/{kid:int}/revoke", phone_key_revoke, methods=["POST"]),
    Route("/timeclock/api/event", api_event, methods=["POST"]),
    Route("/timeclock/slides/{kid:int}/{token:str}.png", slides_image),
    Route("/timeclock/kiosk", kiosk_page),
    Route("/timeclock/kiosk/code", kiosk_code),
    Route("/timeclock/kiosk/pair/{code:str}", kiosk_pair),
    Route("/timeclock/k/{kid:int}/{code:str}", scan),
]

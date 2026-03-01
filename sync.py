#!/usr/bin/env python3
"""
CalDAV ↔ Google Calendar Sync
Syncs your iDing (CalDAV) calendar with Google Calendar.

Usage:
    python sync.py                           # one-shot: CalDAV → Google
    python sync.py --direction both          # bidirectional, one-shot
    python sync.py --watch                   # repeat every 5 min
    python sync.py --watch --interval 60     # repeat every 60 s
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from textwrap import dedent

import icalendar
import recurring_ical_events
import requests as http_requests
from xml.etree import ElementTree as ET
from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

load_dotenv()

# ── Config ─────────────────────────────────────────────────────────────────────

GOOGLE_SCOPES = ["https://www.googleapis.com/auth/calendar"]
STATE_FILE    = Path("sync_state.json")
TOKEN_FILE    = Path("token.json")
CREDS_FILE    = Path("credentials.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


# ── State ──────────────────────────────────────────────────────────────────────
# { "<uid>": { "google_id": "...", "caldav_url": "...", "summary": "..." } }

def load_state() -> dict:
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, default=str))


# ── iCal (DingTalk / iDing) ───────────────────────────────────────────────────

def _extract_tzid(dt) -> str:
    """Extract IANA timezone name from a datetime object."""
    if not isinstance(dt, datetime) or dt.tzinfo is None:
        return ""
    tz = dt.tzinfo
    # zoneinfo.ZoneInfo → .key
    key = getattr(tz, "key", "")
    if key:
        return key
    # pytz → .zone
    zone = getattr(tz, "zone", "")
    if zone:
        return zone
    # UTC variants
    if dt.utcoffset() == timedelta(0):
        return "UTC"
    return str(tz)


def parse_ical_event(component) -> dict | None:
    """Parse an icalendar Event component into a normalized dict."""
    try:
        dtstart_prop = component.get("DTSTART")
        if dtstart_prop is None:
            return None
        start = dtstart_prop.dt
        dtend_prop = component.get("DTEND")
        end = dtend_prop.dt if dtend_prop else None

        return {
            "uid":         str(component.get("UID", "")),
            "summary":     str(component.get("SUMMARY", "(no title)")),
            "description": str(component.get("DESCRIPTION", "")),
            "location":    str(component.get("LOCATION", "")),
            "dtstart":     start,
            "dtend":       end,
            "tzid":        _extract_tzid(start),
        }
    except Exception as exc:
        log.warning(f"Skipping unreadable event: {exc}")
        return None


DAV_NS = "DAV:"


def _propfind_calendar_hrefs(base_url: str, auth: tuple[str, str]) -> list[tuple[str, str]]:
    """PROPFIND on the user principal to discover calendars. Returns [(href, name)]."""
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<d:propfind xmlns:d="DAV:"><d:prop>'
        '<d:resourcetype/><d:displayname/>'
        '</d:prop></d:propfind>'
    )
    resp = http_requests.request(
        "PROPFIND", base_url, auth=auth,
        headers={"Depth": "1", "Content-Type": "application/xml"},
        data=body, timeout=30,
    )
    resp.raise_for_status()

    root = ET.fromstring(resp.content)
    calendars: list[tuple[str, str]] = []
    for response in root.findall(f"{{{DAV_NS}}}response"):
        href = (response.findtext(f"{{{DAV_NS}}}href") or "").strip()
        propstat = response.find(f"{{{DAV_NS}}}propstat")
        if propstat is None:
            continue
        prop = propstat.find(f"{{{DAV_NS}}}prop")
        if prop is None:
            continue
        rt = prop.find(f"{{{DAV_NS}}}resourcetype")
        if rt is None:
            continue
        # Check if it's a calendar collection
        is_cal = rt.find("{urn:ietf:params:xml:ns:caldav}calendar") is not None
        if is_cal:
            name = prop.findtext(f"{{{DAV_NS}}}displayname") or "(unnamed)"
            calendars.append((href, name))
    return calendars


def _propfind_event_hrefs(cal_url: str, auth: tuple[str, str]) -> list[str]:
    """PROPFIND on a calendar to get event resource hrefs."""
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<d:propfind xmlns:d="DAV:"><d:prop>'
        '<d:resourcetype/><d:getcontenttype/>'
        '</d:prop></d:propfind>'
    )
    resp = http_requests.request(
        "PROPFIND", cal_url, auth=auth,
        headers={"Depth": "1", "Content-Type": "application/xml"},
        data=body, timeout=30,
    )
    resp.raise_for_status()

    root = ET.fromstring(resp.content)
    hrefs: list[str] = []
    for response in root.findall(f"{{{DAV_NS}}}response"):
        href = (response.findtext(f"{{{DAV_NS}}}href") or "").strip()
        if not href or href.rstrip("/") == cal_url.rstrip("/").split("//", 1)[-1].split("/", 1)[-1].rstrip("/"):
            continue
        # Skip if it's a collection (the calendar itself)
        propstat = response.find(f"{{{DAV_NS}}}propstat")
        if propstat is not None:
            prop = propstat.find(f"{{{DAV_NS}}}prop")
            if prop is not None:
                rt = prop.find(f"{{{DAV_NS}}}resourcetype")
                if rt is not None and rt.find(f"{{{DAV_NS}}}collection") is not None:
                    continue
        hrefs.append(href)
    return hrefs


def fetch_ical_events(
    range_start: datetime | None = None,
    range_end: datetime | None = None,
) -> list[dict]:
    """Fetch events from a CalDAV server via PROPFIND + GET (DingTalk-compatible).

    Recurring events (RRULE) are expanded into individual instances
    within [range_start, range_end].
    """
    url  = os.environ.get("CALDAV_URL", "").rstrip("/") + "/"
    user = os.environ.get("CALDAV_USERNAME", "")
    pwd  = os.environ.get("CALDAV_PASSWORD", "")
    cal_name = os.environ.get("CALDAV_CALENDAR_NAME", "")
    if not (url and user and pwd):
        raise EnvironmentError(
            "Missing config. Set CALDAV_URL, CALDAV_USERNAME, CALDAV_PASSWORD in .env"
        )

    # Default range: -1 hour to +7 days
    if range_start is None:
        range_start = datetime.now(timezone.utc) - timedelta(hours=1)
    if range_end is None:
        range_end = datetime.now(timezone.utc) + timedelta(days=7)

    auth = (user, pwd)
    from urllib.parse import urljoin

    # Discover calendars
    log.info(f"CalDAV: discovering calendars at {url}")
    calendars = _propfind_calendar_hrefs(url, auth)
    if not calendars:
        raise RuntimeError("CalDAV: no calendars found for this account")

    log.info(f"CalDAV: found {len(calendars)} calendar(s): "
             + ", ".join(name for _, name in calendars))

    # Pick calendar
    if cal_name:
        match = [(h, n) for h, n in calendars if n == cal_name]
        if not match:
            raise RuntimeError(
                f"CalDAV: calendar '{cal_name}' not found. "
                f"Available: {[n for _, n in calendars]}"
            )
        cal_href, cal_display = match[0]
    else:
        cal_href, cal_display = calendars[0]

    # Build full URL base
    base = url.split("/dav/")[0] if "/dav/" in url else url.rsplit("/", 2)[0]

    # Determine which calendars to fetch
    if cal_name:
        selected = [(h, n) for h, n in calendars if n == cal_name]
    else:
        # Sync ALL calendars
        selected = calendars

    events: list[dict] = []
    for cal_href, cal_display in selected:
        log.info(f"CalDAV: fetching '{cal_display}'")
        cal_url = base + cal_href

        event_hrefs = _propfind_event_hrefs(cal_url, auth)
        log.info(f"CalDAV:   {len(event_hrefs)} event resources")

        for href in event_hrefs:
            event_url = base + href
            resp = http_requests.get(event_url, auth=auth, timeout=15)
            if resp.status_code != 200:
                log.warning(f"CalDAV: GET {href} returned {resp.status_code}")
                continue
            ical_text = resp.text.strip()
            if not ical_text.startswith("BEGIN:VCALENDAR"):
                log.warning(f"CalDAV: skipping {href} (not iCal data)")
                continue
            cal = icalendar.Calendar.from_ical(ical_text)
            # Expand recurring events (RRULE) into individual instances
            expanded = recurring_ical_events.of(cal).between(range_start, range_end)
            for component in expanded:
                ev = parse_ical_event(component)
                if ev:
                    events.append(ev)

    log.info(f"CalDAV: parsed {len(events)} events total")
    return events


# ── Google Calendar ────────────────────────────────────────────────────────────

def google_connect():
    creds: Credentials | None = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), GOOGLE_SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not CREDS_FILE.exists():
                raise FileNotFoundError(
                    f"\n{CREDS_FILE} not found. To get it:\n"
                    "  1. Go to https://console.cloud.google.com\n"
                    "  2. New project → Enable 'Google Calendar API'\n"
                    "  3. APIs & Services → Credentials → Create OAuth 2.0 (Desktop app)\n"
                    "  4. Download JSON → save as credentials.json here\n"
                )
            flow  = InstalledAppFlow.from_client_secrets_file(str(CREDS_FILE), GOOGLE_SCOPES)
            creds = flow.run_local_server(port=8080)

        TOKEN_FILE.write_text(creds.to_json())
        log.info("Google: token saved to token.json")

    return build("calendar", "v3", credentials=creds)


def normalized_to_google_body(ev: dict) -> dict:
    start = ev["dtstart"]
    end   = ev.get("dtend")
    body  = {
        "summary":     ev.get("summary", ""),
        "description": ev.get("description", ""),
        "location":    ev.get("location", ""),
    }

    if isinstance(start, datetime):
        tz = ev.get("tzid") or "UTC"
        body["start"] = {"dateTime": start.isoformat(), "timeZone": tz}
        if isinstance(end, datetime):
            body["end"] = {"dateTime": end.isoformat(), "timeZone": tz}
        else:
            body["end"] = {"dateTime": (start + timedelta(hours=1)).isoformat(), "timeZone": tz}
    else:
        body["start"] = {"date": start.isoformat()}
        body["end"]   = {"date": (end if end else start + timedelta(days=1)).isoformat()}

    return body


# ── Sync: iCal → Google ──────────────────────────────────────────────────────

def sync_caldav_to_google(
    gsvc,
    gcal_id: str,
    state: dict,
) -> None:
    log.info("── CalDAV → Google ────────────────────────────")

    now = datetime.now(timezone.utc)
    week_ahead = now + timedelta(days=7)

    all_events = fetch_ical_events()
    caldav_evs: dict[str, dict] = {}
    for ev in all_events:
        dt = ev["dtstart"]
        if isinstance(dt, date) and not isinstance(dt, datetime):
            dt = datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc)
        elif dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if not (now - timedelta(hours=1) <= dt <= week_ahead):
            continue
        # Composite key: uid + start time (recurring events share the same uid)
        key = f"{ev['uid']}:{ev['dtstart'].isoformat()}"
        caldav_evs[key] = ev

    log.info(f"CalDAV: {len(caldav_evs)} events in the next 7 days")
    known_uids = set(state.keys())

    # Create / update in Google
    for uid, ev in caldav_evs.items():
        body = normalized_to_google_body(ev)
        if uid not in state:
            try:
                created = gsvc.events().insert(calendarId=gcal_id, body=body).execute()
                state[uid] = {
                    "google_id": created["id"],
                    "summary":   ev["summary"],
                }
                log.info(f"  + {ev['summary']}")
            except HttpError as e:
                log.error(f"  ! create failed '{ev['summary']}': {e}")
        else:
            gid = state[uid].get("google_id")
            if gid:
                try:
                    gsvc.events().update(calendarId=gcal_id, eventId=gid, body=body).execute()
                    log.info(f"  ↺ {ev['summary']}")
                except HttpError as e:
                    if e.resp.status == 404:
                        # Was deleted from Google manually — re-create
                        try:
                            created = gsvc.events().insert(calendarId=gcal_id, body=body).execute()
                            state[uid]["google_id"] = created["id"]
                            log.info(f"  + (re-created) {ev['summary']}")
                        except HttpError as e2:
                            log.error(f"  ! re-create failed: {e2}")
                    else:
                        log.error(f"  ! update failed '{ev['summary']}': {e}")

    # Delete from Google if removed from CalDAV
    for uid in known_uids - set(caldav_evs.keys()):
        gid = state[uid].get("google_id")
        if gid:
            try:
                gsvc.events().delete(calendarId=gcal_id, eventId=gid).execute()
                log.info(f"  - deleted: {state[uid].get('summary', uid)}")
            except HttpError as e:
                if e.resp.status not in (404, 410):  # already gone is fine
                    log.error(f"  ! delete failed: {e}")
        del state[uid]


# ── Entry point ────────────────────────────────────────────────────────────────

def run_sync(direction: str) -> None:
    state   = load_state()
    gcal_id = os.getenv("GOOGLE_CALENDAR_ID", "primary")
    gsvc    = google_connect()

    if direction in ("caldav_to_google", "both"):
        sync_caldav_to_google(gsvc, gcal_id, state)

    if direction in ("google_to_caldav", "both"):
        log.warning("Google → CalDAV sync is not supported (server is read-only iCal subscription)")

    save_state(state)
    log.info("Done.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sync iDing (CalDAV) ↔ Google Calendar",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=dedent("""\
            Examples:
              python sync.py                           # one-shot: CalDAV → Google
              python sync.py --direction both          # bidirectional, one-shot
              python sync.py --watch                   # repeat every 5 min
              python sync.py --watch --interval 60     # repeat every 60 s
        """),
    )
    parser.add_argument(
        "--direction",
        choices=["caldav_to_google", "google_to_caldav", "both"],
        default="caldav_to_google",
        help="Sync direction (default: caldav_to_google)",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Keep running and sync on --interval schedule",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=300,
        help="Seconds between syncs in watch mode (default: 300)",
    )
    args = parser.parse_args()

    if args.watch:
        log.info(f"Watch mode: syncing every {args.interval}s. Press Ctrl+C to stop.")
        while True:
            try:
                run_sync(args.direction)
            except Exception as exc:
                log.error(f"Sync error: {exc}")
            time.sleep(args.interval)
    else:
        run_sync(args.direction)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Telegram bot that shows free calendar slots.

Run:  python bot.py
"""
from __future__ import annotations

import functools
import logging
import os
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from sync import google_connect

load_dotenv()

# ── Config ─────────────────────────────────────────────────────────────────────
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_USER_ID = int(os.environ["TELEGRAM_USER_ID"])
GOOGLE_CALENDAR_ID = os.getenv("GOOGLE_CALENDAR_ID", "primary")

MOSCOW_TZ = ZoneInfo("Europe/Moscow")
WORK_START = time(10, 0)
WORK_END = time(19, 0)
WORK_DAYS = {0, 1, 2, 3, 4}  # Mon-Fri

DAY_NAMES_RU = {
    0: "Понедельник",
    1: "Вторник",
    2: "Среда",
    3: "Четверг",
    4: "Пятница",
    5: "Суббота",
    6: "Воскресенье",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ── Google Calendar helpers ────────────────────────────────────────────────────


def fetch_busy_slots(day: datetime) -> list[tuple[datetime, datetime]]:
    """Return sorted busy intervals for *day* in Moscow timezone."""
    service = google_connect()

    day_start = datetime.combine(day, time.min, tzinfo=MOSCOW_TZ)
    day_end = datetime.combine(day, time.max, tzinfo=MOSCOW_TZ)

    result = (
        service.events()
        .list(
            calendarId=GOOGLE_CALENDAR_ID,
            timeMin=day_start.isoformat(),
            timeMax=day_end.isoformat(),
            singleEvents=True,
            orderBy="startTime",
        )
        .execute()
    )

    busy: list[tuple[datetime, datetime]] = []
    for ev in result.get("items", []):
        start_raw = ev["start"]
        end_raw = ev["end"]

        if "dateTime" in start_raw:
            s = datetime.fromisoformat(start_raw["dateTime"]).astimezone(MOSCOW_TZ)
            e = datetime.fromisoformat(end_raw["dateTime"]).astimezone(MOSCOW_TZ)
        elif "date" in start_raw:
            # All-day event blocks the entire working window
            s = datetime.combine(day, WORK_START, tzinfo=MOSCOW_TZ)
            e = datetime.combine(day, WORK_END, tzinfo=MOSCOW_TZ)
        else:
            continue

        busy.append((s, e))

    busy.sort(key=lambda x: x[0])
    return busy


def compute_free_slots(day: datetime) -> list[tuple[time, time]]:
    """Free working-hour slots for *day* (empty list for weekends)."""
    if day.weekday() not in WORK_DAYS:
        return []

    work_start = datetime.combine(day, WORK_START, tzinfo=MOSCOW_TZ)
    work_end = datetime.combine(day, WORK_END, tzinfo=MOSCOW_TZ)

    # Clip to working hours
    clipped: list[tuple[datetime, datetime]] = []
    for s, e in fetch_busy_slots(day):
        s = max(s, work_start)
        e = min(e, work_end)
        if s < e:
            clipped.append((s, e))

    if not clipped:
        return [(WORK_START, WORK_END)]

    # Merge overlapping / adjacent
    merged: list[tuple[datetime, datetime]] = [clipped[0]]
    for s, e in clipped[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))

    # Subtract from working window
    free: list[tuple[time, time]] = []
    cursor = work_start
    for bs, be in merged:
        if cursor < bs:
            free.append((cursor.time(), bs.time()))
        cursor = max(cursor, be)
    if cursor < work_end:
        free.append((cursor.time(), work_end.time()))

    return free


# ── Formatting ─────────────────────────────────────────────────────────────────


def _fmt_time(t: time) -> str:
    return t.strftime("%H:%M")


def _fmt_duration(start: time, end: time, day: datetime) -> str:
    delta = datetime.combine(day, end) - datetime.combine(day, start)
    h, rem = divmod(delta.seconds, 3600)
    m = rem // 60
    if h and m:
        return f"{h}ч {m}мин"
    if h:
        return f"{h}ч"
    return f"{m}мин"


def format_day(day: datetime, slots: list[tuple[time, time]]) -> str:
    header = f"{DAY_NAMES_RU[day.weekday()]}, {day.strftime('%d.%m.%Y')}"

    if day.weekday() not in WORK_DAYS:
        return f"{header}\n  Выходной"
    if not slots:
        return f"{header}\n  Нет свободных слотов"

    lines = [header]
    for s, e in slots:
        lines.append(f"  {_fmt_time(s)} – {_fmt_time(e)}  ({_fmt_duration(s, e, day)})")
    return "\n".join(lines)


def _round_up_5(t: time) -> time:
    """Round time up to the nearest 5-minute mark."""
    m = t.minute
    if m % 5 == 0:
        return t
    rounded = m + (5 - m % 5)
    if rounded >= 60:
        if t.hour == 23:
            return time(23, 59)
        return t.replace(hour=t.hour + 1, minute=0, second=0, microsecond=0)
    return t.replace(minute=rounded, second=0, microsecond=0)


def build_response(days: list[datetime]) -> str:
    now = datetime.now(MOSCOW_TZ)
    blocks: list[str] = []

    for day in days:
        if day < now.date():
            continue

        slots = compute_free_slots(day)

        # For today — trim already-passed time
        if day == now.date():
            filtered = []
            cur = now.time()
            for s, e in slots:
                if e <= cur:
                    continue
                if s < cur:
                    s = _round_up_5(cur)
                if s < e:
                    filtered.append((s, e))
            slots = filtered

        blocks.append(format_day(day, slots))

    if not blocks:
        return "Нет рабочих дней в указанном периоде."
    return "Свободные слоты\n\n" + "\n\n".join(blocks)


# ── Date parsing ───────────────────────────────────────────────────────────────

_DATE_FMTS = ("%d.%m.%Y", "%d.%m", "%d/%m/%Y", "%d/%m", "%Y-%m-%d")


def parse_date(text: str) -> datetime | None:
    today = datetime.now(MOSCOW_TZ).date()
    text = text.strip()
    for fmt in _DATE_FMTS:
        try:
            parsed = datetime.strptime(text, fmt).date()
            if "%Y" not in fmt:
                parsed = parsed.replace(year=today.year)
                if parsed < today - timedelta(days=60):
                    parsed = parsed.replace(year=today.year + 1)
            return parsed
        except ValueError:
            continue
    return None


# ── Access control ─────────────────────────────────────────────────────────────


def private(func):
    """Only allow TELEGRAM_USER_ID; silently ignore everyone else."""

    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != TELEGRAM_USER_ID:
            log.warning("Ignored user %s (%s)", update.effective_user.id, update.effective_user.username)
            return
        return await func(update, context)

    return wrapper


# ── Handlers ───────────────────────────────────────────────────────────────────


@private
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Привет! Я показываю свободные слоты в календаре.\n\n"
        "Команды:\n"
        "/today — свободные слоты на сегодня\n"
        "/tomorrow — на завтра\n"
        "/week — текущая рабочая неделя\n"
        "/nextweek — следующая рабочая неделя\n"
        "/date ДД.ММ.ГГГГ — конкретная дата\n\n"
        "Или просто отправь дату или слово (сегодня, завтра)."
    )


@private
async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    today = datetime.now(MOSCOW_TZ).date()
    await update.message.reply_text(build_response([today]))


@private
async def cmd_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    day = datetime.now(MOSCOW_TZ).date() + timedelta(days=1)
    await update.message.reply_text(build_response([day]))


def _workweek(monday: datetime) -> list[datetime]:
    return [monday + timedelta(days=i) for i in range(5)]


@private
async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    today = datetime.now(MOSCOW_TZ).date()
    monday = today - timedelta(days=today.weekday())
    await update.message.reply_text(build_response(_workweek(monday)))


@private
async def cmd_nextweek(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    today = datetime.now(MOSCOW_TZ).date()
    monday = today + timedelta(days=(7 - today.weekday()))
    await update.message.reply_text(build_response(_workweek(monday)))


@private
async def cmd_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Укажите дату: /date 15.03.2026")
        return
    day = parse_date(context.args[0])
    if day is None:
        await update.message.reply_text("Не распознал дату. Форматы: ДД.ММ.ГГГГ, ДД.ММ, ГГГГ-ММ-ДД")
        return
    await update.message.reply_text(build_response([day]))


@private
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text.strip().lower()
    today = datetime.now(MOSCOW_TZ).date()

    if text in ("сегодня", "today"):
        await update.message.reply_text(build_response([today]))
    elif text in ("завтра", "tomorrow"):
        await update.message.reply_text(build_response([today + timedelta(days=1)]))
    elif text in ("неделя", "week"):
        monday = today - timedelta(days=today.weekday())
        await update.message.reply_text(build_response(_workweek(monday)))
    else:
        day = parse_date(text)
        if day:
            await update.message.reply_text(build_response([day]))
        else:
            await update.message.reply_text(
                "Не понял. Попробуй:\n/today  /tomorrow  /week  /nextweek\nили отправь дату (15.03)"
            )


# ── Main ───────────────────────────────────────────────────────────────────────


def main() -> None:
    log.info("Starting bot...")

    # Verify Google Calendar access at startup
    google_connect()
    log.info("Google Calendar: OK")

    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("tomorrow", cmd_tomorrow))
    app.add_handler(CommandHandler("week", cmd_week))
    app.add_handler(CommandHandler("nextweek", cmd_nextweek))
    app.add_handler(CommandHandler("date", cmd_date))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    log.info("Polling...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

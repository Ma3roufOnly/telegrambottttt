#!/usr/bin/env python3
"""
Telegram Scheduler Bot — Long polling (Render-ready) with safety prompts

Features:
- Understands: text "<message>" every <n> <seconds|minutes|hours>
- Safety prompt (Confirm/Cancel) before scheduling
- Schedules recurring sends via python-telegram-bot's JobQueue (no webhooks needed)
- Commands: /start, /help, /list, /cancel <id>
- Soft per-chat rate limit (≥1s between sends)

Notes:
- Persistence is in-memory. For 24/7 resilience across restarts, add a DB later.
- Tested against python-telegram-bot v21+ (async API).

Run locally:
1) pip install -r requirements.txt
2) export BOT_TOKEN=...  (or set via Render env var)
3) python bot.py

On Render: deploy as a Background Worker with Start Command `python bot.py`.
"""
from __future__ import annotations

import os
import re
import time
import uuid
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    Application, ApplicationBuilder, CallbackQueryHandler,
    CommandHandler, ContextTypes, MessageHandler, filters,
)

# ---- Configuration ----
MIN_INTERVAL_SECONDS = 1  # hard floor
DEFAULT_TZ = os.getenv("TZ", "Asia/Amman")

# ---- Data models ----
@dataclass
class ScheduleSpec:
    chat_id: int
    text: str
    interval_seconds: int
    created_by: int
    created_at: float

    def pretty(self) -> str:
        n = self.interval_seconds
        if n % 3600 == 0:
            return f"every {n//3600} hours"
        if n % 60 == 0:
            return f"every {n//60} minutes"
        return f"every {n} seconds"


# ---- In-memory stores ----
# Active schedules: schedule_id -> (spec, job)
SCHEDULES: Dict[str, Tuple[ScheduleSpec, object]] = {}
# Pending confirmations: temp_id -> spec
PENDING: Dict[str, ScheduleSpec] = {}
# Per-chat last sent timestamp for soft rate limiting
LAST_SENT_AT: Dict[int, float] = {}


# ---- DSL parsing ----
# Examples:
#   text "hello world" every 5 seconds
#   text "drink water" every 30 minutes
#   text "focus" every 1 hour
COMMAND_RE = re.compile(
    r"^\s*text\s+\"(?P<msg>(?:\\\"|[^\"])*)\"\s+every\s+(?P<num>\d+)\s*(?P<unit>second|seconds|minute|minutes|hour|hours)\s*$",
    re.IGNORECASE,
)


def parse_command(raw: str) -> Optional[Tuple[str, int]]:
    """Return (message, interval_seconds) or None."""
    m = COMMAND_RE.match(raw or "")
    if not m:
        return None
    msg = m.group("msg").replace('\\"', '"').strip()
    num = int(m.group("num"))
    unit = m.group("unit").lower()
    multiplier = {"second": 1, "seconds": 1, "minute": 60, "minutes": 60, "hour": 3600, "hours": 3600}[unit]
    interval_seconds = max(num * multiplier, MIN_INTERVAL_SECONDS)
    return msg, interval_seconds


# ---- Job callback ----
async def send_text_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    job = context.job
    spec: ScheduleSpec = job.data["spec"]  # type: ignore[index]

    now = time.time()
    last = LAST_SENT_AT.get(spec.chat_id, 0)
    if now - last < 1.0:
        return  # respect soft per-chat spacing

    try:
        await context.bot.send_message(chat_id=spec.chat_id, text=spec.text)
        LAST_SENT_AT[spec.chat_id] = now
    except Exception as e:
        # Avoid crashing the job on transient issues
        print(f"Send failed for chat {spec.chat_id}: {e}")


# ---- Handlers ----
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Hi! Send me commands like:\n\n"
        "text \"hi it's been a second\" every 5 seconds\n\n"
        "I'll show a confirmation before starting. Use /help for details."
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "**Command syntax**\n\n"
        "text \"<MESSAGE>\" every <NUMBER> <seconds|minutes|hours>\n\n"
        "**Examples**\n"
        "• text \"ping\" every 5 seconds\n"
        "• text \"drink water\" every 30 minutes\n\n"
        "**Managing schedules**\n"
        "• /list — show active schedules\n"
        "• /cancel <id> — stop a schedule\n",
        parse_mode=ParseMode.MARKDOWN,
    )


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not SCHEDULES:
        await update.message.reply_text("No active schedules.")
        return
    lines = ["Active schedules:"]
    for sid, (spec, _) in SCHEDULES.items():
        lines.append(f"#{sid} — {spec.pretty()} — \"{spec.text}\"")
    await update.message.reply_text("\n".join(lines))


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Usage: /cancel <id>")
        return
    sid = context.args[0]
    entry = SCHEDULES.get(sid)
    if not entry:
        await update.message.reply_text(f"No schedule with id {sid}.")
        return
    spec, job = entry
    try:
        job.schedule_removal()
        del SCHEDULES[sid]
        await update.message.reply_text(f"Cancelled #{sid}.")
    except Exception as e:
        await update.message.reply_text(f"Failed to cancel #{sid}: {e}")


async def inbound_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    parsed = parse_command(update.message.text or "")
    if not parsed:
        await update.message.reply_text(
            "I didn't understand that. Try: text \"hello\" every 5 seconds — or /help"
        )
        return

    msg, interval_seconds = parsed

    spec = ScheduleSpec(
        chat_id=update.effective_chat.id,
        text=msg,
        interval_seconds=interval_seconds,
        created_by=update.effective_user.id,
        created_at=time.time(),
    )

    temp_id = str(uuid.uuid4())[:8]
    PENDING[temp_id] = spec

    per_hour = int(3600 / max(spec.interval_seconds, 1))
    warn = "\n⚠️ This will send a lot of messages." if per_hour > 60 else ""

    preview = (
        f"You're asking me to send:\n\n"
        f"\"{spec.text}\"\n\n"
        f"Schedule: {spec.pretty()} (≈{per_hour}/hour){warn}\n\n"
        f"Proceed?"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Confirm", callback_data=f"confirm:{temp_id}"),
            InlineKeyboardButton("✖️ Cancel", callback_data=f"cancel:{temp_id}"),
        ]
    ])
    await update.message.reply_text(preview, reply_markup=kb)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = (query.data or "")
    if not (data.startswith("confirm:") or data.startswith("cancel:")):
        return

    action, temp_id = data.split(":", 1)
    spec = PENDING.get(temp_id)
    if not spec:
        await query.edit_message_text("That request expired. Please send it again.")
        return

    if action == "cancel":
        del PENDING[temp_id]
        await query.edit_message_text("Cancelled.")
        return

    # confirm → schedule via JobQueue
    schedule_id = str(uuid.uuid4())[:6]
    job = context.application.job_queue.run_repeating(
        send_text_job,
        interval=spec.interval_seconds,
        first=spec.interval_seconds,  # start after one interval
        data={"spec": spec, "schedule_id": schedule_id},
        name=schedule_id,
    )
    SCHEDULES[schedule_id] = (spec, job)
    del PENDING[temp_id]

    await query.edit_message_text(
        f"Scheduled #{schedule_id}: {spec.pretty()} — \"{spec.text}\"\n"
        f"Use /list or /cancel {schedule_id}"
    )


async def post_init(app: Application) -> None:
    # Nothing to preload; ensure JobQueue exists
    _ = app.job_queue


def main() -> None:
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise SystemExit("Please set BOT_TOKEN in your environment.")

    application = (
        ApplicationBuilder()
        .token(token)
        .post_init(post_init)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_cmd))
    application.add_handler(CommandHandler("list", list_cmd))
    application.add_handler(CommandHandler("cancel", cancel_cmd))

    application.add_handler(CallbackQueryHandler(on_button))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, inbound_text))

    print("Bot running (long polling). Press Ctrl+C to stop.")
    application.run_polling(close_loop=False)


if __name__ == "__main__":
    main()

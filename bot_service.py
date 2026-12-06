"""Telegram remote trigger (Phase 4). Run standalone or via runner.py.

Requires: TELEGRAM_BOT_TOKEN in env. Restrict with TG_ALLOWED_USERS=<id>,<id>.
"""

import asyncio
import json

from telegram import Update
from telegram.ext import (Application, CommandHandler, ContextTypes,
                          MessageHandler, filters)

import agent_brain
import config
import memory


async def cmd_start(update: Update, _: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"{config.ASSISTANT_NAME.capitalize()} online. Send me any command, e.g.:\n"
        "'unlock my phone and read my latest whatsapp'\n"
        "'remind me to drink water every hour'\n"
        "'what are my open tasks?'\n"
        "'run: take a phone screenshot every morning'")


def _authorized(update: Update) -> bool:
    if __import__("os").getenv("TG_ALLOW_ALL", "0") == "1":
        return True
    return bool(config.TG_ALLOWED_USERS) and update.effective_user.id in config.TG_ALLOWED_USERS


async def handle_command(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        await update.message.reply_text("Unauthorized user.")
        return
    text = update.message.text
    await update.message.reply_text(f"Working on it: {text}")
    result = await asyncio.to_thread(agent_brain.run_agent, text, "telegram")
    reply = result["summary"] or "(no summary)"
    for entry in result["log"]:
        reply += f"\n• {entry['tool']}: {json.dumps(entry['result'])[:120]}"
    if not result["log"]:
        reply += "\n(no tool calls needed)"
    await update.message.reply_text(reply[:4000])


def main():
    memory.log_activity("bot", "Telegram bot starting.")
    token = config.TELEGRAM_BOT_TOKEN or __import__("os").environ["TELEGRAM_BOT_TOKEN"]
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_command))
    app.run_polling()


if __name__ == "__main__":
    main()

"""Send a message, using Telegram HTML when it contains a table (see app/layout.py)."""

from __future__ import annotations

from typing import Any

from telegram import Bot, CallbackQuery, Message
from telegram.constants import ParseMode

from app.layout import has_block, to_html


async def reply(message: Message, text: str) -> None:
    if has_block(text):
        await message.reply_text(to_html(text), parse_mode=ParseMode.HTML)
    else:
        await message.reply_text(text)


async def send(bot: Bot, chat_id: int, text: str, **options: Any) -> Message:
    if has_block(text):
        return await bot.send_message(chat_id=chat_id, text=to_html(text), parse_mode=ParseMode.HTML, **options)
    return await bot.send_message(chat_id=chat_id, text=text, **options)


async def edit(query: CallbackQuery, text: str) -> None:
    if has_block(text):
        await query.edit_message_text(to_html(text), parse_mode=ParseMode.HTML)
    else:
        await query.edit_message_text(text)

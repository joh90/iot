"""Sending the rain card (Phase 11): the GIF with its caption, or the caption alone without radar.

Telegram turns a GIF into a silent MP4 and gives back a file_id; the same card (same frame, same
hour, same caption) is resent by file_id instead of uploading it again.
"""

from __future__ import annotations

import io
import logging
from typing import TYPE_CHECKING

from telegram import InputFile, Message
from telegram.constants import ChatAction
from telegram.error import TelegramError

if TYPE_CHECKING:
    from iotbot.outside.rain import Rain

logger = logging.getLogger(__name__)

KEEP_IDS = 8


async def send(message: Message, rain: Rain) -> None:
    try:
        await message.get_bot().send_chat_action(message.chat_id, ChatAction.UPLOAD_PHOTO)
    except TelegramError as e:
        logger.debug("No chat action: %s", e)
    card = await rain.card()
    if card.gif is None:
        await message.reply_text(card.caption)
        return
    cached = rain.file_ids.get(card.key)
    try:
        sent = await message.reply_animation(cached or InputFile(io.BytesIO(card.gif), filename="rain.gif"),
                                             caption=card.caption)
    except TelegramError as e:
        if cached is None:
            raise
        logger.info("Cached rain card failed (%s), uploading again", e)
        rain.file_ids.pop(card.key, None)
        sent = await message.reply_animation(InputFile(io.BytesIO(card.gif), filename="rain.gif"), caption=card.caption)
    anim = getattr(sent, "animation", None) or getattr(sent, "document", None)
    if anim is not None and cached is None:
        rain.file_ids[card.key] = anim.file_id
        while len(rain.file_ids) > KEEP_IDS:
            rain.file_ids.pop(next(iter(rain.file_ids)))

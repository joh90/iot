"""Sending the rain card (Phase 11): the GIF with its caption, or the caption alone without radar.

The animation is an MP4 the bot encodes (Telegram shrinks uploaded GIFs to ~320 px); Telegram gives
back a file_id, and the same card (same frame, same hour, same caption) is resent by file_id.
"""

from __future__ import annotations

import io
import logging
from typing import TYPE_CHECKING

from telegram import InputFile, Message
from telegram.constants import ChatAction
from telegram.error import TelegramError, TimedOut

if TYPE_CHECKING:
    from iotbot.outside.rain import Rain

logger = logging.getLogger(__name__)

KEEP_IDS = 8


async def send(message: Message, rain: Rain) -> bool:
    """True once the card (or at least its caption) went out."""
    try:
        await message.get_bot().send_chat_action(message.chat_id, ChatAction.UPLOAD_PHOTO)
    except TelegramError as e:
        logger.debug("No chat action: %s", e)
    card = await rain.card()
    if card.gif is None:
        await message.reply_text(card.caption)
        return True
    cached = rain.file_ids.get(card.key)
    try:
        try:
            sent = await message.reply_animation(cached or InputFile(io.BytesIO(card.gif), filename=card.filename),
                                                 caption=card.caption)
        except TimedOut:
            raise                                  # it may have arrived anyway: never send it twice
        except TelegramError as e:
            if cached is None:
                raise
            logger.info("Cached rain card failed (%s), uploading again", e)
            rain.file_ids.pop(card.key, None)
            cached = None
            sent = await message.reply_animation(InputFile(io.BytesIO(card.gif), filename=card.filename),
                                                 caption=card.caption)
    except TimedOut as e:
        logger.warning("Rain card upload timed out: %s", e)
        return True
    except TelegramError as e:
        logger.warning("Rain card upload failed (%s), sending the caption alone", e)
        await message.reply_text(card.caption)
        return True
    anim = getattr(sent, "animation", None) or getattr(sent, "document", None)
    if anim is not None and cached is None:
        # What Telegram made of it (it turns a GIF into an MP4): size and format, for tuning the render
        logger.info("Rain card stored by Telegram: %sx%s %s %s bytes (sent %s bytes)", getattr(anim, "width", "?"),
                    getattr(anim, "height", "?"), getattr(anim, "mime_type", "?"), getattr(anim, "file_size", "?"),
                    len(card.gif))
        rain.file_ids[card.key] = anim.file_id
        while len(rain.file_ids) > KEEP_IDS:
            rain.file_ids.pop(next(iter(rain.file_ids)))
    return True

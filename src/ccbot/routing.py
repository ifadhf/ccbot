"""Separate Telegram sender authorization from topic/session routing.

When CCBOT_CHAT_SCOPED_TOPICS is enabled, a chat and topic identify one shared
session. Picker state is also scoped to that chat and topic, so one person's
private-group picker cannot affect the shared group's picker.

Updates of different topics are handled at the same time, but updates of one
topic never are (TopicUpdateProcessor). Picker state is therefore kept per
topic in both routing modes.
"""

import asyncio
from collections.abc import Awaitable
from typing import Any

from telegram import Update
from telegram.ext import BaseUpdateProcessor, ContextTypes

from .config import config


def conversation_id(user_id: int, chat_id: int | None) -> int:
    """Return the routing key; never use this key for user authorization."""
    if config.chat_scoped_topics:
        if chat_id is None:
            raise ValueError("Chat context is required for shared topic routing")
        return chat_id
    return user_id


def get_topic_data(
    context: ContextTypes.DEFAULT_TYPE, thread_id: int | None
) -> dict[str, Any] | None:
    """Return this topic's picker state, shared by the chat or per user."""
    data = context.chat_data if config.chat_scoped_topics else context.user_data
    if data is None:
        return None
    topics = data.setdefault("ccbot_topics", {})
    return topics.setdefault(thread_id or 0, {})


def get_thread_id(update: Update) -> int | None:
    """Extract thread_id from an update, returning None if not in a named topic."""
    msg = update.message or (
        update.callback_query.message if update.callback_query else None
    )
    if msg is None:
        return None
    tid = getattr(msg, "message_thread_id", None)
    if tid is None and getattr(msg, "forum_topic_created", None):
        tid = msg.message_id
    if tid is None or tid == 1:
        return None
    return tid


class TopicUpdateProcessor(BaseUpdateProcessor):
    """Handles updates of one topic in order and different topics in parallel.

    A handler that waits for a slow Telegram reply then holds back only the
    topic it belongs to.
    """

    def __init__(self, max_concurrent_updates: int = 256) -> None:
        super().__init__(max_concurrent_updates)
        # (chat_id, thread_id) -> lock. asyncio.Lock wakes waiters in order.
        self._lanes: dict[tuple[int | None, int | None], asyncio.Lock] = {}

    async def do_process_update(self, update: object, coroutine: Awaitable) -> None:
        lane: tuple[int | None, int | None] = (None, None)
        if isinstance(update, Update):
            chat = update.effective_chat
            lane = (chat.id if chat else None, get_thread_id(update))
        async with self._lanes.setdefault(lane, asyncio.Lock()):
            await coroutine

    async def initialize(self) -> None:
        """Nothing to prepare."""

    async def shutdown(self) -> None:
        """Nothing to release."""

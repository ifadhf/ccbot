"""Safe message sending helpers with MarkdownV2 fallback.

Provides utility functions for sending and editing Telegram messages with
automatic format conversion. Plain text is used only when the formatted
message is rejected, never because of a network error.

Uses telegramify-markdown for MarkdownV2 formatting.

Functions:
  - send_with_fallback: Send with formatting → plain text fallback
  - edit_with_fallback: Edit with formatting → plain text fallback, raises on failure
  - send_photo: Photo sending (single or media group)
  - safe_reply: Reply with formatting, fallback to plain text, raises on failure
  - safe_edit: Edit message with formatting, fallback to plain text, logs failures
  - safe_send: Send message with formatting, fallback to plain text
  - retry_transient: Repeat any call that failed on the network
  - run_in_background: Run a call the caller must not wait for
  - delete_in_background: Delete a message without waiting for Telegram

Rate limiting is handled globally by AIORateLimiter on the Application.
RetryAfter exceptions are re-raised so callers (queue worker) can handle them.
Transient network errors (timeouts, connection resets, DNS failures) are
retried before a send or edit gives up: briefly by default, longer when the
caller passes its own retry_delays (the queue worker does this for Claude
output). A send that Telegram may already have accepted is repeated only a few
times (max_unconfirmed), because each repeat can show up as a duplicate.
"""

import asyncio
import io
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypeVar

from telegram import Bot, InputMediaPhoto, LinkPreviewOptions, Message
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError

from ..markdown_v2 import convert_markdown
from ..telegram_request import failure_kind
from ..transcript_parser import TranscriptParser

logger = logging.getLogger(__name__)


def strip_sentinels(text: str) -> str:
    """Strip expandable quote sentinel markers for plain text fallback."""
    for s in (
        TranscriptParser.EXPANDABLE_QUOTE_START,
        TranscriptParser.EXPANDABLE_QUOTE_END,
    ):
        text = text.replace(s, "")
    return text


def _ensure_formatted(text: str) -> str:
    """Convert markdown to MarkdownV2."""
    return convert_markdown(text)


PARSE_MODE = "MarkdownV2"


# Disable link previews in all messages to reduce visual noise
NO_LINK_PREVIEW = LinkPreviewOptions(is_disabled=True)

# Default seconds to wait before each retry of a call that hit a transient
# network error, so a call makes len(NETWORK_RETRY_DELAYS) + 1 attempts in
# total. Kept short because a handler that replies holds back later messages
# in the same topic while it waits.
NETWORK_RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0)

# How often a new message is sent again when Telegram may already have it
MAX_RESENDS = 1

_T = TypeVar("_T")


def is_transient_network_error(exc: BaseException) -> bool:
    """Return True for transport failures that are worth retrying.

    PTB derives BadRequest from NetworkError, but Telegram rejects the same
    request the same way every time, so BadRequest is not transient.
    """
    return isinstance(exc, NetworkError) and not isinstance(exc, BadRequest)


async def retry_transient(
    call: Callable[[], Awaitable[_T]],
    what: str,
    delays: Sequence[float] | None = None,
    *,
    max_unconfirmed: int | None = None,
    keep_trying: bool = False,
) -> _T:
    """Await call(), retrying transient network errors after each delay.

    delays defaults to NETWORK_RETRY_DELAYS.

    max_unconfirmed limits the retries after a failure where Telegram may
    already have applied the request. Set it for new messages, where a retry
    can create a duplicate; leave it out for calls that are safe to repeat,
    such as edits, deletes and downloads.

    keep_trying goes on with the last delay when the delays are used up, for
    as long as the request never left this machine.
    """
    if delays is None:
        delays = NETWORK_RETRY_DELAYS
    failures = unconfirmed = 0
    while True:
        try:
            return await call()
        except Exception as e:
            if not is_transient_network_error(e):
                raise
            kind = failure_kind(e)
            failures += 1
            unconfirmed += kind == "unconfirmed"
            if (
                kind == "unconfirmed"
                and max_unconfirmed is not None
                and unconfirmed > max_unconfirmed
            ):
                raise
            if failures <= len(delays):
                delay = delays[failures - 1]
            elif keep_trying and delays and kind != "server_error":
                delay = delays[-1]
            else:
                raise
            if failures <= 3 or failures % 10 == 0:
                logger.warning(
                    "%s failed (%s, %s), retrying in %.0fs (attempt %d)",
                    what,
                    e,
                    kind.replace("_", " "),
                    delay,
                    failures,
                )
            await asyncio.sleep(delay)


# Running background calls. asyncio itself keeps only weak references.
_background: set[asyncio.Task[None]] = set()


def run_in_background(awaitable: Awaitable[Any], what: str) -> asyncio.Task[None]:
    """Run a Telegram call the caller must not wait for.

    A failure is logged and never raised.
    """

    async def run() -> None:
        try:
            await awaitable
        except Exception as e:
            logger.warning("%s failed: %s", what, e)

    task = asyncio.create_task(run())
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def wait_background(timeout: float) -> None:
    """Wait for all background calls, then cancel those still running."""
    deadline = time.monotonic() + timeout
    while _background and (remaining := deadline - time.monotonic()) > 0:
        await asyncio.wait(set(_background), timeout=remaining)
    leftover = set(_background)
    for task in leftover:
        task.cancel()
    await asyncio.gather(*leftover, return_exceptions=True)


def delete_in_background(bot: Bot, chat_id: int, message_id: int) -> None:
    """Delete a message without waiting. A message already gone is fine."""

    async def delete() -> None:
        try:
            await retry_transient(
                lambda: bot.delete_message(chat_id=chat_id, message_id=message_id),
                f"Delete message {message_id}",
            )
        except BadRequest as e:
            logger.debug("Could not delete message %d: %s", message_id, e)

    run_in_background(delete(), f"Delete message {message_id}")


def _is_not_modified(exc: BaseException) -> bool:
    """Return True when an edit was refused because the message already matches.

    This happens when an edit timed out after Telegram had applied it and the
    retry then asks for the same content.
    """
    return isinstance(exc, BadRequest) and "not modified" in str(exc).lower()


def _is_uneditable(exc: BaseException) -> bool:
    """Return True when the message to edit is gone or can no longer be edited."""
    text = str(exc).lower()
    return isinstance(exc, BadRequest) and (
        "message to edit not found" in text
        or "message can't be edited" in text
        or "message_id_invalid" in text
    )


async def _call_with_fallback(
    call: Callable[..., Awaitable[_T]],
    text: str,
    what: str,
    retry_delays: Sequence[float] | None = None,
    max_unconfirmed: int | None = None,
    keep_trying: bool = False,
    **kwargs: Any,
) -> _T:
    """Await call(text=..., **kwargs) as MarkdownV2, or as plain text if rejected.

    Plain text is tried only when conversion fails or Telegram rejects the
    formatted message. A network error is retried with the same formatted
    text and then raised, because plain text cannot fix the connection. Edit
    errors that do not depend on the formatting are raised as well.

    See retry_transient for max_unconfirmed and keep_trying.
    """
    kwargs.setdefault("link_preview_options", NO_LINK_PREVIEW)

    async def attempt(what: str, **message: Any) -> _T:
        return await retry_transient(
            lambda: call(**message, **kwargs),
            what,
            retry_delays,
            max_unconfirmed=max_unconfirmed,
            keep_trying=keep_trying,
        )

    try:
        return await attempt(what, text=_ensure_formatted(text), parse_mode=PARSE_MODE)
    except RetryAfter:
        raise
    except Exception as e:
        if is_transient_network_error(e) or _is_not_modified(e) or _is_uneditable(e):
            raise
        logger.warning(
            "%s: formatted message rejected (%s), using plain text (%d chars)",
            what,
            # Other exceptions come from the conversion and may quote the text
            e if isinstance(e, TelegramError) else type(e).__name__,
            len(text),
        )
    return await attempt(f"{what} (plain text)", text=strip_sentinels(text))


async def send_or_raise(
    bot: Bot,
    chat_id: int,
    text: str,
    *,
    retry_delays: Sequence[float] | None = None,
    max_unconfirmed: int | None = None,
    keep_trying: bool = False,
    **kwargs: Any,
) -> Message:
    """Send message with MarkdownV2, falling back to plain text if rejected.

    Transient network errors are retried first, waiting retry_delays
    (default NETWORK_RETRY_DELAYS) between attempts. After a failure where
    Telegram may already have the message it is sent again at most
    max_unconfirmed times (default MAX_RESENDS). The last failure is raised.
    """
    return await _call_with_fallback(
        bot.send_message,
        text,
        f"Send to {chat_id}",
        retry_delays,
        MAX_RESENDS if max_unconfirmed is None else max_unconfirmed,
        keep_trying,
        chat_id=chat_id,
        **kwargs,
    )


async def send_with_fallback(
    bot: Bot, chat_id: int, text: str, **kwargs: Any
) -> Message | None:
    """Like send_or_raise, but log a failure and return None.

    RetryAfter is re-raised for caller handling.
    """
    try:
        return await send_or_raise(bot, chat_id, text, **kwargs)
    except RetryAfter:
        raise
    except Exception as e:
        logger.error(f"Failed to send message to {chat_id}: {e}")
        return None


async def edit_with_fallback(
    edit: Callable[..., Awaitable[Any]],
    text: str,
    *,
    retry_delays: Sequence[float] | None = None,
    **kwargs: Any,
) -> None:
    """Edit a message with MarkdownV2, falling back to plain text if rejected.

    edit is the edit_message_text method of a Bot or CallbackQuery; kwargs are
    passed to it. "Message is not modified" counts as success. Any other
    failure is raised: use is_transient_network_error() to tell a connection
    problem, after which the edit may still have been applied, from a refusal.
    """
    message_id = kwargs.get("message_id")
    what = "Edit message" if message_id is None else f"Edit message {message_id}"
    try:
        await _call_with_fallback(edit, text, what, retry_delays, **kwargs)
    except BadRequest as e:
        if not _is_not_modified(e):
            raise


async def send_photo(
    bot: Bot,
    chat_id: int,
    image_data: list[tuple[str, bytes]],
    *,
    retry_delays: Sequence[float] | None = None,
    max_unconfirmed: int | None = None,
    keep_trying: bool = False,
    **kwargs: Any,
) -> bool:
    """Send photo(s) to chat, as a media group if there are several.

    Retries like send_or_raise. Returns False when the photos could not be
    delivered; RetryAfter is re-raised for caller handling.

    Args:
        bot: Telegram Bot instance
        chat_id: Target chat ID
        image_data: List of (media_type, raw_bytes) tuples
        **kwargs: Extra kwargs passed to send_photo/send_media_group
    """
    if not image_data:
        return True

    async def send() -> None:
        # New streams for every attempt: a failed one may have read them
        if len(image_data) == 1:
            await bot.send_photo(
                chat_id=chat_id, photo=io.BytesIO(image_data[0][1]), **kwargs
            )
        else:
            await bot.send_media_group(
                chat_id=chat_id,
                media=[
                    InputMediaPhoto(media=io.BytesIO(raw_bytes))
                    for _media_type, raw_bytes in image_data
                ],
                **kwargs,
            )

    try:
        await retry_transient(
            send,
            f"Send photo to {chat_id}",
            retry_delays,
            max_unconfirmed=MAX_RESENDS if max_unconfirmed is None else max_unconfirmed,
            keep_trying=keep_trying,
        )
    except RetryAfter:
        raise
    except Exception as e:
        logger.error("Failed to send photo to %d: %s", chat_id, e)
        return False
    return True


async def safe_reply(message: Message, text: str, **kwargs: Any) -> Message:
    """Reply with formatting, falling back to plain text if rejected.

    Raises when the reply could not be delivered.
    """
    try:
        return await _call_with_fallback(
            message.reply_text, text, "Reply", max_unconfirmed=MAX_RESENDS, **kwargs
        )
    except RetryAfter:
        raise
    except Exception as e:
        logger.error(f"Failed to reply: {e}")
        raise


async def safe_edit(target: Any, text: str, **kwargs: Any) -> None:
    """Edit message with formatting, falling back to plain text if rejected.

    Failures other than RetryAfter are logged, not raised.
    """
    try:
        await edit_with_fallback(target.edit_message_text, text, **kwargs)
    except RetryAfter:
        raise
    except Exception as e:
        logger.error("Failed to edit message: %s", e)


async def safe_send(
    bot: Bot,
    chat_id: int,
    text: str,
    message_thread_id: int | None = None,
    **kwargs: Any,
) -> Message | None:
    """Send message with formatting, falling back to plain text if rejected.

    Returns the sent Message, or None when every attempt failed.
    """
    if message_thread_id is not None:
        kwargs.setdefault("message_thread_id", message_thread_id)
    return await send_with_fallback(bot, chat_id, text, **kwargs)

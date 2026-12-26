"""A Bot API server on localhost whose connection quality tests can choose.

Runs a real HTTP server, so the tests exercise python-telegram-bot, httpx and
their timeouts for real. It never contacts Telegram.

Key class: FakeBotApi. Behaviours for a call (see FakeBotApi.on):
  - Reply(delay): answer after a delay, or never with delay=None
  - applied=False: the request has no effect, e.g. it got lost on the way
  - reset=True: close the connection instead of answering
  - status/description: answer with an error
"""

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl

CHAT_ID = -100
BOT = {"id": 1, "is_bot": True, "first_name": "b", "username": "b"}


@dataclass
class Reply:
    """How the server treats a call."""

    delay: float | None = 0.0  # Seconds before the answer; None: never answer
    applied: bool = True
    reset: bool = False
    status: int = 200
    description: str = ""


@dataclass
class Call:
    """One request the server received."""

    method: str
    params: dict[str, str]
    at: float = field(default_factory=time.monotonic)

    @property
    def thread_id(self) -> int | None:
        thread_id = self.params.get("message_thread_id")
        return int(thread_id) if thread_id else None

    @property
    def text(self) -> str:
        return self.params.get("text", "").strip()


class FakeBotApi:
    """Records calls and what they changed in the chat."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        # Messages in the chat, in order: message_id -> (thread_id, text)
        self.messages: dict[int, tuple[int | None, str]] = {}
        self.port = 0
        self._rules: list[tuple[Callable[[Call], bool], list[Reply]]] = []
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task[Any]] = set()
        self._next_id = 1000
        self._updates: list[dict[str, Any]] = []

    # --- What tests control ---

    def on(
        self,
        *replies: Reply,
        method: str | None = None,
        thread_id: int | None = None,
        text: str | None = None,
    ) -> None:
        """Use the replies in turn for matching calls; the last one stays.

        Without a filter this matches every call. Later rules win.
        """

        def matches(call: Call) -> bool:
            return (method is None or call.method == method) and (
                (thread_id is None or call.thread_id == thread_id)
                and (text is None or text in call.text)
            )

        self._rules.insert(0, (matches, list(replies)))

    def push_update(self, update: dict[str, Any]) -> None:
        """Hand an update to the next getUpdates call."""
        self._updates.append(update)

    def texts(self, thread_id: int) -> list[str]:
        """Texts now visible in a topic, oldest first."""
        return [text for thread, text in self.messages.values() if thread == thread_id]

    def sent(self, method: str, thread_id: int | None = None) -> list[Call]:
        return [
            c
            for c in self.calls
            if c.method == method and thread_id in (None, c.thread_id)
        ]

    async def start(self) -> None:
        """Listen; a second start uses the same port again."""
        self._server = await asyncio.start_server(
            self._serve, "127.0.0.1", self.port, reuse_address=True
        )
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Refuse new connections and drop the open ones."""
        if self._server is None:
            return
        self._server.close()
        for task in list(self._connections):
            task.cancel()
        await asyncio.gather(*self._connections, return_exceptions=True)
        self._server = None

    # --- HTTP ---

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        try:
            while await self._serve_call(reader, writer):
                pass
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self._connections.discard(task)
            writer.close()

    async def _serve_call(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> bool:
        """Handle one request; return False to close the connection."""
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        request_line, *lines = head.split("\r\n")
        headers = {
            name.lower(): value.strip()
            for name, _, value in (line.partition(":") for line in lines if line)
        }
        body = await reader.readexactly(int(headers.get("content-length", 0)))
        is_form = "urlencoded" in headers.get("content-type", "")
        call = Call(
            request_line.split(" ")[1].rsplit("/", 1)[-1],
            dict(parse_qsl(body.decode())) if is_form else {},
        )
        self.calls.append(call)
        reply = self._reply_for(call)
        result = await self._apply(call) if reply.applied else True
        if reply.reset:
            return False
        if reply.delay is None:
            await asyncio.Event().wait()
        await asyncio.sleep(reply.delay or 0)
        payload = json.dumps(
            {"ok": True, "result": result}
            if reply.status == 200
            else {
                "ok": False,
                "error_code": reply.status,
                "description": reply.description,
            }
        ).encode()
        writer.write(
            f"HTTP/1.1 {reply.status} X\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n\r\n".encode()
            + payload
        )
        await writer.drain()
        return True

    def _reply_for(self, call: Call) -> Reply:
        if call.method == "getMe":
            return Reply()
        for matches, replies in self._rules:
            if matches(call):
                return replies.pop(0) if len(replies) > 1 else replies[0]
        return Reply()

    async def _apply(self, call: Call) -> Any:
        """Do what the method does and return its result."""
        if call.method == "getMe":
            return BOT
        if call.method == "getUpdates":
            if not self._updates:
                await asyncio.sleep(0.05)
            offset = int(call.params.get("offset", 0))
            return [u for u in self._updates if u["update_id"] >= offset]
        if call.method == "sendMessage":
            self._next_id += 1
            self.messages[self._next_id] = (call.thread_id, call.text)
            return self._message(self._next_id)
        if call.method in ("editMessageText", "deleteMessage"):
            message_id = int(call.params["message_id"])
            old = self.messages.pop(message_id, None)
            if call.method == "deleteMessage":
                return True
            if old:
                self.messages[message_id] = (old[0], call.text)
            return self._message(message_id)
        return True

    @staticmethod
    def _message(message_id: int) -> dict[str, Any]:
        chat = {"id": CHAT_ID, "type": "supergroup"}
        return {"message_id": message_id, "date": 1, "chat": chat}

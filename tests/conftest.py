"""Keep test loops ticking if the sandbox denies asyncio's self-wakeup write."""

import asyncio
import socket


class _TimerWakeupPolicy(asyncio.DefaultEventLoopPolicy):
    def new_event_loop(self):
        loop = super().new_event_loop()

        def tick():
            loop.call_later(0.01, tick)

        loop.call_soon(tick)
        return loop


def enable_sandbox_asyncio() -> None:
    pair = socket.socketpair()
    with pair[0] as sender, pair[1]:
        try:
            sender.send(b"\0")
        except PermissionError:
            # The timer lets normal callbacks run without opening any connection
            # or changing the stdio, PostgreSQL or Milvus transport.
            asyncio.set_event_loop_policy(_TimerWakeupPolicy())


def pytest_configure() -> None:
    enable_sandbox_asyncio()

"""Minecraft API 回调存储。"""

import asyncio
import sys
from typing import Any


class ResultStore:
    def __init__(self) -> None:
        self._seq: int = 1
        self._futures: dict[tuple[str, int], asyncio.Future] = {}

    @property
    def current_seq(self) -> int:
        return self._seq

    def get_seq(self) -> int:
        s = self._seq
        self._seq = (self._seq + 1) % sys.maxsize
        return s

    def register(self, bot_id: str, seq: int) -> None:
        self._futures[(bot_id, seq)] = asyncio.get_event_loop().create_future()

    def discard(self, bot_id: str, seq: int) -> None:
        self._futures.pop((bot_id, seq), None)

    def add_result(self, result: dict[str, Any], bot_id: str):
        echo = result.get("echo")
        if isinstance(echo, str) and echo.isdecimal():
            if future := self._futures.get((bot_id, int(echo))):
                if not future.done():
                    future.set_result(result)

    async def fetch(self, bot_id: str, seq: int, timeout: float | None) -> dict[str, Any]:
        future = self._futures[(bot_id, seq)]
        try:
            return await asyncio.wait_for(future, timeout)
        finally:
            self.discard(bot_id, seq)

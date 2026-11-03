"""极简发布订阅总线，用于把每轮更新推送给 WebSocket 客户端。"""
import asyncio
from typing import Dict, List


class Broadcaster:
    def __init__(self) -> None:
        self._queues: List[asyncio.Queue] = []

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._queues.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self._queues:
            self._queues.remove(q)

    async def publish(self, payload: Dict) -> None:
        for q in list(self._queues):
            try:
                await q.put(payload)
            except Exception:
                self._queues.remove(q)


bus = Broadcaster()

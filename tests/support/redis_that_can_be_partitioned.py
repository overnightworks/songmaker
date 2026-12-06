"""A Redis client whose calls hang while its network is partitioned, and run on once it heals.

The client is the injected port, so no production symbol is replaced; a hung call never reaches
the server, as a call behind a cut network does not.
"""

import asyncio

from redis.asyncio import Redis


class RedisThatCanBePartitioned(Redis):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._connected = asyncio.Event()
        self._connected.set()

    def partition(self) -> None:
        self._connected.clear()

    def heal(self) -> None:
        self._connected.set()

    async def execute_command(self, *args, **options):
        await self._connected.wait()
        return await super().execute_command(*args, **options)

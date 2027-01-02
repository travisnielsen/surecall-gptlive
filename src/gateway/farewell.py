"""Recognise a goodbye the voice agent has already said, so it is not repeated."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Literal

logger = logging.getLogger(__name__)

Speaker = Literal["caller", "assistant"]
# Returns whether the assistant already said goodbye in these (speaker, text) turns.
FarewellJudge = Callable[[tuple[tuple[str, str], ...]], Awaitable[bool]]

# Speech older than this belongs to an earlier part of the call.
_WINDOW_SECONDS = 15.0
# The transcript has settled after this long without a new fragment.
_SETTLED_SECONDS = 1.0
_SETTLE_LIMIT_SECONDS = 3.0


class FarewellEvidence:
    """Recent transcript of one call; generated text does not prove the caller heard it."""

    def __init__(self, judge: FarewellJudge | None = None) -> None:
        self._judge = judge
        self._fragments: deque[tuple[float, Speaker, str]] = deque(maxlen=256)

    def heard(self, speaker: Speaker, delta: object) -> None:
        if isinstance(delta, str) and delta:
            self._fragments.append((time.monotonic(), speaker, delta))

    def _turns(self) -> tuple[tuple[Speaker, str], ...]:
        oldest = time.monotonic() - _WINDOW_SECONDS
        turns: list[tuple[Speaker, str]] = []
        for heard_at, speaker, text in self._fragments:
            if heard_at < oldest:
                continue
            if turns and turns[-1][0] == speaker:
                turns[-1] = (speaker, turns[-1][1] + text)
            else:
                turns.append((speaker, text))
        return tuple(turns)

    async def take(self) -> bool:
        """Whether the assistant has just said goodbye; each goodbye is only reported once."""
        give_up = time.monotonic() + _SETTLE_LIMIT_SECONDS
        while (
            self._fragments
            and time.monotonic() < min(give_up, self._fragments[-1][0] + _SETTLED_SECONDS)
        ):
            await asyncio.sleep(0.1)
        turns = self._turns()
        said = (
            self._judge is not None
            and any(who == "assistant" for who, _ in turns)
            and await self._judge(turns)
        )
        logger.debug("Farewell check: already_said=%s", said)
        if said:
            self._fragments.clear()
        return said

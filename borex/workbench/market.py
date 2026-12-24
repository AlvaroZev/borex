"""Causal market-data view: strategies see only completed bars through the current index."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator, Sequence, overload

from borex.models.candle import Candle


@dataclass(frozen=True)
class CausalBarView:
    """Read-only window of candles ``[0 .. index]`` inclusive.

    Future bars after ``index`` are inaccessible. The underlying series must not
    be mutated by strategy code; this view never exposes them.
    """

    _bars: tuple[Candle, ...]
    index: int
    symbol: str
    timeframe: str = "1h"

    def __post_init__(self) -> None:
        if self.index < 0 or self.index >= len(self._bars):
            raise IndexError(f"causal index {self.index} out of range for {len(self._bars)} bars")

    @classmethod
    def from_series(
        cls,
        series: Sequence[Candle],
        index: int,
        *,
        symbol: str,
        timeframe: str = "1h",
    ) -> "CausalBarView":
        # Materialize only the causal prefix so accidental future indexing fails.
        prefix = tuple(series[i] for i in range(index + 1))
        return cls(_bars=prefix, index=index, symbol=symbol, timeframe=timeframe)

    @property
    def current(self) -> Candle:
        return self._bars[self.index]

    @property
    def history(self) -> Sequence[Candle]:
        return self._bars

    def __len__(self) -> int:
        return len(self._bars)

    @overload
    def __getitem__(self, key: int) -> Candle: ...

    @overload
    def __getitem__(self, key: slice) -> Sequence[Candle]: ...

    def __getitem__(self, key):
        return self._bars[key]

    def __iter__(self) -> Iterator[Candle]:
        return iter(self._bars)

    @property
    def timestamp(self):
        return self.current.timestamp

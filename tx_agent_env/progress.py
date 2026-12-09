from __future__ import annotations

import sys
import time
from typing import Iterable, Iterator, Optional, TypeVar

T = TypeVar("T")

try:
    from tqdm import tqdm as _tqdm  # type: ignore
except ImportError:
    _tqdm = None


class ProgressBar:
    """
    Lightweight progress bar wrapper.
    Uses `tqdm` when available (e.g. on GPU server), and falls back cleanly
    to a single-line stderr progress indicator in minimal Python environments.
    """

    def __init__(
        self,
        total: Optional[int] = None,
        desc: str = "",
        disable: bool = False,
        unit: str = "it",
    ):
        self.total = total
        self.desc = desc
        self.disable = disable
        self.unit = unit
        self.count = 0
        self.postfix = ""
        self._start_time = time.time()
        self._last_render = 0.0
        self._tqdm_bar = (
            _tqdm(total=total, desc=desc, unit=unit, dynamic_ncols=True, disable=disable)
            if _tqdm is not None
            else None
        )

    def update(self, n: int = 1) -> None:
        if self.disable:
            return
        self.count += n
        if self._tqdm_bar is not None:
            self._tqdm_bar.update(n)
            return
        now = time.time()
        if now - self._last_render >= 0.1 or (self.total is not None and self.count >= self.total):
            self._render_fallback()
            self._last_render = now

    def set_postfix(self, **kwargs: object) -> None:
        if self.disable:
            return
        if self._tqdm_bar is not None:
            self._tqdm_bar.set_postfix(**kwargs)
            return
        self.postfix = ", ".join(f"{k}={v}" for k, v in kwargs.items())

    def _render_fallback(self) -> None:
        elapsed = max(1e-6, time.time() - self._start_time)
        rate = self.count / elapsed
        if self.total and self.total > 0:
            pct = min(100.0, 100.0 * self.count / self.total)
            bar_len = 20
            filled = int(bar_len * self.count / self.total)
            bar = "#" * filled + "-" * (bar_len - filled)
            msg = f"\r{self.desc}: [{bar}] {self.count}/{self.total} ({pct:5.1f}%, {rate:.1f} {self.unit}/s, {elapsed:.1f}s)"
        else:
            msg = f"\r{self.desc}: {self.count} {self.unit} ({rate:.1f} {self.unit}/s, {elapsed:.1f}s)"
        if self.postfix:
            msg += f" | {self.postfix}"
        sys.stderr.write(msg)
        sys.stderr.flush()

    def close(self) -> None:
        if self.disable:
            return
        if self._tqdm_bar is not None:
            self._tqdm_bar.close()
        else:
            self._render_fallback()
            sys.stderr.write("\n")
            sys.stderr.flush()

    def __enter__(self) -> "ProgressBar":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def track_progress(
    iterable: Iterable[T],
    total: Optional[int] = None,
    desc: str = "",
    disable: bool = False,
    unit: str = "it",
) -> Iterator[T]:
    if total is None and hasattr(iterable, "__len__"):
        total = len(iterable)  # type: ignore[arg-type]
    with ProgressBar(total=total, desc=desc, disable=disable, unit=unit) as bar:
        for item in iterable:
            yield item
            bar.update(1)

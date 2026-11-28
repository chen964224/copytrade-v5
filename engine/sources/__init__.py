"""Signal sources.  A source yields raw dicts; the engine validates them."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Iterator, Protocol


class Source(Protocol):
    def stream(self) -> Iterator[dict]: ...


class JsonlSource:
    """Replay (and optionally follow) a JSONL file of signals.

    Useful for tests, backtests, and as a template for a Discord/Telegram
    adapter: parse your upstream message into the same dict shape and yield it.
    """

    def __init__(self, path: str | Path, follow: bool = False, poll_s: float = 1.0):
        self.path = Path(path)
        self.follow = follow
        self.poll_s = poll_s

    def stream(self) -> Iterator[dict]:
        if not self.path.exists() and not self.follow:
            return
        offset = 0
        while True:
            if self.path.exists():
                with self.path.open(encoding="utf-8") as fh:
                    fh.seek(offset)
                    for line in fh:
                        line = line.strip()
                        if line:
                            yield json.loads(line)
                    offset = fh.tell()
            if not self.follow:
                return
            time.sleep(self.poll_s)

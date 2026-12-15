"""64-bit Snowflake distributed ID generator for globally unique order IDs."""

import threading
import time

CUSTOM_EPOCH_MS = 1735689600000  # 2025-01-01T00:00:00Z


class SnowflakeGenerator:
    """Thread-safe 64-bit Snowflake ID generator (datacenter_id=2 by default for shop-hub)."""

    def __init__(self, datacenter_id: int = 2, worker_id: int = 1) -> None:
        if not (0 <= datacenter_id <= 31):
            raise ValueError("datacenter_id must be in [0, 31]")
        if not (0 <= worker_id <= 31):
            raise ValueError("worker_id must be in [0, 31]")
        self._datacenter_id = datacenter_id
        self._worker_id = worker_id
        self._sequence = 0
        self._last_ts = -1
        self._lock = threading.Lock()

    def next_id(self) -> int:
        """Generate the next monotonically increasing positive 64-bit integer ID."""
        with self._lock:
            ts = self._current_ms()
            if ts < self._last_ts:
                raise RuntimeError(f"Clock moved backwards by {self._last_ts - ts} ms")
            if ts == self._last_ts:
                self._sequence = (self._sequence + 1) & 0xFFF
                if self._sequence == 0:
                    ts = self._wait_next_ms(self._last_ts)
            else:
                self._sequence = 0
            self._last_ts = ts
            return (
                ((ts - CUSTOM_EPOCH_MS) << 22)
                | (self._datacenter_id << 17)
                | (self._worker_id << 12)
                | self._sequence
            )

    @staticmethod
    def _current_ms() -> int:
        return int(time.time() * 1000)

    def _wait_next_ms(self, last_ts: int) -> int:
        ts = self._current_ms()
        while ts <= last_ts:
            ts = self._current_ms()
        return ts

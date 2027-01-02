"""Collect runtime QoS metrics for MAPE-K and ML."""

from collections import deque
import os
from pathlib import Path


def process_cpu_seconds(pid):
    """讀 /proc 取得行程累計 CPU 秒數（僅 Linux / WSL）。"""
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


def process_ram_mb(pid):
    """Read process RSS in MiB from Linux /proc."""
    with Path(f"/proc/{pid}/status").open() as file:
        for line in file:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024

    raise RuntimeError(f"Cannot read RSS for PID {pid}")


class QoSMonitor:
    def __init__(self, window_seconds=5.0):
        self.window_seconds = window_seconds
        self.records = deque()
        self.started_at = None

    def record(self, now, route, status, rtt_ms):
        """Record a completed request."""
        self.records.append(
            (now, route, status, rtt_ms)
        )

    def snapshot(self, now):
        """Calculate metrics from the recent time window."""
        if self.started_at is None:
            self.started_at = now

        cutoff = now - self.window_seconds

        while self.records and self.records[0][0] <= cutoff:
            self.records.popleft()

        local = [
            r for r in self.records
            if r[1] == "local"
        ]

        successful = [
            r for r in local
            if r[2] == "ok"
        ]

        total = len(local)
        success_count = len(successful)

        rtt_ms = (
            sum(r[3] for r in successful) / success_count
            if success_count else None
        )

        success_rate = (
            success_count / total * 100
            if total else None
        )

        span = min(
            self.window_seconds,
            now - self.started_at
        )

        throughput = (
            success_count / span
            if span > 0 else None
        )

        return {
            "completed": total,
            "successful": success_count,
            "rtt_ms": rtt_ms,
            "success_rate_pct": success_rate,
            "throughput_rps": throughput,
        }

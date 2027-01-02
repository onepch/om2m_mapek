"""用固定亂數種子產生請求時間表，讓各模式收到完全相同的負載。"""
import random

from core.config import PHASES


def build_schedule(seed):
    """回傳依時間排序的 [(送出時間, 階段, 優先權), ...]（Poisson 到達）。"""
    rng = random.Random(seed)
    events = []
    start = 0.0
    for name, duration, low_rps, high_rps in PHASES:
        for priority, rps in (("low", low_rps), ("high", high_rps)):
            t = start + rng.expovariate(rps)
            while t < start + duration:
                events.append((t, name, priority))
                t += rng.expovariate(rps)
        start += duration
    return sorted(events)


def total_duration():
    return sum(phase[1] for phase in PHASES)

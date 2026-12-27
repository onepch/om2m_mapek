"""Prepare QoS metrics for RF feature conversion."""

import math


RF_FEATURES = (
    "timestamp",
    "rtt",
    "cpu",
    "ram",
    "success rate",
    "latency",
    "throughput",
    "symptom_encoded",
    "cpu_to_ram",
    "throughput_to_success_rate",
    "latency_to_throughput",
    "performance_score",
)


def read_number(value):
    """Convert a CSV value to a finite number."""
    if value is None or value == "":
        return None

    number = float(value)

    if not math.isfinite(number):
        raise ValueError(f"Invalid numeric value: {value}")

    return number


def normalize_cpu(raw_cpu, cpu_cores):
    """Express process CPU usage relative to CPU capacity."""
    if cpu_cores <= 0:
        raise ValueError("CPU capacity must be positive")

    raw_cpu = read_number(raw_cpu)

    if raw_cpu is None:
        return None

    return raw_cpu / cpu_cores


def normalize_ram(rss_mb, capacity_mb):
    """Express process RSS relative to memory capacity."""
    if capacity_mb <= 0:
        raise ValueError("Memory capacity must be positive")

    rss_mb = read_number(rss_mb)

    if rss_mb is None:
        return None

    return rss_mb / capacity_mb * 100


def prepare_metrics(sample, cpu_cores, ram_capacity_mb):
    """Prepare metrics under local unit assumptions for RF conversion.

    Unconfirmed assumptions relative to the reference paper/model:
    - timestamp: uses wall-clock Unix seconds in om2m mode (epoch ms vs relative
      seconds is unconfirmed).
    - rtt_ms / rtt_seconds: derived from the 5s sliding-window mean of
      successful client-side local CIN writes (paper measured server-side
      latency and RTT separately).
    - cpu_pct / ram_pct: MN-CSE process usage divided by host capacity rather
      than host-wide utilization.
    """
    rtt_ms = read_number(sample["local_rtt_ms"])

    return {
        "timestamp": read_number(sample["timestamp"]),
        "rtt_ms": rtt_ms,
        "rtt_seconds": (
            rtt_ms / 1000 if rtt_ms is not None else None
        ),
        "cpu_pct": normalize_cpu(
            sample["mn_real_cpu_pct"], cpu_cores
        ),
        "ram_pct": normalize_ram(
            sample["mn_real_ram_mb"], ram_capacity_mb
        ),
        "success_rate_pct": read_number(
            sample["local_success_rate_pct"]
        ),
        "throughput_rps": read_number(
            sample["local_throughput_rps"]
        ),
    }


def validate_features(features):
    """Reject incomplete or unexpected RF feature vectors."""
    missing = [
        name for name in RF_FEATURES
        if name not in features or features[name] is None
    ]

    unexpected = [
        name for name in features
        if name not in RF_FEATURES
    ]

    if missing or unexpected:
        raise ValueError(
            f"Missing features: {missing}; "
            f"Unexpected features: {unexpected}"
        )

    values = [read_number(features[name]) for name in RF_FEATURES]

    if any(value is None for value in values):
        raise ValueError("RF features must not be empty")

    return values

def build_features(metrics, symptom, score):
    """Build the 12-feature vector expected by the pretrained RF.

    Unconfirmed assumptions:
    - rtt is mapped to seconds while latency uses milliseconds from the same
      client-side RTT measurement.
    - symptom_encoded and performance_score are fixed CLI constants for a run
      because the original dynamic encoding/formula is unknown.
    """
    if any(value is None for value in metrics.values()):
        return None

    ram = metrics["ram_pct"]
    rate = metrics["success_rate_pct"]
    throughput = metrics["throughput_rps"]

    if min(ram, rate, throughput) <= 0:
        return None

    cpu = metrics["cpu_pct"]
    latency = metrics["rtt_ms"]

    return {
        "timestamp": metrics["timestamp"],
        "rtt": metrics["rtt_seconds"],
        "cpu": cpu,
        "ram": ram,
        "success rate": rate,
        "latency": latency,
        "throughput": throughput,
        "symptom_encoded": symptom,
        "cpu_to_ram": cpu / ram,
        "throughput_to_success_rate": throughput / rate,
        "latency_to_throughput": latency / throughput,
        "performance_score": score,
    }

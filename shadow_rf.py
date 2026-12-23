"""Replay QoS samples with exploratory RF inputs."""

import argparse
import csv
from pathlib import Path

from feature_adapter import RF_FEATURES, prepare_metrics


def build_features(metrics, symptom, score):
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


def replay(sample_path, out_path, model, cores, memory, score):
    required = {
        "t", "level", "timestamp", "local_rtt_ms",
        "mn_real_cpu_pct", "mn_real_ram_mb",
        "local_success_rate_pct", "local_throughput_rps",
    }
    fields = [
        "t", "rule_level", "status",
        "rf_prediction", "inference_ms", *RF_FEATURES,
    ]

    with open(sample_path, newline="", encoding="utf-8") as source:
        reader = csv.DictReader(source)

        if not required.issubset(reader.fieldnames or []):
            raise ValueError("Missing required sample columns")

        with open(out_path, "x", newline="", encoding="utf-8") as target:
            writer = csv.DictWriter(target, fieldnames=fields)
            writer.writeheader()

            for sample in reader:
                if None in sample or None in sample.values():
                    raise ValueError("Malformed sample row")

                base = {
                    "t": sample["t"],
                    "rule_level": sample["level"],
                }
                metrics = prepare_metrics(sample, cores, memory)

                for symptom in (0, 1, 2):
                    features = build_features(metrics, symptom, score)

                    if features is None:
                        writer.writerow({
                            **base,
                            "status": "skipped",
                            "symptom_encoded": symptom,
                            "performance_score": score,
                        })
                        continue

                    result = model.predict(features)

                    writer.writerow({
                        **base,
                        "status": "ok",
                        "rf_prediction": result["prediction"],
                        "inference_ms": result["inference_ms"],
                        **features,
                    })


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--cpu-cores", type=int, required=True)
    parser.add_argument("--ram-mb", type=float, required=True)
    parser.add_argument("--performance-score", type=float, required=True)
    parser.add_argument("--trust-model", action="store_true")
    args = parser.parse_args()

    if args.cpu_cores <= 0 or args.ram_mb <= 0:
        parser.error("Resource capacity must be positive")

    from author_rf import AuthorRF

    model = AuthorRF(args.model, trust_model=args.trust_model)
    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)

    replay(
        args.samples, path, model, args.cpu_cores,
        args.ram_mb, args.performance_score,
    )

    print(f"Exploratory predictions saved to {path}")


if __name__ == "__main__":
    main()

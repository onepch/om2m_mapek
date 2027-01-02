"""Replay QoS samples with exploratory RF inputs."""

import argparse
import csv
from pathlib import Path

from core.feature_adapter import (RF_FEATURES, prepare_metrics, build_features,)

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

    from core.author_rf import AuthorRF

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

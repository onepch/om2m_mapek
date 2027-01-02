"""Persist per-run measurements and metadata in the existing CSV/JSON format."""
import csv
import json
from pathlib import Path

from core import config as C
from core.experiment_options import pool_allocation, run_subdir_name
from shadow.online_shadow import SHADOW_FIELDS


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(header)
        writer.writerows(rows)


def save_results(args, requests, samples, probes, shadow, advisor, rf_decisions, evidence):
    """Write all applicable output files and return the run directory."""
    subdir = args.subdir or run_subdir_name(
        args.backend,
        args.seed,
        no_window=args.no_window,
        no_hysteresis=args.no_hysteresis,
        no_dwell=args.no_dwell,
        switch_penalty_ms=args.switch_penalty_ms,
        overload_floor=args.overload_floor,
        tag=args.tag,
    )
    folder = Path(args.out) / subdir / args.mode
    folder.mkdir(parents=True, exist_ok=True)
    local_pool_workers, cloud_pool_workers = pool_allocation(
        args.pool_mode, args.pool_workers
    )
    metadata = {
        "mode": args.mode, "backend": args.backend, "seed": args.seed,
        "request_timeout_s": args.request_timeout,
        "deadline_metric": "client_elapsed_unrounded",
        "recovery_policy": args.recovery_policy,
        "probe_timeout_s": args.probe_timeout,
        "pool_mode": args.pool_mode,
        "pool_workers": args.pool_workers,
        "mni": C.MNI if args.backend == "om2m" else None,
        "local_pool_workers": local_pool_workers if args.backend == "om2m" else None,
        "cloud_pool_workers": cloud_pool_workers if args.backend == "om2m" else None,
        "qos_normal_rtt_ms": args.qos_normal_rtt_ms,
        "qos_critical_rtt_ms": args.qos_critical_rtt_ms,
        "rule_cpu_cores": args.rule_cpu_cores,
        "rule_ram_mb": args.rule_ram_mb,
        "switch_penalty_ms": args.switch_penalty_ms,
        "overload_floor": args.overload_floor if args.mode == "mapek-ml" else None,
        "use_window": not args.no_window,
        "use_hysteresis": not args.no_hysteresis,
        "use_dwell": not args.no_dwell,
        "sample_interval_s": C.SAMPLE_INTERVAL,
        "rf_cpu_cores": args.rf_cpu_cores,
        "mn_ram_mb": args.mn_ram_mb,
        "rf_symptom": args.rf_symptom, "rf_score": args.rf_score,
    }
    (folder / "run_config.json").write_text(
        json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
    )
    write_csv(folder / "requests.csv",
              ["t", "phase", "priority", "route", "level", "status", "rtt_ms",
               "raw_status", "queue_ms", "http_ms", "http_status",
               "detail_reason"],
              sorted(requests))
    write_csv(folder / "samples.csv",
              ["t", "level", "rho_total", "rho_high", "local_queue",
               "local_cpu_pct", "cloud_cpu_pct", "mn_real_cpu_pct",
               "timestamp", "mn_real_ram_mb", "mn_real_ram_pct",
               "local_completed", "local_successful", "local_rtt_ms",
               "local_success_rate_pct", "local_throughput_rps"], samples)
    if probes is not None:
        write_csv(
            folder / "probes.csv",
            [ "t_start", "t_end", "level", "status", "http_status", "elapsed_ms",],
            probes,)
    if shadow is not None:
        write_csv(
            folder / "shadow.csv",
            SHADOW_FIELDS,
            [
                [row.get(field, "") for field in SHADOW_FIELDS]
                for row in shadow.rows
            ],
        )
    if args.mode in ("mapek-qos", "mapek-ml"):
        filename = (
            "rf_decisions.csv" if advisor is not None
            else "control_decisions.csv"
        )
        write_csv(
            folder / filename,
            ["t", "decision_time", "previous_level", "symptom_encoded",
             "performance_score", "status", "reason", "rf_prediction",
             "inference_ms", "level", "rule_class", "trigger_reason",
             "decision_source", "window_samples", "planned_level",
             "cloud_probe_status", "cloud_probe_ms", "mn_probe_ok",
             "decision_ms"],
            rf_decisions,
        )
    if evidence:
        ev_payload = {
            "mode": args.mode,
            "seed": args.seed,
            "http_201_counts": {
                "local": sum(1 for r in requests if r[3] == "local" and r[10] == 201),
                "cloud": sum(1 for r in requests if r[3] == "cloud" and r[10] == 201),
            },
            "cse_snapshots": evidence,
        }
        (folder / "om2m_evidence.json").write_text(
            json.dumps(ev_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    return folder

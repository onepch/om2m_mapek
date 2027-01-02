"""Load experiment data, validate settings and calculate evaluation metrics."""
from bisect import bisect_left
import csv
import json
import math
from pathlib import Path

from core import config as C

MODES = ["baseline", "naive", "mapek", "mapek-qos", "mapek-ml"]
DEFAULT_BURST_PHASES = ("peak", "alarm_storm")
DEFAULT_OVERLOAD_PHASES = ("peak", "alarm_storm")
OVERLOAD_TARGET_LEVELS = {"peak": 1, "alarm_storm": 2}
CONSISTENCY_KEYS = (
    "seed",
    "backend",
    "pool_mode",
    "pool_workers",
    "mni",
    "request_timeout_s",
    "probe_timeout_s",
    "sample_interval_s",
    "recovery_policy",
    "overload_floor",
    "qos_normal_rtt_ms",
    "qos_critical_rtt_ms",
    "rule_cpu_cores",
    "rule_ram_mb",
    "switch_penalty_ms",
    "use_window",
    "use_hysteresis",
    "use_dwell",
    "rf_cpu_cores",
    "mn_ram_mb",
    "model_sha256",
)
QOS_MODES = ("mapek-qos", "mapek-ml")


def read(path, *, missing_ok=False):
    """Read CSV rows; optionally treat a missing file as empty."""
    if missing_ok and not Path(path).is_file():
        return []
    with open(path, encoding="utf-8") as file:
        return list(csv.DictReader(file))


def p95(values, *, empty=math.nan):
    """Use the original percentile index and a caller-selected empty value."""
    values = sorted(values)
    return values[int(0.95 * (len(values) - 1))] if values else empty


def mean(values, *, empty=0.0):
    """Compute the arithmetic mean, preserving the caller's empty value."""
    return sum(values) / len(values) if values else empty


def summarize_counts(rows):
    """回傳 (成功筆數, 總筆數, 成功率%, 平均成功RTT, 成功RTT P95)。"""
    ok = [float(r["rtt_ms"]) for r in rows if r["status"] == "ok"]
    total = len(rows)
    success = 100 * len(ok) / total if total else 0.0
    return len(ok), total, success, mean(ok) if ok else math.nan, p95(ok)


def summarize(rows):
    """成功率含逾時與拒絕；RTT 只算成功者，所以一定要兩者一起看。"""
    _, _, success, average, tail = summarize_counts(rows)
    return success, average, tail


def phase_bounds(phases=C.PHASES):
    """從 config.PHASES 計算各階段 (start_s, end_s) 與總時長。"""
    bounds = {}
    cursor = 0.0
    for name, duration, _, _ in phases:
        end = cursor + float(duration)
        if name not in bounds:
            bounds[name] = (cursor, end)
        else:
            bounds[name] = (bounds[name][0], end)
        cursor = end
    return bounds, cursor


def phase_timeline(phases=C.PHASES):
    """回傳依時間順序合併相鄰同名階段的 [{name, start, end}, ...]。"""
    timeline = []
    cursor = 0.0
    for name, duration, _, _ in phases:
        end = cursor + float(duration)
        if timeline and timeline[-1]["name"] == name:
            timeline[-1]["end"] = end
        else:
            timeline.append({"name": name, "start": cursor, "end": end})
        cursor = end
    return timeline


def phase_at(t_val, timeline):
    for item in timeline:
        if item["start"] - 1e-9 <= t_val < item["end"] - 1e-9:
            return item["name"]
    return timeline[-1]["name"] if timeline else ""


def align_requests_to_samples(requests, samples, default_interval=C.SAMPLE_INTERVAL):
    """依時間戳將請求對齊至監控取樣窗 (t_prev, t_cur]。"""
    ordered_samples = sorted(samples, key=lambda s: float(s["t"]))
    bins = [[] for _ in ordered_samples]
    if not ordered_samples:
        return ordered_samples, bins, [], len(requests)

    sample_times = [float(s["t"]) for s in ordered_samples]
    intervals = [
        max(1e-6, sample_times[i] - (sample_times[i - 1] if i > 0 else 0.0))
        for i in range(len(sample_times))
    ]
    tail_slack = max(default_interval, intervals[-1])
    out_of_range = 0

    for req in requests:
        t_req = float(req["t"])
        idx = bisect_left(sample_times, t_req)
        if idx < len(bins):
            bins[idx].append(req)
        elif t_req <= sample_times[-1] + tail_slack:
            bins[-1].append(req)
        else:
            out_of_range += 1
    return ordered_samples, bins, intervals, out_of_range


def load_decisions(mode_dir):
    for filename in ("rf_decisions.csv", "control_decisions.csv"):
        path = mode_dir / filename
        if path.is_file():
            return read(path), filename
    return [], None


def load_run_config(mode_dir):
    path = mode_dir / "run_config.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _applies_to_mode(key, mode):
    # Older baseline runs recorded unused CLI defaults for QoS controls.
    if key in ("recovery_policy", "qos_normal_rtt_ms", "qos_critical_rtt_ms",
               "rule_cpu_cores", "rule_ram_mb", "rf_cpu_cores"):
        return mode in QOS_MODES
    if key in ("overload_floor", "model_sha256"):
        return mode == "mapek-ml"
    if key in ("use_window", "use_hysteresis", "use_dwell"):
        return mode == "mapek"
    return True


def verify_mode_consistency(mode_dirs, data=None):
    """抽查同輪各模式的 run_config.json 與請求筆數，確認沒有混用不同設定。"""
    warnings = []
    configs = {}
    seen = {}
    for mode, mdir in mode_dirs.items():
        cfg = load_run_config(mdir)
        configs[mode] = cfg
        if not cfg:
            warnings.append(f"{mode}: 缺少 run_config.json，無法驗證設定")
            continue
        for key in CONSISTENCY_KEYS:
            val = cfg.get(key)
            if not _applies_to_mode(key, mode):
                continue
            if key not in seen:
                seen[key] = (val, mode)
            elif seen[key][0] != val:
                warnings.append(
                    f"設定混用 [{key}]: {seen[key][1]}={seen[key][0]} vs {mode}={val}"
                )

    req_counts = {}
    for mode, mdir in mode_dirs.items():
        if data and mode in data:
            req_counts[mode] = len(data[mode][0])
        elif (mdir / "requests.csv").is_file():
            req_counts[mode] = len(read(mdir / "requests.csv"))
    if len(set(req_counts.values())) > 1:
        detail = ", ".join(f"{m}={c}" for m, c in req_counts.items())
        warnings.append(f"各模式請求筆數不一致 ({detail})")

    ref_cfg = next((c for c in configs.values() if c), {})
    qos_cfg = next((configs[m] for m in QOS_MODES if configs.get(m)), {})
    parts = []
    if ref_cfg.get("seed") is not None:
        parts.append(f"seed={ref_cfg['seed']}")
    if ref_cfg.get("backend"):
        parts.append(f"backend={ref_cfg['backend']}")
    if ref_cfg.get("pool_mode"):
        parts.append(f"pool={ref_cfg['pool_mode']}({ref_cfg.get('pool_workers', 64)})")
    if ref_cfg.get("request_timeout_s") is not None:
        parts.append(f"timeout={ref_cfg['request_timeout_s']}s")
    if qos_cfg.get("rf_cpu_cores") is not None:
        parts.append(f"cores={qos_cfg['rf_cpu_cores']}")
    if ref_cfg.get("mn_ram_mb") is not None:
        parts.append(f"ram={ref_cfg['mn_ram_mb']}MB")
    normal = qos_cfg.get("qos_normal_rtt_ms")
    critical = qos_cfg.get("qos_critical_rtt_ms")
    if normal is not None and critical is not None:
        parts.append(f"QoS RTT 門檻={normal}/{critical} ms")
    if qos_cfg.get("recovery_policy"):
        parts.append(f"recovery={qos_cfg['recovery_policy']}")
    summary = "｜".join(parts) if parts else "無 run_config.json"
    if warnings:
        summary += f"｜警告 {len(warnings)} 項"
    elif req_counts:
        summary += f"｜CSV抽查一致 ({next(iter(req_counts.values()))} 筆)"
    return {
        "ok": not warnings,
        "warnings": warnings,
        "configs": configs,
        "req_counts": req_counts,
        "summary": summary,
    }


def _resolve_phase_span(phase_name, requests, bounds):
    if phase_name in bounds:
        return bounds[phase_name]
    ts = [float(r["t"]) for r in requests if r.get("phase") == phase_name]
    if not ts:
        return None
    return min(ts), max(ts)


def measure_p95_reduction(data, burst_phases=DEFAULT_BURST_PHASES):
    """計算指定突發階段相對於 baseline 的成功 RTT P95 降幅。"""
    baseline_rows = data.get("baseline", ([], []))[0]
    results = {}
    for phase in burst_phases:
        base_phase_rows = [r for r in baseline_rows if r.get("phase") == phase]
        base_ok, base_total, base_sr, _, base_p95 = summarize_counts(base_phase_rows)

        mode_stats = {}
        for mode, (requests, _) in data.items():
            rows = [r for r in requests if r.get("phase") == phase]
            ok_cnt, total_cnt, sr, _, mode_p95 = summarize_counts(rows)
            reduction = math.nan
            if (
                "baseline" in data
                and math.isfinite(base_p95)
                and base_p95 > 0
                and math.isfinite(mode_p95)
            ):
                reduction = (base_p95 - mode_p95) / base_p95 * 100.0
            mode_stats[mode] = {
                "ok": ok_cnt,
                "total": total_cnt,
                "success_rate_pct": sr,
                "p95_ms": mode_p95,
                "reduction_pct": reduction,
                "meets_30pct": bool(math.isfinite(reduction) and reduction >= 30.0),
            }

        ml_vs_qos = math.nan
        if "mapek-qos" in mode_stats and "mapek-ml" in mode_stats:
            qos_p95 = mode_stats["mapek-qos"]["p95_ms"]
            ml_p95 = mode_stats["mapek-ml"]["p95_ms"]
            if math.isfinite(qos_p95) and qos_p95 > 0 and math.isfinite(ml_p95):
                ml_vs_qos = (qos_p95 - ml_p95) / qos_p95 * 100.0

        results[phase] = {
            "baseline_ok": base_ok,
            "baseline_total": base_total,
            "baseline_p95_ms": base_p95,
            "baseline_success_rate_pct": base_sr,
            "modes": mode_stats,
            "ml_vs_qos_reduction_pct": ml_vs_qos,
        }
    return results


def _initial_level_before(samples, decisions, phase_start):
    if decisions:
        prior = [d for d in decisions if float(d["t"]) < phase_start]
        if prior:
            return int(prior[-1]["level"])
        at_or_after = [d for d in decisions if float(d["t"]) >= phase_start]
        if at_or_after and "previous_level" in at_or_after[0]:
            return int(at_or_after[0]["previous_level"])
    if samples:
        prior = [s for s in samples if float(s["t"]) < phase_start]
        if prior:
            return int(prior[-1]["level"])
    return 0


def measure_offload_reaction(
    mode,
    requests,
    samples,
    decisions,
    phase_name,
    phase_start,
    phase_end,
    min_level=None,
):
    """量測持續過載階段的卸載反應時間與連續越界至決策生效時間。"""
    target_level = min_level if min_level is not None else OVERLOAD_TARGET_LEVELS.get(phase_name, 1)
    initial_level = _initial_level_before(samples, decisions, phase_start)
    if initial_level >= target_level:
        return {
            "phase": phase_name,
            "target_level": target_level,
            "status": "already_offloading",
            "initial_level": initial_level,
            "req_reaction_s": None,
            "obs_to_decision_s": None,
            "upgrade_t": None,
            "first_obs_t": None,
            "first_cloud_req_t": None,
            "new_level": initial_level,
            "after_phase_end": False,
        }

    if mode == "baseline":
        return {
            "phase": phase_name,
            "target_level": target_level,
            "status": "not_triggered",
            "initial_level": initial_level,
            "req_reaction_s": None,
            "obs_to_decision_s": None,
            "upgrade_t": None,
            "first_obs_t": None,
            "first_cloud_req_t": None,
            "new_level": None,
            "after_phase_end": False,
        }

    up_idx = None
    t_eff = None
    new_level = None
    obs_to_decision_s = None
    first_obs_t = None

    if decisions:
        for idx, row in enumerate(decisions):
            t_obs = float(row["t"])
            if not (phase_start <= t_obs < phase_end):
                continue
            prev_lv = int(row["previous_level"])
            cur_lv = int(row["level"])
            if cur_lv > prev_lv and cur_lv >= target_level:
                up_idx = idx
                t_eff = float(row.get("decision_time") or row["t"])
                new_level = cur_lv
                rc = row.get("rule_class", "")
                tr = row.get("trigger_reason", "")
                first_idx = idx
                for j in range(idx - 1, -1, -1):
                    prev_row = decisions[j]
                    if (
                        int(prev_row["level"]) == prev_lv
                        and prev_row.get("rule_class", "") == rc
                        and prev_row.get("trigger_reason", "") == tr
                    ):
                        first_idx = j
                    else:
                        break
                first_obs_t = float(decisions[first_idx]["t"])
                obs_to_decision_s = t_eff - first_obs_t
                break
    else:
        prev_lv = initial_level
        for row in samples:
            t_obs = float(row["t"])
            cur_lv = int(row["level"])
            if t_obs < phase_start:
                prev_lv = cur_lv
                continue
            if t_obs >= phase_end:
                break
            if cur_lv > prev_lv and cur_lv >= target_level:
                t_eff = t_obs
                new_level = cur_lv
                break
            prev_lv = cur_lv

    if t_eff is None:
        return {
            "phase": phase_name,
            "target_level": target_level,
            "status": "not_triggered",
            "initial_level": initial_level,
            "req_reaction_s": None,
            "obs_to_decision_s": None,
            "upgrade_t": None,
            "first_obs_t": None,
            "first_cloud_req_t": None,
            "new_level": None,
            "after_phase_end": False,
        }

    cloud_req_t = None
    for req in requests:
        t_req = float(req["t"])
        if t_req >= t_eff and req["route"] == "cloud" and int(req["level"]) >= target_level:
            cloud_req_t = t_req
            break

    if cloud_req_t is None:
        return {
            "phase": phase_name,
            "target_level": target_level,
            "status": "no_request_after_switch",
            "initial_level": initial_level,
            "req_reaction_s": None,
            "obs_to_decision_s": obs_to_decision_s,
            "upgrade_t": t_eff,
            "first_obs_t": first_obs_t,
            "first_cloud_req_t": None,
            "new_level": new_level,
            "after_phase_end": False,
        }

    return {
        "phase": phase_name,
        "target_level": target_level,
        "status": "ok",
        "initial_level": initial_level,
        "req_reaction_s": cloud_req_t - phase_start,
        "obs_to_decision_s": obs_to_decision_s,
        "upgrade_t": t_eff,
        "first_obs_t": first_obs_t,
        "first_cloud_req_t": cloud_req_t,
        "new_level": new_level,
        "after_phase_end": cloud_req_t >= phase_end,
    }


def measure_recovery(
    mode,
    requests,
    samples,
    decisions,
    rec_start,
    rec_end,
    window_s=5.0,
    step_s=0.5,
):
    """分別量測 recovery 階段的成功率回升時間與穩定回到 L0 時間。"""
    sr_recovered = False
    sr_recovery_s = None
    sr_window_start_s = None

    if rec_end - rec_start >= window_s - 1e-9:
        k = 0
        while True:
            w = rec_start + window_s + k * step_s
            if w > rec_end + 1e-9:
                break
            w_eff = min(w, rec_end)
            win_start = w_eff - window_s
            include_end = abs(w_eff - rec_end) < 1e-9
            win_reqs = [
                r for r in requests
                if win_start - 1e-9 <= float(r["t"]) and (
                    float(r["t"]) <= w_eff + 1e-9 if include_end else float(r["t"]) < w_eff
                )
            ]
            if win_reqs:
                ok_cnt = sum(1 for r in win_reqs if r["status"] == "ok")
                if ok_cnt / len(win_reqs) >= 0.90:
                    sr_recovered = True
                    sr_recovery_s = w_eff - rec_start
                    sr_window_start_s = win_start - rec_start
                    break
            k += 1

    l0_recovered = False
    l0_recovery_s = None
    already_l0 = False

    ordered_samples = sorted(
        [(float(s["t"]), int(s["level"])) for s in samples if float(s["t"]) >= rec_start - 1e-9],
        key=lambda item: item[0],
    )
    non_zero_decisions = [
        float(d["t"]) for d in (decisions or [])
        if float(d["t"]) >= rec_start - 1e-9 and int(d["level"]) != 0
    ]

    run_start = None
    run_end = None
    for t_val, lv in ordered_samples:
        if lv == 0:
            if run_start is None:
                run_start = t_val
            run_end = t_val
            if run_end - run_start >= window_s - 1e-9:
                if not any(run_start <= dt <= run_end for dt in non_zero_decisions):
                    l0_recovered = True
                    l0_recovery_s = max(0.0, run_start - rec_start)
                    already_l0 = run_start <= rec_start + 1e-9 and _initial_level_before(
                        samples, decisions, rec_start
                    ) == 0
                    break
        else:
            run_start = None
            run_end = None

    return {
        "rec_start": rec_start,
        "rec_end": rec_end,
        "window_s": window_s,
        "sr_recovered": sr_recovered,
        "sr_recovery_s": sr_recovery_s,
        "sr_window_start_s": sr_window_start_s,
        "l0_recovered": l0_recovered,
        "l0_recovery_s": l0_recovery_s,
        "already_l0": already_l0,
    }


def measure_control_cost(mode, requests, samples, decisions):
    """計算控制成本：切換次數、卸載比例、決策耗時與 ML 推論/採用/P95。"""
    levels = [int(s["level"]) for s in samples]
    switches = sum(a != b for a, b in zip(levels, levels[1:]))
    offload_pct = 100.0 * mean([r["route"] == "cloud" for r in requests]) if requests else 0.0

    dec_ms_vals = []
    dec_estimated = False
    if decisions:
        explicit = [
            float(d["decision_ms"]) for d in decisions
            if d.get("decision_ms") not in (None, "")
        ]
        if explicit:
            dec_ms_vals = explicit
        else:
            dec_ms_vals = [
                max(0.0, (float(d["decision_time"]) - float(d["t"])) * 1000.0)
                for d in decisions
                if d.get("decision_time") not in (None, "") and d.get("t") not in (None, "")
            ]
            dec_estimated = bool(dec_ms_vals)

    has_rf_cols = bool(decisions) and (
        mode == "mapek-ml"
        or any(
            d.get("rf_prediction", "") != "" or d.get("inference_ms", "") != ""
            or d.get("status") in ("ok", "error", "skipped")
            for d in decisions
        )
    )
    rf_inferences = 0
    rf_adopted = 0
    rf_skipped = 0
    rf_p95_ms = math.nan
    if has_rf_cols:
        inf_vals = [
            float(d["inference_ms"]) for d in decisions
            if d.get("inference_ms") not in (None, "")
        ]
        rf_inferences = sum(
            1 for d in decisions
            if d.get("inference_ms") not in (None, "") or d.get("status") in ("ok", "error")
        )
        rf_adopted = sum(1 for d in decisions if d.get("decision_source") == "rf")
        rf_skipped = sum(1 for d in decisions if d.get("status") == "skipped")
        rf_p95_ms = p95(inf_vals)

    return {
        "switches": switches,
        "offload_pct": offload_pct,
        "decision_count": len(decisions),
        "decision_avg_ms": mean(dec_ms_vals) if dec_ms_vals else math.nan,
        "decision_p95_ms": p95(dec_ms_vals),
        "decision_estimated": dec_estimated,
        "has_rf": has_rf_cols,
        "rf_inferences": rf_inferences,
        "rf_adopted": rf_adopted,
        "rf_skipped": rf_skipped,
        "rf_p95_ms": rf_p95_ms,
    }


def evaluate_run(
    folder,
    burst_phases=DEFAULT_BURST_PHASES,
    overload_phases=DEFAULT_OVERLOAD_PHASES,
    recovery_window=5.0,
    recovery_step=0.5,
):
    """載入單一實驗資料夾（含各模式）並計算全部驗收指標。"""
    data = {}
    decisions_map = {}
    configs_map = {}
    for mode in MODES:
        mode_dir = folder / mode
        req_path = mode_dir / "requests.csv"
        smp_path = mode_dir / "samples.csv"
        if not req_path.is_file():
            continue
        requests = read(req_path)
        samples = read(smp_path) if smp_path.is_file() else []
        decisions, _ = load_decisions(mode_dir)
        data[mode] = (requests, samples)
        decisions_map[mode] = decisions
        configs_map[mode] = load_run_config(mode_dir)

    if not data:
        return None

    bounds, _ = phase_bounds()
    p95_reductions = measure_p95_reduction(data, burst_phases)

    per_mode = {}
    for mode, (requests, samples) in data.items():
        decisions = decisions_map.get(mode, [])
        reactions = {}
        for phase_name in overload_phases:
            span = _resolve_phase_span(phase_name, requests, bounds)
            if span is not None:
                reactions[phase_name] = measure_offload_reaction(
                    mode, requests, samples, decisions, phase_name, span[0], span[1]
                )
        rec_span = _resolve_phase_span("recovery", requests, bounds)
        recovery = None
        if rec_span is not None:
            recovery = measure_recovery(
                mode,
                requests,
                samples,
                decisions,
                rec_span[0],
                rec_span[1],
                window_s=recovery_window,
                step_s=recovery_step,
            )
        cost = measure_control_cost(mode, requests, samples, decisions)
        overall_ok, overall_total, overall_sr, overall_avg, overall_p95 = summarize_counts(requests)
        high_ok, high_total, high_sr, _, _ = summarize_counts(
            [r for r in requests if r.get("priority") == "high"]
        )
        per_mode[mode] = {
            "config": configs_map.get(mode, {}),
            "overall": {
                "ok": overall_ok,
                "total": overall_total,
                "success_rate_pct": overall_sr,
                "avg_rtt_ms": overall_avg,
                "p95_rtt_ms": overall_p95,
            },
            "high": {
                "ok": high_ok,
                "total": high_total,
                "success_rate_pct": high_sr,
            },
            "reactions": reactions,
            "recovery": recovery,
            "cost": cost,
        }

    return {
        "data": data,
        "decisions": decisions_map,
        "p95_reductions": p95_reductions,
        "per_mode": per_mode,
    }


def discover_batch_runs(folder):
    """在批次目錄底下找出各 seed 資料夾（如 om2m_seed1、sim_seed2）。"""
    found = []
    for candidate in sorted(folder.iterdir()):
        if not candidate.is_dir():
            continue
        if any((candidate / m / "requests.csv").is_file() for m in MODES):
            found.append((candidate.name, candidate))
    if found:
        return found
    for sub in sorted(folder.iterdir()):
        if not sub.is_dir():
            continue
        for candidate in sorted(sub.iterdir()):
            if candidate.is_dir() and any((candidate / m / "requests.csv").is_file() for m in MODES):
                found.append((f"{sub.name}/{candidate.name}", candidate))
    return found


def check_batch_consistency(seed_results):
    """檢查不同 seed / 模式之間的實驗設定是否一致。"""
    warnings = []
    seen = {}
    for seed_label, result in seed_results:
        for mode, info in result["per_mode"].items():
            cfg = info.get("config") or {}
            if not cfg:
                continue
            for key in CONSISTENCY_KEYS:
                if key == "seed":
                    continue
                val = cfg.get(key)
                if not _applies_to_mode(key, mode):
                    continue
                if key not in seen:
                    seen[key] = (val, f"{seed_label}/{mode}")
                elif seen[key][0] != val:
                    warnings.append(
                        f"設定不一致 [{key}]: {seen[key][1]}={seen[key][0]} vs {seed_label}/{mode}={val}"
                    )
    return warnings

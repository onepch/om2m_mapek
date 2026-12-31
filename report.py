"""彙整指標、驗收統計並畫圖。用法：python3 report.py results/sim_seed1 [--batch]"""
import argparse
from bisect import bisect_left
import csv
import json
import math
import statistics
import sys
from pathlib import Path

import config as C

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


def read(path):
    with open(path, encoding="utf-8") as file:
        return list(csv.DictReader(file))


def p95(values):
    values = sorted(values)
    return values[int(0.95 * (len(values) - 1))] if values else math.nan


def mean(values):
    return sum(values) / len(values) if values else 0.0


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
            if val is None and key in (
                "recovery_policy", "qos_normal_rtt_ms", "qos_critical_rtt_ms",
                "rule_cpu_cores", "rule_ram_mb", "rf_cpu_cores", "model_sha256",
                "overload_floor",
            ) and mode not in ("mapek-qos", "mapek-ml"):
                continue
            if key == "overload_floor" and mode != "mapek-ml":
                continue
            if key in ("use_window", "use_hysteresis", "use_dwell") and mode != "mapek":
                continue
            if key == "model_sha256" and mode != "mapek-ml":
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
    parts = []
    if ref_cfg.get("seed") is not None:
        parts.append(f"seed={ref_cfg['seed']}")
    if ref_cfg.get("backend"):
        parts.append(f"backend={ref_cfg['backend']}")
    if ref_cfg.get("pool_mode"):
        parts.append(f"pool={ref_cfg['pool_mode']}({ref_cfg.get('pool_workers', 64)})")
    if ref_cfg.get("request_timeout_s") is not None:
        parts.append(f"timeout={ref_cfg['request_timeout_s']}s")
    if ref_cfg.get("rf_cpu_cores") is not None:
        parts.append(f"cores={ref_cfg['rf_cpu_cores']}")
    if ref_cfg.get("mn_ram_mb") is not None:
        parts.append(f"ram={ref_cfg['mn_ram_mb']}MB")
    if ref_cfg.get("recovery_policy"):
        parts.append(f"recovery={ref_cfg['recovery_policy']}")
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


def _fmt_reaction(rec):
    status = rec["status"]
    if status == "already_offloading":
        return f"已在卸載 (L{rec['initial_level']})", "-"
    if status == "not_triggered":
        return "未觸發", "-"
    if status == "no_request_after_switch":
        obs = f"{rec['obs_to_decision_s']:.2f}s" if rec["obs_to_decision_s"] is not None else "N/A"
        return "切換後無請求", obs
    req_s = f"{rec['req_reaction_s']:.2f}s"
    if rec.get("after_phase_end"):
        req_s += " (階段後)"
    obs = f"{rec['obs_to_decision_s']:.2f}s" if rec["obs_to_decision_s"] is not None else "N/A"
    return req_s, obs


def _fmt_recovery(recovery):
    if recovery is None:
        return "N/A", "N/A"
    if recovery["sr_recovered"]:
        sr_txt = f"{recovery['sr_recovery_s']:.1f}s (視窗起於+{recovery['sr_window_start_s']:.1f}s)"
    else:
        sr_txt = "未恢復"
    if recovery["l0_recovered"]:
        l0_txt = f"{recovery['l0_recovery_s']:.1f}s"
        if recovery["already_l0"]:
            l0_txt += " (進入已L0)"
    else:
        l0_txt = "未恢復"
    return sr_txt, l0_txt


def print_table(
    data,
    decisions_map=None,
    burst_phases=DEFAULT_BURST_PHASES,
    overload_phases=DEFAULT_OVERLOAD_PHASES,
    recovery_window=5.0,
    recovery_step=0.5,
):
    decisions_map = decisions_map or {}
    bounds, _ = phase_bounds()

    print(f"{'模式':<10}{'範圍':<13}{'成功/總數':>12}{'成功率%':>9}{'平均RTT':>10}{'P95 RTT':>10}")
    for mode, (requests, samples) in data.items():
        decisions = decisions_map.get(mode, [])
        phases = list(dict.fromkeys(r["phase"] for r in requests))
        groups = [("全部", requests)]
        groups += [(p, [r for r in requests if r["priority"] == p]) for p in ("high", "low")]
        groups += [(p, [r for r in requests if r["phase"] == p]) for p in phases]
        for name, rows in groups:
            ok_cnt, total_cnt, success, average, tail = summarize_counts(rows)
            avg_text = f"{average:.0f}" if math.isfinite(average) else "N/A"
            tail_text = f"{tail:.0f}" if math.isfinite(tail) else "N/A"
            cnt_text = f"{ok_cnt}/{total_cnt}"
            print(
                f"{mode:<10}{name:<13}{cnt_text:>12}{success:>9.1f}"
                f"{avg_text:>10}{tail_text:>10}"
            )
        cost = measure_control_cost(mode, requests, samples, decisions)
        cloud_cnt = sum(1 for r in requests if r.get("route") == "cloud")
        print(
            f"  本地模擬CPU {mean([float(s['local_cpu_pct']) for s in samples]):.1f}%"
            f"｜雲端模擬CPU {mean([float(s['cloud_cpu_pct']) for s in samples]):.1f}%"
            f"｜卸載比例 {cost['offload_pct']:.1f}% ({cloud_cnt}/{len(requests)} 筆上雲)｜切換 {cost['switches']} 次"
        )
        if cost["decision_count"]:
            est_tag = " (由decision_time估算)" if cost["decision_estimated"] else ""
            avg_d = f"{cost['decision_avg_ms']:.2f}ms" if math.isfinite(cost["decision_avg_ms"]) else "N/A"
            p95_d = f"{cost['decision_p95_ms']:.2f}ms" if math.isfinite(cost["decision_p95_ms"]) else "N/A"
            print(f"  決策耗時{est_tag} 平均 {avg_d}｜P95 {p95_d}")
        if cost["has_rf"]:
            rf_p95_txt = f"{cost['rf_p95_ms']:.2f}ms" if math.isfinite(cost["rf_p95_ms"]) else "N/A"
            print(
                f"  RF 推論 {cost['rf_inferences']} 次｜採用 {cost['rf_adopted']} 次"
                f"｜跳過 {cost['rf_skipped']} 次｜推論 P95 {rf_p95_txt}"
            )
        real = [float(s["mn_real_cpu_pct"]) for s in samples if s.get("mn_real_cpu_pct")]
        if real:
            print(f"  MN 行程真實 CPU 平均 {mean(real):.1f}%（100% = 一顆核心）")

    # 突發階段 P95 降幅比較
    has_any_burst = any(
        any(r.get("phase") == bp for r in reqs)
        for bp in burst_phases
        for reqs, _ in data.values()
    )
    if has_any_burst:
        reductions = measure_p95_reduction(data, burst_phases)
        print("\n[突發階段 P95 降幅（基準: baseline，目標 >= 30%）]")
        for phase in burst_phases:
            info = reductions[phase]
            if all(st["total"] == 0 for st in info["modes"].values()):
                continue
            print(f"  階段: {phase}")
            for mode, st in info["modes"].items():
                p95_txt = f"{st['p95_ms']:.0f}ms" if math.isfinite(st["p95_ms"]) else "N/A"
                if mode == "baseline":
                    red_txt = "基準"
                elif math.isfinite(st["reduction_pct"]):
                    flag = "達標" if st["meets_30pct"] else "未達標"
                    red_txt = f"{st['reduction_pct']:+.1f}% ({flag})"
                else:
                    red_txt = "N/A"
                print(
                    f"    {mode:<10} 成功={st['ok']}/{st['total']} "
                    f"P95={p95_txt:<8} 降幅={red_txt}"
                )
            if math.isfinite(info["ml_vs_qos_reduction_pct"]):
                print(f"    mapek-ml vs mapek-qos P95 降幅: {info['ml_vs_qos_reduction_pct']:+.1f}%")

    # 卸載反應時間（目標 < 3s）
    has_any_overload = any(
        _resolve_phase_span(op, reqs, bounds) is not None and any(r.get("phase") == op for r in reqs)
        for op in overload_phases
        for reqs, _ in data.values()
    )
    if has_any_overload:
        print("\n[卸載反應時間（目標 < 3.0s）]")
        for phase in overload_phases:
            rows_printed = False
            for mode, (requests, samples) in data.items():
                if not any(r.get("phase") == phase for r in requests):
                    continue
                span = _resolve_phase_span(phase, requests, bounds)
                if span is None:
                    continue
                if not rows_printed:
                    target_lv = OVERLOAD_TARGET_LEVELS.get(phase, 1)
                    print(f"  階段: {phase} (目標 >= L{target_lv}, 起於 {span[0]:.1f}s)")
                    rows_printed = True
                rec = measure_offload_reaction(
                    mode, requests, samples, decisions_map.get(mode, []), phase, span[0], span[1]
                )
                req_txt, obs_txt = _fmt_reaction(rec)
                print(f"    {mode:<10} 階段起→首筆雲端={req_txt:<16} 連續越界首觀測→決策={obs_txt}")

    # 過載恢復時間
    has_recovery = any(
        any(r.get("phase") == "recovery" for r in reqs)
        for reqs, _ in data.values()
    )
    if has_recovery:
        print(f"\n[過載恢復時間（視窗/維持時間 = {recovery_window:.1f}s）]")
        for mode, (requests, samples) in data.items():
            span = _resolve_phase_span("recovery", requests, bounds)
            if span is None or not any(r.get("phase") == "recovery" for r in requests):
                continue
            rec = measure_recovery(
                mode,
                requests,
                samples,
                decisions_map.get(mode, []),
                span[0],
                span[1],
                window_s=recovery_window,
                step_s=recovery_step,
            )
            sr_txt, l0_txt = _fmt_recovery(rec)
            print(f"  {mode:<10} 成功率>=90%: {sr_txt:<28} 穩定回到 L0: {l0_txt}")


def plot(folder, data, consistency=None):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("未安裝 matplotlib，略過畫圖")
        return

    timeline = phase_timeline()
    figure, axes = plt.subplots(5, 1, figsize=(11, 13), sharex=True)
    has_missing_p95 = False
    for mode, (requests, samples) in data.items():
        ordered_samples, bins, _, _ = align_requests_to_samples(requests, samples)
        t = [float(s["t"]) for s in ordered_samples]
        stats = [summarize(b) for b in bins]
        p95_vals = [st[2] for st in stats]
        sr_vals = [st[0] if b else math.nan for st, b in zip(stats, bins)]
        fail_local = [sum(1 for r in b if r["route"] == "local" and r["status"] != "ok") for b in bins]
        fail_cloud = [sum(1 for r in b if r["route"] == "cloud" and r["status"] != "ok") for b in bins]

        line, = axes[0].plot(t, p95_vals, label=mode)
        miss_t = [ti for ti, b, val in zip(t, bins, p95_vals) if b and not math.isfinite(val)]
        if miss_t:
            has_missing_p95 = True
            axes[0].scatter(miss_t, [0.0] * len(miss_t), marker="x", s=26, color=line.get_color(), zorder=5)

        axes[1].plot(t, sr_vals, label=mode, color=line.get_color())
        axes[2].plot(t, fail_local, label=f"{mode} (local)", color=line.get_color(), linestyle="-")
        axes[2].plot(t, fail_cloud, label=f"{mode} (cloud)", color=line.get_color(), linestyle="--")
        axes[3].plot(t, [float(s["local_cpu_pct"]) for s in ordered_samples], label=mode, color=line.get_color())
        axes[4].step(t, [int(s["level"]) for s in ordered_samples], where="post", label=mode, color=line.get_color())

    if has_missing_p95:
        axes[0].scatter([], [], marker="x", color="black", label="N/A (0 ok requests)")

    for idx, item in enumerate(timeline):
        for axis in axes:
            if idx % 2 == 0:
                axis.axvspan(item["start"], item["end"], color="#888888", alpha=0.07)
            axis.axvline(item["start"], color="#aaaaaa", linestyle=":", linewidth=0.7, alpha=0.6)
        axes[0].text(
            (item["start"] + item["end"]) / 2,
            0.98,
            item["name"],
            transform=axes[0].get_xaxis_transform(),
            ha="center",
            va="top",
            fontsize=8,
            color="#555555",
        )

    titles = [
        "P95 RTT (ms, successful only; x = missing/0 ok)",
        "Success rate (%)",
        "Actual failed requests per sample (solid=local, dashed=cloud)",
        "Local CPU, simulated (%)",
        "Offload level (0=local, 1=partial, 2=cloud)",
    ]
    for axis, title in zip(axes, titles):
        axis.set_title(title)
        axis.grid(alpha=0.3)
        axis.legend(fontsize=8, ncol=2)
    axes[4].set_xlabel("time (s)")
    if consistency is not None:
        figure.suptitle(consistency["summary"], fontsize=9, y=0.995)
    figure.tight_layout()
    figure.savefig(folder / "compare.png", dpi=110)
    print(f"圖檔：{folder / 'compare.png'}")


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
                if val is None and key in (
                    "recovery_policy", "qos_normal_rtt_ms", "qos_critical_rtt_ms",
                    "rule_cpu_cores", "rule_ram_mb", "rf_cpu_cores", "model_sha256",
                    "overload_floor",
                ) and mode not in ("mapek-qos", "mapek-ml"):
                    continue
                if key == "overload_floor" and mode != "mapek-ml":
                    continue
                if key in ("use_window", "use_hysteresis", "use_dwell") and mode != "mapek":
                    continue
                if key == "model_sha256" and mode != "mapek-ml":
                    continue
                if key not in seen:
                    seen[key] = (val, f"{seed_label}/{mode}")
                elif seen[key][0] != val:
                    warnings.append(
                        f"設定不一致 [{key}]: {seen[key][1]}={seen[key][0]} vs {seed_label}/{mode}={val}"
                    )
    return warnings


def _fmt_agg(values, suffix=""):
    finite = [v for v in values if v is not None and math.isfinite(v)]
    if not finite:
        return "N/A"
    if len(finite) == 1:
        return f"{finite[0]:.2f}{suffix}"
    std = statistics.stdev(finite)
    return f"{mean(finite):.2f}±{std:.2f}{suffix} ({min(finite):.2f}~{max(finite):.2f})"


def summarize_batch(
    folder,
    burst_phases=DEFAULT_BURST_PHASES,
    overload_phases=DEFAULT_OVERLOAD_PHASES,
    recovery_window=5.0,
    recovery_step=0.5,
):
    """彙整多 seed 對照實驗結果並輸出 batch_summary.csv。"""
    seed_dirs = discover_batch_runs(folder)
    if not seed_dirs:
        return None

    seed_results = []
    for label, sdir in seed_dirs:
        res = evaluate_run(
            sdir,
            burst_phases=burst_phases,
            overload_phases=overload_phases,
            recovery_window=recovery_window,
            recovery_step=recovery_step,
        )
        if res is not None:
            seed_results.append((label, res))

    if not seed_results:
        return None

    warnings = check_batch_consistency(seed_results)
    if warnings:
        print("=== 設定一致性警告 ===")
        for w in warnings:
            print("  !", w)

    csv_rows = []
    print(f"\n=== 多種子彙整報告（共 {len(seed_results)} 個 seed）===")
    for label, res in seed_results:
        print(f"\n--- {label} ---")
        for mode, info in res["per_mode"].items():
            ov = info["overall"]
            hi = info["high"]
            cost = info["cost"]
            sr_txt, l0_txt = _fmt_recovery(info["recovery"])
            p95_txt = f"{ov['p95_rtt_ms']:.0f}ms" if math.isfinite(ov["p95_rtt_ms"]) else "N/A"
            burst_parts = []
            for bp in burst_phases:
                bst = res["p95_reductions"].get(bp, {}).get("modes", {}).get(mode)
                if bst and bst["total"] > 0:
                    bp95 = f"{bst['p95_ms']:.0f}ms" if math.isfinite(bst["p95_ms"]) else "N/A"
                    bred = f"{bst['reduction_pct']:+.1f}%" if math.isfinite(bst["reduction_pct"]) else "N/A"
                    burst_parts.append(f"{bp}:P95={bp95}({bred})")
            react_parts = []
            for op in overload_phases:
                if op in info["reactions"]:
                    rq, ob = _fmt_reaction(info["reactions"][op])
                    react_parts.append(f"{op}:{rq}/obs={ob}")
            print(
                f"  {mode:<10} 總成功={ov['success_rate_pct']:.1f}%({ov['ok']}/{ov['total']}) "
                f"高優先={hi['success_rate_pct']:.1f}% P95={p95_txt} "
                f"卸載={cost['offload_pct']:.1f}% 切換={cost['switches']} "
                f"恢復(SR={sr_txt}, L0={l0_txt})"
            )
            if burst_parts:
                print(f"    突發P95: {' | '.join(burst_parts)}")
            if react_parts:
                print(f"    反應時間: {' | '.join(react_parts)}")

            row = {
                "seed_run": label,
                "mode": mode,
                "overall_ok": ov["ok"],
                "overall_total": ov["total"],
                "overall_success_pct": round(ov["success_rate_pct"], 3),
                "high_success_pct": round(hi["success_rate_pct"], 3),
                "overall_p95_ms": round(ov["p95_rtt_ms"], 2) if math.isfinite(ov["p95_rtt_ms"]) else "N/A",
                "offload_pct": round(cost["offload_pct"], 2),
                "switches": cost["switches"],
                "decision_avg_ms": round(cost["decision_avg_ms"], 3) if math.isfinite(cost["decision_avg_ms"]) else "N/A",
                "decision_p95_ms": round(cost["decision_p95_ms"], 3) if math.isfinite(cost["decision_p95_ms"]) else "N/A",
                "rf_inferences": cost["rf_inferences"] if cost["has_rf"] else "",
                "rf_adopted": cost["rf_adopted"] if cost["has_rf"] else "",
                "rf_p95_ms": round(cost["rf_p95_ms"], 3) if (cost["has_rf"] and math.isfinite(cost["rf_p95_ms"])) else ("N/A" if cost["has_rf"] else ""),
                "recovery_sr_s": round(info["recovery"]["sr_recovery_s"], 2) if (info["recovery"] and info["recovery"]["sr_recovered"]) else "未恢復",
                "recovery_l0_s": round(info["recovery"]["l0_recovery_s"], 2) if (info["recovery"] and info["recovery"]["l0_recovered"]) else "未恢復",
            }
            for bp in burst_phases:
                bst = res["p95_reductions"].get(bp, {}).get("modes", {}).get(mode, {})
                row[f"{bp}_ok"] = bst.get("ok", 0)
                row[f"{bp}_p95_ms"] = round(bst["p95_ms"], 2) if math.isfinite(bst.get("p95_ms", math.nan)) else "N/A"
                row[f"{bp}_reduction_pct"] = round(bst["reduction_pct"], 2) if math.isfinite(bst.get("reduction_pct", math.nan)) else "N/A"
            for op in overload_phases:
                rec = info["reactions"].get(op)
                if rec:
                    rq, ob = _fmt_reaction(rec)
                    row[f"{op}_reaction_s"] = round(rec["req_reaction_s"], 3) if rec["req_reaction_s"] is not None else rq
                    row[f"{op}_obs_to_decision_s"] = round(rec["obs_to_decision_s"], 3) if rec["obs_to_decision_s"] is not None else ob
            csv_rows.append(row)

    print("\n=== 跨 seed 統計摘要（平均 ± 標準差）===")
    for mode in MODES:
        m_items = [res["per_mode"][mode] for _, res in seed_results if mode in res["per_mode"]]
        if not m_items:
            continue
        sr_vals = [x["overall"]["success_rate_pct"] for x in m_items]
        hi_vals = [x["high"]["success_rate_pct"] for x in m_items]
        p95_vals = [x["overall"]["p95_rtt_ms"] for x in m_items]
        sw_vals = [float(x["cost"]["switches"]) for x in m_items]
        off_vals = [x["cost"]["offload_pct"] for x in m_items]
        sr_rec_ok = [x["recovery"]["sr_recovery_s"] for x in m_items if x["recovery"] and x["recovery"]["sr_recovered"]]
        l0_rec_ok = [x["recovery"]["l0_recovery_s"] for x in m_items if x["recovery"] and x["recovery"]["l0_recovered"]]
        print(
            f"  {mode:<10} (n={len(m_items)}) 總成功={_fmt_agg(sr_vals, '%')} "
            f"高優先={_fmt_agg(hi_vals, '%')} 整體P95={_fmt_agg(p95_vals, 'ms')} "
            f"卸載={_fmt_agg(off_vals, '%')} 切換={_fmt_agg(sw_vals)}"
        )
        print(
            f"    恢復統計: SR達90%={len(sr_rec_ok)}/{len(m_items)} ({_fmt_agg(sr_rec_ok, 's')}) | "
            f"回L0={len(l0_rec_ok)}/{len(m_items)} ({_fmt_agg(l0_rec_ok, 's')})"
        )
        for bp in burst_phases:
            red_vals = [
                res["p95_reductions"][bp]["modes"][mode]["reduction_pct"]
                for _, res in seed_results
                if mode in res["per_mode"] and bp in res["p95_reductions"]
            ]
            if any(math.isfinite(v) for v in red_vals):
                print(f"    {bp} P95 降幅(對baseline): {_fmt_agg(red_vals, '%')}")

    # ML 與規則組差異（若有同 seed 配對）
    paired = [
        (label, res["per_mode"]["mapek-qos"], res["per_mode"]["mapek-ml"], res)
        for label, res in seed_results
        if "mapek-qos" in res["per_mode"] and "mapek-ml" in res["per_mode"]
    ]
    if paired:
        sr_diff = [ml["overall"]["success_rate_pct"] - qos["overall"]["success_rate_pct"] for _, qos, ml, _ in paired]
        off_diff = [ml["cost"]["offload_pct"] - qos["cost"]["offload_pct"] for _, qos, ml, _ in paired]
        print(
            f"\n[mapek-ml vs mapek-qos 配對差異 (n={len(paired)})] "
            f"總成功率差={_fmt_agg(sr_diff, '%')}｜卸載比例差={_fmt_agg(off_diff, '%')}"
        )

    if csv_rows:
        out_csv = folder / "batch_summary.csv"
        fieldnames = list(csv_rows[0].keys())
        for r in csv_rows[1:]:
            for k in r.keys():
                if k not in fieldnames:
                    fieldnames.append(k)
        with out_csv.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(csv_rows)
        print(f"\n多種子彙整 CSV：{out_csv}")
    return seed_results


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="單一實驗目錄或多種子批次目錄")
    parser.add_argument("--burst-phase", nargs="+", default=list(DEFAULT_BURST_PHASES),
                        help="計算 P95 降幅的突發階段（預設：peak alarm_storm）")
    parser.add_argument("--overload-phase", nargs="+", default=list(DEFAULT_OVERLOAD_PHASES),
                        help="計算卸載反應時間的持續過載階段（預設：peak alarm_storm）")
    parser.add_argument("--recovery-window", type=float, default=5.0,
                        help="恢復判定所需完整視窗 / 連續維持 L0 秒數（預設：5.0）")
    parser.add_argument("--recovery-step", type=float, default=0.5,
                        help="成功率恢復滑動視窗步長秒數（預設：0.5）")
    parser.add_argument("--batch", action="store_true", help="以多種子批次目錄模式彙整")
    return parser.parse_args(argv)


def main():
    args = parse_args(sys.argv[1:])
    folder = args.folder
    if not folder.exists():
        sys.exit(f"找不到目錄：{folder}")

    has_direct = any((folder / m / "requests.csv").is_file() for m in MODES)
    if args.batch or (not has_direct and discover_batch_runs(folder)):
        res = summarize_batch(
            folder,
            burst_phases=args.burst_phase,
            overload_phases=args.overload_phase,
            recovery_window=args.recovery_window,
            recovery_step=args.recovery_step,
        )
        if not res:
            sys.exit("找不到任何結果")
        return

    evaluated = evaluate_run(
        folder,
        burst_phases=args.burst_phase,
        overload_phases=args.overload_phase,
        recovery_window=args.recovery_window,
        recovery_step=args.recovery_step,
    )
    if not evaluated:
        sys.exit("找不到任何結果")

    mode_dirs = {m: folder / m for m in evaluated["data"]}
    consistency = verify_mode_consistency(mode_dirs, evaluated["data"])
    if consistency["warnings"]:
        print("\n[設定一致性警告]")
        for w in consistency["warnings"]:
            print("  !", w)
    else:
        print(f"\n[CSV / 設定抽查] {consistency['summary']}")

    print_table(
        evaluated["data"],
        decisions_map=evaluated["decisions"],
        burst_phases=args.burst_phase,
        overload_phases=args.overload_phase,
        recovery_window=args.recovery_window,
        recovery_step=args.recovery_step,
    )
    plot(folder, evaluated["data"], consistency=consistency)


if __name__ == "__main__":
    main()

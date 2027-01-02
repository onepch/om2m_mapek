"""Aggregate experiments across seeds and format shared report fields."""
import csv
import math
import statistics

from .metrics import (
    DEFAULT_BURST_PHASES,
    DEFAULT_OVERLOAD_PHASES,
    MODES,
    check_batch_consistency,
    discover_batch_runs,
    evaluate_run,
    mean,
)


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

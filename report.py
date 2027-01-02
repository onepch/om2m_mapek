"""彙整指標、驗收統計並畫圖。用法：python3 report.py results/sim_seed1 [--batch]"""
import argparse
import math
import sys
from pathlib import Path

# Preserve existing imports from report while keeping calculation code separate.
from reporting.batch import _fmt_agg, _fmt_reaction, _fmt_recovery, summarize_batch
from reporting.metrics import (
    CONSISTENCY_KEYS,
    DEFAULT_BURST_PHASES,
    DEFAULT_OVERLOAD_PHASES,
    MODES,
    OVERLOAD_TARGET_LEVELS,
    QOS_MODES,
    _applies_to_mode,
    _initial_level_before,
    _resolve_phase_span,
    align_requests_to_samples,
    check_batch_consistency,
    discover_batch_runs,
    evaluate_run,
    load_decisions,
    load_run_config,
    mean,
    measure_control_cost,
    measure_offload_reaction,
    measure_p95_reduction,
    measure_recovery,
    p95,
    phase_at,
    phase_bounds,
    phase_timeline,
    read,
    summarize,
    summarize_counts,
    verify_mode_consistency,
)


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

"""Diagnose HTTP bottlenecks (01) and RF feature/decision behavior (02)."""
import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import json
from pathlib import Path

from core.feature_adapter import RF_FEATURES, build_features, prepare_metrics
from reporting.metrics import MODES


def _read_csv(path):
    if not path.is_file():
        return []
    with path.open(encoding="utf-8") as file:
        return list(csv.DictReader(file))


def _p95(values):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[int(0.95 * (len(ordered) - 1))]


def _mean(values):
    return sum(values) / len(values) if values else None


def _fmt_ms(values):
    if not values:
        return "N/A"
    return f"avg={sum(values)/len(values):.1f}ms p95={_p95(values):.1f}ms"


def _classify_request(row):
    status = row.get("status", "")
    reason = row.get("detail_reason", "")
    if status == "ok":
        return "ok"
    if reason == "pool_queue_timeout":
        return "pool_queue_timeout"
    if reason in ("http_deadline_timeout", "socket_timeout"):
        return "http_deadline_timeout"
    if status == "rejected" or reason == "capacity_rejected":
        return "capacity_rejected"
    if status == "error" or reason.startswith("http_") or reason in ("url_error", "os_error"):
        return "http_error"
    if status == "timeout":
        return "other_timeout"
    return "other"


def summarize_http(run_dir):
    """Summarize MN/IN HTTP queue time, HTTP duration, status codes, and reasons."""
    requests = _read_csv(run_dir / "requests.csv")
    if not requests:
        return {"total": 0, "groups": [], "timeline": {}, "phases": [], "has_trace": False}

    has_trace = any(
        r.get("queue_ms") not in (None, "") or bool(r.get("detail_reason"))
        for r in requests
    )
    groups = []
    phases = list(dict.fromkeys(r["phase"] for r in requests))
    phase_spans = []
    for phase in phases:
        p_rows = [r for r in requests if r["phase"] == phase]
        ts = [float(r["t"]) for r in p_rows]
        phase_spans.append({"name": phase, "start": min(ts), "end": max(ts)})

        for route in ("local", "cloud"):
            rows = [r for r in p_rows if r["route"] == route]
            if not rows:
                continue
            status_counts = Counter(r["status"] for r in rows)
            raw_counts = Counter(r.get("raw_status", "") for r in rows if r.get("raw_status"))
            reason_counts = Counter(r.get("detail_reason", "") for r in rows if r.get("detail_reason"))
            bucket_counts = Counter(_classify_request(r) for r in rows)
            http_codes = Counter(r.get("http_status", "") for r in rows if r.get("http_status"))
            queue_vals = [float(r["queue_ms"]) for r in rows if r.get("queue_ms")]
            http_vals = [float(r["http_ms"]) for r in rows if r.get("http_ms")]
            rtt_ok = [float(r["rtt_ms"]) for r in rows if r["status"] == "ok" and r.get("rtt_ms")]
            groups.append({
                "phase": phase,
                "route": route,
                "total": len(rows),
                "ok_pct": 100.0 * status_counts.get("ok", 0) / len(rows),
                "statuses": dict(status_counts),
                "raw_statuses": dict(raw_counts),
                "reasons": dict(reason_counts),
                "buckets": dict(bucket_counts),
                "http_codes": dict(http_codes),
                "queue_vals": queue_vals,
                "http_vals": http_vals,
                "rtt_ok": rtt_ok,
                "queue_avg": _mean(queue_vals),
                "queue_p95": _p95(queue_vals),
                "http_avg": _mean(http_vals),
                "http_p95": _p95(http_vals),
                "rtt_avg": _mean(rtt_ok),
                "rtt_p95": _p95(rtt_ok),
            })

    timeline = {}
    for route in ("local", "cloud"):
        buckets = {}
        for row in requests:
            if row["route"] != route:
                continue
            sec = int(float(row["t"]))
            buckets.setdefault(sec, []).append(row)
        series = []
        for sec in sorted(buckets):
            rows = buckets[sec]
            cls = Counter(_classify_request(r) for r in rows)
            q_vals = [float(r["queue_ms"]) for r in rows if r.get("queue_ms")]
            h_vals = [float(r["http_ms"]) for r in rows if r.get("http_ms")]
            r_vals = [float(r["rtt_ms"]) for r in rows if r.get("rtt_ms")]
            series.append({
                "sec": sec,
                "total": len(rows),
                "ok": cls.get("ok", 0),
                "fail": len(rows) - cls.get("ok", 0),
                "pool_queue_timeout": cls.get("pool_queue_timeout", 0),
                "http_deadline_timeout": cls.get("http_deadline_timeout", 0),
                "http_error": cls.get("http_error", 0),
                "capacity_rejected": cls.get("capacity_rejected", 0),
                "queue_avg": _mean(q_vals),
                "http_avg": _mean(h_vals),
                "rtt_avg": _mean(r_vals),
            })
        timeline[route] = series

    return {
        "total": len(requests),
        "has_trace": has_trace,
        "phases": phase_spans,
        "groups": groups,
        "timeline": timeline,
    }


def _inspect_tree_bounds(model, records):
    """Inspect RF tree split thresholds vs observed features to detect OOD / time leakage."""
    inner_model = getattr(model, "model", None)
    estimators = getattr(inner_model, "estimators_", None)
    if inner_model is None or not estimators:
        return [], {}

    importances = list(getattr(inner_model, "feature_importances_", [0.0] * len(RF_FEATURES)))
    splits_by_idx = {i: [] for i in range(len(RF_FEATURES))}
    for est in estimators:
        tree = getattr(est, "tree_", None)
        if tree is None:
            continue
        feats = tree.feature
        thresh = tree.threshold
        for node_i in range(tree.node_count):
            f_idx = int(feats[node_i])
            if 0 <= f_idx < len(RF_FEATURES):
                splits_by_idx[f_idx].append(float(thresh[node_i]))

    feat_rows = [r["features"] for r in records if r.get("features") is not None]
    bounds = []
    ood_summary = {}
    for idx, name in enumerate(RF_FEATURES):
        vals = splits_by_idx[idx]
        min_s = min(vals) if vals else None
        max_s = max(vals) if vals else None
        obs = [float(fr[name]) for fr in feat_rows if fr.get(name) is not None]
        obs_min = min(obs) if obs else None
        obs_max = max(obs) if obs else None
        below = sum(1 for v in obs if min_s is not None and v < min_s)
        above = sum(1 for v in obs if max_s is not None and v > max_s)
        entry = {
            "feature": name,
            "importance": float(importances[idx]) if idx < len(importances) else 0.0,
            "splits": len(vals),
            "min_split": min_s,
            "max_split": max_s,
            "obs_total": len(obs),
            "obs_min": obs_min,
            "obs_max": obs_max,
            "below_min": below,
            "above_max": above,
        }
        if name == "timestamp" and min_s is not None and max_s is not None:
            try:
                t0 = datetime.fromtimestamp(min_s, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
                t1 = datetime.fromtimestamp(max_s, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
                entry["utc_span"] = f"{t0} ~ {t1} ({max_s - min_s:.0f}s)"
            except (OverflowError, OSError, ValueError):
                pass
        bounds.append(entry)
        if obs and (below or above):
            ood_summary[name] = {
                "below_min": below,
                "above_max": above,
                "total": len(obs),
                "min_split": min_s,
                "max_split": max_s,
            }
    bounds.sort(key=lambda item: -item["importance"])
    return bounds, ood_summary


def inspect_rf_decisions(run_dir, model=None):
    """Match triggered decisions with reconstructed 12-feature RF inputs."""
    cfg_path = run_dir / "run_config.json"
    config = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    samples = {row["t"]: row for row in _read_csv(run_dir / "samples.csv")}
    dec_path = run_dir / "rf_decisions.csv"
    if not dec_path.is_file():
        dec_path = run_dir / "control_decisions.csv"
    decisions = _read_csv(dec_path)

    cores = config.get("rf_cpu_cores")
    ram_mb = config.get("mn_ram_mb")
    records = []
    polls = []
    sens_keys = ("sym0", "sym1", "sym2", "rel_ts", "score0", "score05", "score1")
    flip_counts = {k: 0 for k in sens_keys}
    sens_total = 0
    recorded_compared = 0
    recorded_mismatches = 0
    for row in decisions:
        polls.append({
            "t": float(row["t"]),
            "level": int(row["level"]),
            "rule_class": int(row["rule_class"]) if row.get("rule_class") not in (None, "") else None,
            "rf_prediction": int(row["rf_prediction"]) if row.get("rf_prediction") not in (None, "") else None,
            "planned_level": int(row["planned_level"]) if row.get("planned_level") not in (None, "") else None,
            "decision_source": row.get("decision_source", ""),
            "status": row.get("status", ""),
            "reason": row.get("reason", ""),
        })
        if row.get("decision_source") == "hold" and row.get("status") == "not_triggered":
            continue
        sample = samples.get(row["t"])
        features = None
        if sample and cores and ram_mb and row.get("symptom_encoded") != "" and row.get("performance_score") != "":
            metrics = prepare_metrics(sample, cores, ram_mb)
            features = build_features(
                metrics,
                int(row["symptom_encoded"]),
                float(row["performance_score"]),
            )
        sensitivity = None
        if features is not None and model is not None:
            reconstructed_pred = model.predict(features)["prediction"]
            if row.get("rf_prediction") not in (None, ""):
                recorded_compared += 1
                if int(row["rf_prediction"]) != reconstructed_pred:
                    recorded_mismatches += 1
            sensitivity = {
                f"sym{sym}": model.predict(dict(features, symptom_encoded=sym))["prediction"]
                for sym in (0, 1, 2)
            }
            sensitivity["rel_ts"] = model.predict(dict(features, timestamp=float(row["t"])))["prediction"]
            sensitivity["score0"] = model.predict(dict(features, performance_score=0.0))["prediction"]
            sensitivity["score05"] = model.predict(dict(features, performance_score=0.5))["prediction"]
            sensitivity["score1"] = model.predict(dict(features, performance_score=1.0))["prediction"]
            sens_total += 1
            for k in sens_keys:
                if sensitivity[k] != reconstructed_pred:
                    flip_counts[k] += 1
        records.append({
            "t": row["t"],
            "previous_level": row["previous_level"],
            "rule_class": row["rule_class"],
            "rf_prediction": row["rf_prediction"],
            "planned_level": row["planned_level"],
            "level": row["level"],
            "decision_source": row["decision_source"],
            "status": row["status"],
            "reason": row["reason"],
            "cloud_probe_status": row["cloud_probe_status"],
            "sample": sample,
            "features": features,
            "sensitivity": sensitivity,
        })

    flip_summary = {}
    if sens_total > 0:
        flip_summary = {
            k: {
                "flips": flip_counts[k],
                "total": sens_total,
                "pct": round(100.0 * flip_counts[k] / sens_total, 1),
            }
            for k in sens_keys
        }

    feature_importances = []
    inner_model = getattr(model, "model", None)
    if inner_model is not None and hasattr(inner_model, "feature_importances_"):
        feature_importances = sorted(
            [
                {"feature": name, "importance": float(imp)}
                for name, imp in zip(RF_FEATURES, inner_model.feature_importances_)
            ],
            key=lambda item: -item["importance"],
        )
    tree_feature_bounds, ood_summary = _inspect_tree_bounds(model, records)

    return {
        "config": config,
        "total_polls": len(decisions),
        "status_counts": dict(Counter(r["status"] for r in decisions)),
        "source_counts": dict(Counter(r["decision_source"] for r in decisions)),
        "rf_pred_counts": dict(Counter(
            r["rf_prediction"] for r in decisions if r.get("rf_prediction") != ""
        )),
        "polls": polls,
        "records": records,
        "flip_summary": flip_summary,
        "recorded_mismatch": {
            "mismatches": recorded_mismatches,
            "compared": recorded_compared,
        },
        "feature_importances": feature_importances,
        "tree_feature_bounds": tree_feature_bounds,
        "ood_summary": ood_summary,
    }


def _http_verdicts(http_summary):
    groups = http_summary["groups"]
    if not groups:
        return ["無請求資料"]
    verdicts = []
    has_trace = http_summary.get("has_trace", False)
    for route, label in (("local", "MN (local)"), ("cloud", "IN (cloud)")):
        sub = [g for g in groups if g["route"] == route]
        if not sub:
            continue
        total = sum(g["total"] for g in sub)
        ok = sum(g["statuses"].get("ok", 0) for g in sub)
        http_err = sum(g["buckets"].get("http_error", 0) for g in sub)
        if has_trace:
            pool_q = sum(g["buckets"].get("pool_queue_timeout", 0) for g in sub)
            http_dl = sum(g["buckets"].get("http_deadline_timeout", 0) for g in sub)
            verdicts.append(
                f"{label}: 成功 {ok}/{total} ({100*ok/total:.1f}%)"
                f"｜pool排隊逾時 {pool_q}｜CSE處理逾時 {http_dl}｜HTTP錯誤 {http_err}"
            )
        else:
            timeouts = sum(g["statuses"].get("timeout", 0) for g in sub)
            verdicts.append(
                f"{label}: 成功 {ok}/{total} ({100*ok/total:.1f}%)"
                f"｜逾時 {timeouts}（舊版CSV無細項拆解）｜HTTP錯誤 {http_err}"
            )
    return verdicts


def _rf_verdicts(rf_report):
    if not rf_report["total_polls"]:
        return ["無 QoS / ML 決策紀錄（非 mapek-qos / mapek-ml 模式）"]
    rf_ok = rf_report["status_counts"].get("ok", 0)
    rf_skip = rf_report["status_counts"].get("skipped", 0)
    preds = rf_report["rf_pred_counts"]
    srcs = rf_report["source_counts"]
    if not rf_ok and not rf_skip:
        return [f"規則控制模式（未啟用 RF），決策來源：{srcs}"]
    verdicts = [
        f"RF 有效推論 {rf_ok} 次、跳過 {rf_skip} 次，預測分布：{preds}",
        f"決策來源分布：{srcs}",
    ]
    flips = rf_report.get("flip_summary") or {}
    if flips:
        parts = ", ".join(
            f"{k}={v['flips']}/{v['total']} ({v['pct']:.1f}%)"
            for k, v in flips.items()
        )
        verdicts.append(f"敏感度翻轉率 (基準=model.predict)：{parts}")
    mismatch = rf_report.get("recorded_mismatch") or {}
    if mismatch.get("compared", 0) > 0:
        verdicts.append(
            f"重建預測與紀錄 rf_prediction 不一致：{mismatch['mismatches']}/{mismatch['compared']} 筆"
        )
    imps = rf_report.get("feature_importances") or []
    if imps:
        top3 = ", ".join(f"{item['feature']}={item['importance']:.3f}" for item in imps[:3])
        verdicts.append(f"RF 前三大特徵重要度：{top3}")
    ood = rf_report.get("ood_summary") or {}
    if ood:
        bounds_map = {b["feature"]: b for b in rf_report.get("tree_feature_bounds", [])}
        ood_parts = []
        for fname, info in ood.items():
            detail = []
            if info["below_min"]:
                detail.append(f"{info['below_min']}/{info['total']} 低於下限 {info['min_split']:.4g}")
            if info["above_max"]:
                detail.append(f"{info['above_max']}/{info['total']} 高於上限 {info['max_split']:.4g}")
            span = bounds_map.get(fname, {}).get("utc_span")
            if span:
                detail.append(f"訓練時間窗 {span}")
            ood_parts.append(f"{fname} ({'、'.join(detail)})")
        verdicts.append("模型分佈外特徵 (OOD)：" + "；".join(ood_parts))
    return verdicts


def _print_http_report(summary):
    print(f"=== HTTP Diagnostics (total requests: {summary['total']}) ===")
    for item in summary["groups"]:
        print(
            f"  {item['phase']:<12} {item['route']:<5} n={item['total']:>4} "
            f"ok={item['ok_pct']:>5.1f}% status={item['statuses']}"
        )
        if item["reasons"]:
            print(f"    reasons={item['reasons']} http_codes={item['http_codes']}")
        if item["queue_vals"] or item["http_vals"]:
            print(
                f"    queue=({_fmt_ms(item['queue_vals'])}) "
                f"http=({_fmt_ms(item['http_vals'])}) "
                f"ok_rtt=({_fmt_ms(item['rtt_ok'])})"
            )
    for line in _http_verdicts(summary):
        print("  [Verdict]", line)


def _print_rf_report(report):
    print(f"\n=== RF & Control Decisions (polls: {report['total_polls']}) ===")
    print("  status:", report["status_counts"])
    print("  decision_source:", report["source_counts"])
    print("  rf_prediction:", report["rf_pred_counts"])

    for rec in report["records"]:
        print(
            f"  t={rec['t']:>6} {rec['previous_level']}->{rec['level']} "
            f"rule={rec['rule_class']} rf={rec['rf_prediction'] or '-':<2} "
            f"planned={rec['planned_level']} src={rec['decision_source']} "
            f"status={rec['status']} reason={rec['reason'] or '-'} "
            f"cloud={rec['cloud_probe_status'] or '-'}"
        )
        if rec["features"] is not None:
            f = rec["features"]
            print(
                "    features: "
                f"ts={f['timestamp']:.1f} rtt={f['rtt']:.3f}s lat={f['latency']:.1f}ms "
                f"cpu={f['cpu']:.2f}% ram={f['ram']:.2f}% sr={f['success rate']:.1f}% "
                f"thr={f['throughput']:.2f} sym={f['symptom_encoded']} "
                f"score={f['performance_score']}"
            )
            if rec["sensitivity"] is not None:
                parts = " ".join(f"{k}->{v}" for k, v in rec["sensitivity"].items())
                print("    sensitivity:", parts)
    for line in _rf_verdicts(report):
        print("  [Verdict]", line)
    if report.get("flip_summary"):
        print("  flip_summary:", report["flip_summary"])
    if report.get("feature_importances"):
        imp_str = ", ".join(
            f"{item['feature']}={item['importance']:.4f}"
            for item in report["feature_importances"]
        )
        print("  feature_importances:", imp_str)
    if report.get("tree_feature_bounds"):
        print("  tree_feature_bounds vs observed:")
        for b in report["tree_feature_bounds"]:
            if not b["splits"]:
                continue
            obs_txt = f"[{b['obs_min']:.4g}, {b['obs_max']:.4g}]" if b["obs_total"] else "-"
            extra = f" ({b['utc_span']})" if b.get("utc_span") else ""
            print(
                f"    {b['feature']:<28} imp={b['importance']:.3f} "
                f"splits=[{b['min_split']:.4g}, {b['max_split']:.4g}]{extra} "
                f"obs={obs_txt} below={b['below_min']} above={b['above_max']}"
            )


HTML_PAGE = (
    Path(__file__).resolve().parent
    / "templates" / "diagnostics.html"
).read_text(encoding="utf-8")


def build_diagnostics_payload(run_dir, label=None, model=None):
    http_summary = summarize_http(run_dir)
    rf_report = inspect_rf_decisions(run_dir, model=model)
    return {
        "label": label or run_dir.name,
        "path": str(run_dir),
        "http": http_summary,
        "rf": rf_report,
        "http_verdicts": _http_verdicts(http_summary),
        "rf_verdicts": _rf_verdicts(rf_report),
    }, http_summary, rf_report


def write_diagnostics_html(payloads, out_path):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        HTML_PAGE.replace("__RUNS__", json.dumps(payloads, ensure_ascii=False)),
        encoding="utf-8",
    )
    return out_path


def _discover_run_dirs(target):
    if (target / "requests.csv").is_file():
        return [(target.name, target)]
    found = []
    for mode in MODES:
        sub = target / mode
        if (sub / "requests.csv").is_file():
            found.append((mode, sub))
    if found:
        return found
    for req_file in sorted(target.glob("*/*/requests.csv")):
        if req_file.parent.name in MODES:
            found.append((f"{req_file.parent.parent.name}/{req_file.parent.name}", req_file.parent))
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dirs", nargs="+", type=Path, help="Mode directory or parent result directory")
    parser.add_argument("--model", type=Path, help="Optional joblib RF model for sensitivity checks")
    parser.add_argument("--trust-model", action="store_true", help="Confirm trusted model source")
    parser.add_argument("--html", type=Path, default=None, help="Output path for visual diagnostics HTML")
    parser.add_argument("--no-html", action="store_true", help="Skip generating diagnostics.html")
    args = parser.parse_args()

    targets = []
    for raw in args.run_dirs:
        if not raw.exists():
            parser.error(f"Directory not found: {raw}")
        discovered = _discover_run_dirs(raw)
        if not discovered:
            parser.error(f"No requests.csv found under: {raw}")
        targets.extend(discovered)

    model = None
    if args.model:
        from core.author_rf import AuthorRF
        model = AuthorRF(args.model, trust_model=args.trust_model)

    payloads = []
    for label, run_dir in targets:
        if len(targets) > 1:
            print(f"\n==================== {label} ({run_dir}) ====================")
        payload, http_summary, rf_report = build_diagnostics_payload(run_dir, label=label, model=model)
        _print_http_report(http_summary)
        _print_rf_report(rf_report)
        payloads.append(payload)

    if not args.no_html:
        out_html = args.html or (args.run_dirs[0] / "diagnostics.html")
        write_diagnostics_html(payloads, out_html)
        print(f"\n視覺化診斷報告已產生：{out_html}")


if __name__ == "__main__":
    main()

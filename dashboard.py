"""把實驗結果做成可播放的網頁。用法：python3 dashboard.py results/sim_seed1 或 results/auto"""
import argparse
import json
import math
import os
import re
import sys
from pathlib import Path

from core import config as C
from reporting.metrics import (
    MODES,
    align_requests_to_samples,
    p95,
    phase_at,
    phase_timeline,
    read,
    verify_mode_consistency,
)


def load(folder):
    """依監控時間戳對齊請求，輸出模擬 CPU、本地/雲端失敗筆數與缺值標記。"""
    samples = read(folder / "samples.csv")
    requests = read(folder / "requests.csv")
    timeline = phase_timeline()
    ordered_samples, bins, intervals, _ = align_requests_to_samples(requests, samples)

    out = []
    for s, rows, dt in zip(ordered_samples, bins, intervals):
        t_val = float(s["t"])
        count = [
            sum(r["route"] == route and r["priority"] == pr for r in rows) / dt
            for route in ("local", "cloud") for pr in ("low", "high")
        ]
        local_rows = [r for r in rows if r["route"] == "local"]
        cloud_rows = [r for r in rows if r["route"] == "cloud"]
        fl = sum(1 for r in local_rows if r["status"] != "ok")
        fc = sum(1 for r in cloud_rows if r["status"] != "ok")
        ok = [float(r["rtt_ms"]) for r in rows if r["status"] == "ok"]
        p95_val = p95(ok)
        real_cpu = s.get("mn_real_cpu_pct")
        out.append({
            "t": t_val,
            "lv": int(s["level"]),
            "n": count,
            "nl": len(local_rows),
            "nc": len(cloud_rows),
            "fl": fl,
            "fc": fc,
            "fail": (len(rows) - len(ok)) / len(rows) if rows else 0,
            "p95": round(p95_val, 2) if math.isfinite(p95_val) else None,
            "q": int(s["local_queue"]),
            "cl": float(s["local_cpu_pct"]),
            "cc": float(s["cloud_cpu_pct"]),
            "rc": float(real_cpu) if real_cpu not in (None, "") else None,
            "ph": rows[0]["phase"] if rows else phase_at(t_val, timeline),
        })
    return out


PAGE = (
    Path(__file__).resolve().parent
    / "templates" / "dashboard.html"
).read_text(encoding="utf-8")


def _run_identity(mode_dir, root):
    """Identify the backend/seed group of a mode directory to avoid mixing runs."""
    cur = mode_dir.parent
    while True:
        match = re.fullmatch(r"(?:om2m|sim)_seed(\d+)(?:_.+)?", cur.name)
        if match:
            return cur.name, int(match.group(1))
        match = re.search(r"(?:^|[-_])seed(\d+)$", cur.name)
        if match:
            return f"seed{match.group(1)}", int(match.group(1))
        if cur == root or cur.parent == cur:
            return None, None
        cur = cur.parent


def _discover_modes(folder, seed=None):
    """Find mode directories from either a single run folder or a run_cse.py parent folder."""
    if folder.name in MODES and (folder / "samples.csv").is_file():
        return [(folder.name, folder)]

    direct = [(m, folder / m) for m in MODES if (folder / m / "samples.csv").is_file()]
    if direct:
        return direct

    candidates = []
    for sample_file in sorted(folder.glob("*/*/samples.csv")) + sorted(folder.glob("*/*/*/samples.csv")):
        mode_dir = sample_file.parent
        if mode_dir.name not in MODES:
            continue
        group_key, found_seed = _run_identity(mode_dir, folder)
        if seed is not None and found_seed != seed:
            continue
        candidates.append((mode_dir.relative_to(folder).as_posix(), group_key, mode_dir))

    if not candidates:
        return []

    candidates.sort(key=lambda item: item[0])
    target_group = candidates[-1][1]
    if target_group is not None:
        candidates = [item for item in candidates if item[1] == target_group]

    chosen = {}
    for _, _, mode_dir in candidates:
        chosen[mode_dir.name] = mode_dir
    return [(m, chosen[m]) for m in MODES if m in chosen]


def _default_output(folders):
    if len(folders) == 1:
        return folders[0] / "dashboard.html"
    common = Path(os.path.commonpath([str(f.resolve()) for f in folders]))
    return (common if common.is_dir() else common.parent) / "dashboard.html"


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", nargs="+", help="結果資料夾（支援單一實驗或 results/auto，或多個資料夾）")
    parser.add_argument("-o", "--out", type=Path, default=None, help="輸出的 HTML 路徑")
    parser.add_argument("--seed", type=int, default=None, help="自動彙整 results/auto 時只選指定 seed")
    args = parser.parse_args(argv)

    # 相容舊用法：python3 dashboard.py <folder> <out.html>
    if (args.out is None and len(args.folders) == 2
            and args.folders[1].lower().endswith((".html", ".htm"))
            and not Path(args.folders[1]).is_dir()):
        args.out = Path(args.folders.pop())

    args.folders = [Path(p) for p in args.folders]
    return args


def _rtt_max(mode_dirs):
    timeouts = []
    for folder in mode_dirs.values():
        cfg = folder / "run_config.json"
        if cfg.is_file():
            val = json.loads(cfg.read_text(encoding="utf-8")).get("request_timeout_s")
            if isinstance(val, (int, float)) and val > 0:
                timeouts.append(round(val * 1000))
    return max(timeouts) if timeouts else 5000


def main():
    args = parse_args(sys.argv[1:])
    mode_dirs = {}
    for folder in args.folders:
        if not folder.exists():
            sys.exit(f"找不到資料夾：{folder}")
        for mode, path in _discover_modes(folder, seed=args.seed):
            mode_dirs[mode] = path

    data = {m: load(mode_dirs[m]) for m in MODES if m in mode_dirs}
    if not data:
        sys.exit("找不到任何結果")
    consistency = verify_mode_consistency(mode_dirs)
    for mode in data:
        print(f"載入 {mode:<10} ← {mode_dirs[mode]}")
    if consistency["warnings"]:
        for warn in consistency["warnings"]:
            print(f"[設定抽查警告] {warn}")
    else:
        print(f"[CSV / 設定抽查] {consistency['summary']}")

    out = args.out if args.out is not None else _default_output(args.folders)
    out.parent.mkdir(parents=True, exist_ok=True)
    capacity = round(C.LOCAL_WORKERS / C.SERVICE_TIME)
    rtt_max = _rtt_max(mode_dirs)
    page = (
        PAGE.replace("__DATA__", json.dumps(data, allow_nan=False))
        .replace("__CAP__", str(capacity))
        .replace("__STEP__", str(C.SAMPLE_INTERVAL))
        .replace("__RTT_MAX__", str(rtt_max))
        .replace("__PHASES__", json.dumps(phase_timeline(), ensure_ascii=False))
        .replace("__CFG_CHECK__", json.dumps({
            "ok": consistency["ok"],
            "summary": consistency["summary"],
            "warnings": consistency["warnings"],
        }, ensure_ascii=False))
    )
    out.write_text(page, encoding="utf-8")
    print(f"已產生：{out}")


if __name__ == "__main__":
    main()

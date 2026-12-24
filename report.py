"""彙整指標並畫圖。用法：python3 report.py results/sim_seed1"""
import csv
import math
import sys
from pathlib import Path

MODES = ["baseline", "naive", "mapek", "mapek-qos", "mapek-ml"]


def read(path):
    with open(path, encoding="utf-8") as file:
        return list(csv.DictReader(file))


def p95(values):
    values = sorted(values)
    return values[int(0.95 * (len(values) - 1))] if values else math.nan


def mean(values):
    return sum(values) / len(values) if values else 0.0


def summarize(rows):
    """成功率含逾時與拒絕；RTT 只算成功者，所以一定要兩者一起看。"""
    ok = [float(r["rtt_ms"]) for r in rows if r["status"] == "ok"]
    success = 100 * len(ok) / len(rows) if rows else 0.0
    return success, mean(ok) if ok else math.nan, p95(ok)


def print_table(data):
    print(f"{'模式':<10}{'範圍':<13}{'成功率%':>9}{'平均RTT':>10}{'P95 RTT':>10}")
    for mode, (requests, samples) in data.items():
        phases = list(dict.fromkeys(r["phase"] for r in requests))
        groups = [("全部", requests)]
        groups += [(p, [r for r in requests if r["priority"] == p]) for p in ("high", "low")]
        groups += [(p, [r for r in requests if r["phase"] == p]) for p in phases]
        for name, rows in groups:
            success, average, tail = summarize(rows)
            avg_text = f"{average:.0f}" if math.isfinite(average) else "N/A"
            tail_text = f"{tail:.0f}" if math.isfinite(tail) else "N/A"
            print(f"{mode:<10}{name:<13}{success:>9.1f}"
                  f"{avg_text:>10}{tail_text:>10}")
        levels = [s["level"] for s in samples]
        switches = sum(a != b for a, b in zip(levels, levels[1:]))
        offload = 100 * mean([r["route"] == "cloud" for r in requests])
        print(f"  本地模擬CPU {mean([float(s['local_cpu_pct']) for s in samples]):.1f}%"
              f"｜雲端模擬CPU {mean([float(s['cloud_cpu_pct']) for s in samples]):.1f}%"
              f"｜卸載比例 {offload:.1f}%｜切換 {switches} 次")
        real = [float(s["mn_real_cpu_pct"]) for s in samples if s["mn_real_cpu_pct"]]
        if real:
            print(f"  MN 行程真實 CPU 平均 {mean(real):.1f}%（100% = 一顆核心）")


def plot(folder, data):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("未安裝 matplotlib，略過畫圖")
        return
    figure, axes = plt.subplots(4, 1, figsize=(11, 11), sharex=True)
    for mode, (requests, samples) in data.items():
        t = [float(s["t"]) for s in samples]
        buckets = {}
        for r in requests:  # 依送出時間分成每秒一格
            buckets.setdefault(int(float(r["t"])), []).append(r)
        seconds = sorted(buckets)
        stats = [summarize(buckets[s]) for s in seconds]
        axes[0].plot(seconds, [s[2] for s in stats], label=mode)
        axes[1].plot(seconds, [s[0] for s in stats], label=mode)
        axes[2].plot(t, [float(s["local_cpu_pct"]) for s in samples], label=mode)
        axes[3].step(t, [int(s["level"]) for s in samples], where="post", label=mode)
    titles = ["P95 RTT (ms, successful only)", "Success rate (%)",
              "Local CPU, simulated (%)", "Offload level"]
    for axis, title in zip(axes, titles):
        axis.set_title(title)
        axis.grid(alpha=0.3)
        axis.legend()
    axes[3].set_xlabel("time (s)")
    figure.tight_layout()
    figure.savefig(folder / "compare.png", dpi=110)
    print(f"圖檔：{folder / 'compare.png'}")


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    folder = Path(sys.argv[1])
    data = {m: (read(folder / m / "requests.csv"), read(folder / m / "samples.csv"))
            for m in MODES if (folder / m / "requests.csv").exists()}
    if not data:
        sys.exit("找不到任何結果")
    print_table(data)
    plot(folder, data)


if __name__ == "__main__":
    main()

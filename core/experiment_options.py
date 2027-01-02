"""Command-line options and output naming for all experiment modes."""
import argparse
import math
import os
from contextlib import suppress
from pathlib import Path
import sys

from . import config as C


def positive_seconds(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("Expected finite positive seconds")
    return number


def pool_allocation(pool_mode, pool_workers):
    if pool_mode == "split":
        local_workers = pool_workers // 2
        return local_workers, pool_workers - local_workers
    return pool_workers, pool_workers


def run_subdir_name(backend, seed, *, no_window=False, no_hysteresis=False,
                    no_dwell=False, switch_penalty_ms=0.0,
                    overload_floor=False, tag=None):
    """Build run directory name so ablation/penalty variants do not overwrite baseline runs."""
    parts = [f"{backend}_seed{seed}"]
    if no_window:
        parts.append("nowin")
    if no_hysteresis:
        parts.append("nohyst")
    if no_dwell:
        parts.append("nodwell")
    if switch_penalty_ms > 0:
        sp_txt = f"{switch_penalty_ms:g}".replace(".", "p")
        parts.append(f"sp{sp_txt}ms")
    if overload_floor:
        parts.append("floor")
    if tag:
        cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in str(tag)).strip("-_")
        if cleaned:
            parts.append(cleaned)
    return "_".join(parts)


def parse_args(argv=None):
    """Parse experiment CLI options and validate mode-specific constraints."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["baseline", "naive", "mapek", "mapek-qos", "mapek-ml"], required=True)
    parser.add_argument("--backend", choices=["sim", "om2m"], default="sim")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--out", default="results")
    parser.add_argument("--request-timeout", type=positive_seconds,
                        default=C.CLIENT_TIMEOUT,
                        help="End-to-end request deadline in seconds")
    parser.add_argument("--probe-timeout", type=positive_seconds,
                        default=C.CLIENT_TIMEOUT,
                        help="Independent GET probe deadline in seconds")
    parser.add_argument("--pool-mode", choices=("shared", "split"), default="shared",
                        help="Share one POST executor across MN/IN or split equally")
    parser.add_argument("--pool-workers", type=int, default=64,
                        help="Total POST executor workers across MN and IN")
    parser.add_argument("--progress", action="store_true",
                        help="Print experiment progress every 10 seconds")
    parser.add_argument("--mn-url", default="http://127.0.0.1:8282")
    parser.add_argument("--mn-id", default="mn-cse")
    parser.add_argument("--mn-name", default="mn-name")
    parser.add_argument("--in-url", default="http://127.0.0.1:8080")
    parser.add_argument("--in-id", default="in-cse")
    parser.add_argument("--in-name", default="in-name")
    parser.add_argument("--mn-pid", type=int, help="MN-CSE 的 Java PID（記錄真實 CPU）")
    parser.add_argument(
        "--mn-ram-mb",
        type=float,
        default=None,
        help="MN-CSE memory reference capacity in MiB"
    )
    parser.add_argument("--probe", action="store_true", help="Enable active MN-CSE probing",)
    parser.add_argument("--shadow-model", default=None)
    parser.add_argument("--shadow-cpu-cores", type=int)
    parser.add_argument("--shadow-score", type=float)
    parser.add_argument("--trust-model", action="store_true")
    parser.add_argument("--rf-model")
    parser.add_argument("--rf-cpu-cores", "--qos-cpu-cores",
                        dest="rf_cpu_cores", type=int)
    parser.add_argument("--rule-cpu-cores", type=int, default=None,
                        help="Optional CPU core quota used only by QoS rules (keeps RF features unchanged)")
    parser.add_argument("--rule-ram-mb", type=float, default=None,
                        help="Optional RAM MiB quota used only by QoS rules (keeps RF features unchanged)")
    parser.add_argument("--qos-normal-rtt-ms", type=float, default=C.QOS_NORMAL_RTT_MS)
    parser.add_argument("--qos-critical-rtt-ms", type=float, default=C.QOS_CRITICAL_RTT_MS)
    parser.add_argument("--no-window", action="store_true",
                        help="Ablation for mapek: disable multi-poll voting window")
    parser.add_argument("--no-hysteresis", action="store_true",
                        help="Ablation for mapek: disable hysteresis band")
    parser.add_argument("--no-dwell", action="store_true",
                        help="Ablation for mapek: disable minimum dwell before downgrade")
    parser.add_argument("--switch-penalty-ms", type=float, default=0.0,
                        help="Optional stabilization delay (ms) added for 1s after a level switch")
    parser.add_argument("--overload-floor", action="store_true",
                        help="In mapek-ml, prevent RF from choosing a level below the overload trigger")
    parser.add_argument("--tag", default=None,
                        help="Optional suffix added to the <backend>_seed<N> output folder")
    parser.add_argument("--subdir", default=None,
                        help=argparse.SUPPRESS)
    parser.add_argument(
        "--recovery-policy", choices=("original", "rule"), default="original",
        help="Keep Stage 8 decisions or require rule-approved recovery",
    )
    parser.add_argument("--rf-symptom", type=int, choices=[0, 1, 2])
    parser.add_argument("--rf-score", type=float)
    args = parser.parse_args(argv)
    validate_args(parser, args)
    return args


def validate_args(parser, args):
    """Reject incompatible or invalid options before starting an experiment."""
    if args.pool_workers <= 0:
        parser.error("--pool-workers must be positive")
    if args.pool_mode == "split" and args.pool_workers < 2:
        parser.error("--pool-mode split requires at least 2 --pool-workers")
    if (args.recovery_policy == "rule"
            and args.mode not in ("mapek-qos", "mapek-ml")):
        parser.error("--recovery-policy rule requires mapek-qos or mapek-ml")
    if not math.isfinite(args.switch_penalty_ms) or args.switch_penalty_ms < 0:
        parser.error("--switch-penalty-ms must be finite and non-negative")
    if args.rule_cpu_cores is not None and args.rule_cpu_cores <= 0:
        parser.error("--rule-cpu-cores must be positive")
    if args.rule_ram_mb is not None and (not math.isfinite(args.rule_ram_mb) or args.rule_ram_mb <= 0):
        parser.error("--rule-ram-mb must be finite and positive")
    if (args.no_window or args.no_hysteresis or args.no_dwell) and args.mode != "mapek":
        parser.error("--no-window, --no-hysteresis, and --no-dwell require --mode mapek")
    if args.overload_floor and args.mode != "mapek-ml":
        parser.error("--overload-floor requires --mode mapek-ml")
    if args.mode in ("mapek-qos", "mapek-ml"):
        if args.backend != "om2m" or not args.probe:
            parser.error("QoS control requires OM2M and --probe")

        required = {
            "--mn-pid": args.mn_pid,
            "--mn-ram-mb": args.mn_ram_mb,
            "--qos-cpu-cores": args.rf_cpu_cores,
        }
        if args.mode == "mapek-ml":
            required.update({
                "--rf-model": args.rf_model,
                "--rf-symptom": args.rf_symptom,
                "--rf-score": args.rf_score,
            })
        missing = [
            name for name, value in required.items()
            if value is None or value == ""
        ]
        if missing:
            parser.error("QoS control requires: " + ", ".join(missing))

        if (
            args.mn_pid <= 0 or args.rf_cpu_cores <= 0
            or args.mn_ram_mb <= 0
            or not math.isfinite(args.mn_ram_mb)
            or not math.isfinite(args.qos_normal_rtt_ms)
            or not math.isfinite(args.qos_critical_rtt_ms)
            or not 0 < args.qos_normal_rtt_ms < args.qos_critical_rtt_ms
        ):
            parser.error("Invalid QoS control parameters")

        if args.request_timeout * 1000 <= args.qos_critical_rtt_ms:
            print(
                "Warning: request deadline is not above the critical RTT "
                "threshold; successful RTT cannot reach it.",
                file=sys.stderr,
            )
        if args.mode == "mapek-ml" and not math.isfinite(args.rf_score):
            parser.error("ML control requires a finite score")
        if args.shadow_model:
            parser.error("Disable shadow mode during QoS control")

    if args.mode != "mapek-ml" and (
        args.rf_model or args.rf_symptom is not None
        or args.rf_score is not None
    ):
        parser.error("RF model, symptom and score require --mode mapek-ml")

    if args.shadow_model:
        if args.backend != "om2m":
            parser.error("Shadow mode requires OM2M")
        if not args.mn_pid:
            parser.error("Shadow mode requires --mn-pid")
        if not args.mn_ram_mb or args.mn_ram_mb <= 0:
            parser.error("Shadow mode requires --mn-ram-mb")
        if not math.isfinite(args.mn_ram_mb):
            parser.error("Memory capacity must be finite")
        if not args.shadow_cpu_cores or args.shadow_cpu_cores <= 0:
            parser.error("Shadow mode requires CPU capacity")
        if (
            args.shadow_score is None
            or not math.isfinite(args.shadow_score)):
            parser.error("Shadow mode requires a finite score")
    if args.probe and args.backend != "om2m":
        parser.error("--probe requires --backend om2m")
    if args.mn_ram_mb is not None and args.mn_ram_mb <= 0:
        parser.error("--mn-ram-mb must be positive")

    if args.backend == "sim" and args.mn_pid:
        parser.error("--mn-pid requires --backend om2m")


PAIR = ("mapek-qos", "mapek-ml")
TRIO = ("baseline", "mapek-qos", "mapek-ml")


def ordered_modes(mode_arg, seed, order="rotate"):
    """依模式與隨機種子決定執行順序；trio 預設依 seed 輪替三組順序。"""
    if mode_arg == "trio":
        if order == "fixed":
            return TRIO
        shift = (seed - 1) % len(TRIO)
        return TRIO[shift:] + TRIO[:shift]
    if mode_arg == "pair":
        return PAIR
    return (mode_arg,)


def _default_cores():
    if hasattr(os, "sched_getaffinity"):
        return len(os.sched_getaffinity(0))
    return os.cpu_count() or 1


def _default_ram_mb():
    if hasattr(os, "sysconf"):
        with suppress(ValueError, OSError):
            return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024**2)
    return 8192


def parse_cse_args(default_om2m_dir, description, argv=None):
    """Parse automatic CSE runner options before touching the installation."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("mode", nargs="?", choices=["trio", "pair", "baseline", "naive", "mapek", *PAIR])
    parser.add_argument("--check", action="store_true", help="只檢查路徑、設定與連接埠，不啟動 CSE")
    parser.add_argument("--om2m-dir", type=Path, default=Path(os.getenv("OM2M_DIR") or default_om2m_dir),
                        help="包含 in-cse 和 mn-cse 的目錄")
    parser.add_argument("--seed", type=int, default=None, help="單次實驗隨機種子（預設 1）")
    parser.add_argument("--seeds", type=int, nargs="+", default=None,
                        help="連續執行多個隨機種子（建議 3–5 個，如 --seeds 1 2 3）")
    parser.add_argument("--order", choices=["rotate", "fixed"], default="rotate",
                        help="trio 模式各 seed 執行順序：依 seed 輪替或固定順序")
    parser.add_argument("--startup-timeout", type=int, default=180, help="每個 CSE 最長等待秒數")
    parser.add_argument("--warmup", type=int, default=0, help="兩邊就緒後額外等待秒數")
    parser.add_argument("--request-timeout", type=float, default=5.0, help="端到端請求逾時秒數")
    parser.add_argument("--probe-timeout", type=float, default=0.3, help="健康探測逾時秒數")
    parser.add_argument("--cores", type=int, default=_default_cores())
    parser.add_argument("--ram-mb", type=int, default=_default_ram_mb())
    parser.add_argument("--rule-cpu-cores", type=int, default=None,
                        help="僅供 QoS 規則使用的 CPU 配額（不影響 RF 特徵尺度）")
    parser.add_argument("--rule-ram-mb", type=float, default=None,
                        help="僅供 QoS 規則使用的記憶體配額 MiB（不影響 RF 特徵尺度）")
    parser.add_argument("--qos-normal-rtt-ms", type=float, default=C.QOS_NORMAL_RTT_MS,
                        help="QoS 正常 RTT 上限（ms）")
    parser.add_argument("--qos-critical-rtt-ms", type=float, default=C.QOS_CRITICAL_RTT_MS,
                        help="QoS 嚴重 RTT 門檻（ms）")
    parser.add_argument("--overload-floor", action="store_true",
                        help="mapek-ml 過載觸發時不允許 RF 降回低於規則觸發等級")
    parser.add_argument("--ml-guardrails", action="store_true",
                        help="方案 A 保護模式：同時啟用 --overload-floor 與 --recovery-policy rule")
    parser.add_argument("--no-window", action="store_true",
                        help="mapek 消融：停用多筆視窗投票")
    parser.add_argument("--no-hysteresis", action="store_true",
                        help="mapek 消融：停用遲滯帶")
    parser.add_argument("--no-dwell", action="store_true",
                        help="mapek 消融：停用最短停留時間")
    parser.add_argument("--switch-penalty-ms", type=float, default=0.0,
                        help="切換等級後 1 秒內額外加入的穩定延遲（ms）")
    parser.add_argument("--tag", default=None,
                        help="附加在 om2m_seed<N> 資料夾名稱後的識別字尾")
    parser.add_argument("--trust-model", action="store_true", help="確認信任模型來源")
    parser.add_argument("--recovery-policy", choices=["original", "rule"], default="original")
    parser.add_argument("--pool-mode", choices=["shared", "split"], default="shared",
                        help="共用或平分 MN/IN POST 執行緒池")
    parser.add_argument("--pool-workers", type=int, default=64,
                        help="MN 與 IN 的 POST 總執行緒數")
    args = parser.parse_args(argv)
    if not args.mode and not args.check:
        parser.error("請指定實驗模式，或使用 --check 檢查設定")
    if args.seed is not None and args.seeds is not None:
        parser.error("--seed 與 --seeds 請擇一使用")
    seeds = list(args.seeds) if args.seeds is not None else [1 if args.seed is None else args.seed]
    if len(set(seeds)) != len(seeds):
        parser.error("--seeds 不可包含重複的種子")
    base_modes = TRIO if args.mode == "trio" else (PAIR if args.mode == "pair" else (args.mode,))
    if args.cores <= 0 or args.ram_mb <= 0 or args.warmup < 0:
        parser.error("核心數、記憶體須為正數，暖機秒數不可為負")
    if not math.isfinite(args.request_timeout) or args.request_timeout <= 0:
        parser.error("--request-timeout 必須為有限正數")
    if not math.isfinite(args.probe_timeout) or args.probe_timeout <= 0:
        parser.error("--probe-timeout 必須為有限正數")
    if (not math.isfinite(args.qos_normal_rtt_ms)
            or not math.isfinite(args.qos_critical_rtt_ms)
            or not 0 < args.qos_normal_rtt_ms < args.qos_critical_rtt_ms):
        parser.error("QoS RTT 門檻須滿足 0 < normal < critical")
    if args.rule_cpu_cores is not None and args.rule_cpu_cores <= 0:
        parser.error("--rule-cpu-cores 必須為正整數")
    if args.rule_ram_mb is not None and (not math.isfinite(args.rule_ram_mb) or args.rule_ram_mb <= 0):
        parser.error("--rule-ram-mb 必須為有限正數")
    if not math.isfinite(args.switch_penalty_ms) or args.switch_penalty_ms < 0:
        parser.error("--switch-penalty-ms 必須為非負有限數")
    if (args.no_window or args.no_hysteresis or args.no_dwell) and base_modes != ("mapek",):
        parser.error("--no-window、--no-hysteresis、--no-dwell 僅支援單跑 mapek")
    if args.ml_guardrails:
        if "mapek-ml" not in base_modes:
            parser.error("--ml-guardrails 僅適用於含 mapek-ml 的實驗")
        args.overload_floor = True
        args.recovery_policy = "rule"
    if args.overload_floor and "mapek-ml" not in base_modes:
        parser.error("--overload-floor 僅適用於含 mapek-ml 的實驗")
    if args.pool_workers <= 0:
        parser.error("--pool-workers 必須是正整數")
    if args.pool_mode == "split" and args.pool_workers < 2:
        parser.error("--pool-mode split 至少需要 2 個執行緒")
    if args.startup_timeout <= 0:
        parser.error("--startup-timeout 必須是正整數")
    return parser, args, seeds, base_modes

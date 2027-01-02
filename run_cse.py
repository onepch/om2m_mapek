"""直接啟動已設定好的 Eclipse OM2M，確認 IN 與 MN 就緒後再執行實驗。"""
import hashlib
import json
from pathlib import Path
import signal
import subprocess
import sys
from datetime import datetime
import time

from core import config as C
from core.cse import check_installation, check_ports, confirm_ready, cse, log, managed
from core.experiment_options import PAIR, ordered_modes, parse_cse_args, run_subdir_name

ROOT = Path(__file__).resolve().parent
RELEASE = "eclipse-om2m-v1-4-1"
OM2M_DIR = ROOT.parent / RELEASE / RELEASE
MODEL = ROOT / "models/random_forest_model.joblib"
SHA256 = "9c03b1f3a3db0eba0f0bb9c0ffcab0183574872dae4acd1027e24c338b27e521"


def model_matches():
    if not MODEL.is_file():
        return False
    digest = hashlib.sha256()
    with MODEL.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest() == SHA256


def experiment_subdir(args, seed, modes):
    return run_subdir_name(
        "om2m", seed,
        no_window=getattr(args, "no_window", False) and "mapek" in modes,
        no_hysteresis=getattr(args, "no_hysteresis", False) and "mapek" in modes,
        no_dwell=getattr(args, "no_dwell", False) and "mapek" in modes,
        switch_penalty_ms=getattr(args, "switch_penalty_ms", 0.0),
        overload_floor=getattr(args, "overload_floor", False) and "mapek-ml" in modes,
        tag=getattr(args, "tag", None),
    )


def build_experiment_command(args, mode, seed, out, mn_pid, subdir=None):
    """Build the child CLI without starting a process."""
    cmd = [
        sys.executable, "run_experiment.py", "--backend", "om2m",
        "--mode", mode, "--seed", str(seed), "--out", str(out),
        "--mn-pid", str(mn_pid), "--mn-ram-mb", str(args.ram_mb),
        "--probe",
        "--request-timeout", str(args.request_timeout),
        "--probe-timeout", str(args.probe_timeout),
        "--pool-mode", args.pool_mode,
        "--pool-workers", str(args.pool_workers),
        "--progress",
    ]
    if getattr(args, "switch_penalty_ms", 0.0) > 0:
        cmd += ["--switch-penalty-ms", str(args.switch_penalty_ms)]
    if getattr(args, "tag", None):
        cmd += ["--tag", str(args.tag)]
    if mode == "mapek":
        if getattr(args, "no_window", False):
            cmd.append("--no-window")
        if getattr(args, "no_hysteresis", False):
            cmd.append("--no-hysteresis")
        if getattr(args, "no_dwell", False):
            cmd.append("--no-dwell")
    if mode in PAIR:
        cmd += [
            "--qos-cpu-cores", str(args.cores),
            "--recovery-policy", args.recovery_policy,
            "--qos-normal-rtt-ms", str(args.qos_normal_rtt_ms),
            "--qos-critical-rtt-ms", str(args.qos_critical_rtt_ms),
        ]
        if args.rule_cpu_cores is not None:
            cmd += ["--rule-cpu-cores", str(args.rule_cpu_cores)]
        if args.rule_ram_mb is not None:
            cmd += ["--rule-ram-mb", str(args.rule_ram_mb)]
    if mode == "mapek-ml":
        cmd += ["--rf-model", str(MODEL), "--trust-model",
                "--rf-symptom", "1", "--rf-score", "0.005266"]
        if getattr(args, "overload_floor", False):
            cmd.append("--overload-floor")
    resolved_subdir = subdir or experiment_subdir(args, seed, (mode,))
    if resolved_subdir != f"om2m_seed{seed}":
        cmd += ["--subdir", resolved_subdir]
    return cmd, resolved_subdir


def run_mode(args, mode, out, dirs, seed=None, log_prefix=None, subdir=None):
    seed = (1 if args.seed is None else args.seed) if seed is None else seed
    check_ports()
    logs = (out / "logs" / log_prefix / mode) if log_prefix else (out / "logs" / mode)
    logs.mkdir(parents=True)
    # Context managers enter left to right. MN cannot launch until IN yields.
    with (cse("in", dirs["in"], logs, args.startup_timeout) as parent,
          cse("mn", dirs["mn"], logs, args.startup_timeout) as local):
        if args.warmup:
            log(f"{mode} 額外暖機 {args.warmup} 秒")
            time.sleep(args.warmup)
        confirm_ready("in", parent)
        confirm_ready("mn", local)
        cmd, resolved_subdir = build_experiment_command(
            args, mode, seed, out, local[1], subdir
        )
        log(f"開始 {mode}，seed={seed}")
        with managed(cmd, cwd=ROOT) as experiment:
            code = experiment.wait()
            if code:
                raise subprocess.CalledProcessError(code, cmd)
    settings = out / resolved_subdir / mode / "run_config.json"
    config = json.loads(settings.read_text())
    config["cse_warmup_s"] = args.warmup
    config["cse_startup_timeout_s"] = args.startup_timeout
    if mode == "mapek-ml":
        config["model_sha256"] = SHA256
    settings.write_text(json.dumps(config, indent=2) + "\n")
    check_ports()


def postprocess(folder, modes, trust_model=False):
    subprocess.run([sys.executable, "report.py", str(folder)], cwd=ROOT, check=True)
    subprocess.run([sys.executable, "dashboard.py", str(folder)], cwd=ROOT, check=True)
    diag_cmd = [sys.executable, "diagnose.py", str(folder)]
    if "mapek-ml" in modes and trust_model and model_matches():
        diag_cmd += ["--model", str(MODEL), "--trust-model"]
    subprocess.run(diag_cmd, cwd=ROOT, check=True)


def postprocess_batch(out_dir):
    subprocess.run([sys.executable, "report.py", "--batch", str(out_dir)], cwd=ROOT, check=True)


def main(argv=None):
    parser, args, seeds, base_modes = parse_cse_args(OM2M_DIR, __doc__, argv)
    if args.check:
        check_installation(args.om2m_dir.expanduser().resolve())
        check_ports()
        log("檢查完成，未啟動 CSE。")
        return
    if not (ROOT / "run_experiment.py").is_file():
        parser.error("請將 run_cse.py 放在 run_experiment.py 旁邊")
    if "mapek-ml" in base_modes:
        if not args.trust_model:
            parser.error("確認模型來源可信後，請加上 --trust-model")
        if not model_matches():
            parser.error("找不到指定版本的 RF 模型，請參考 models/README.md")
    elif args.recovery_policy != "original" and not any(m in PAIR for m in base_modes):
        parser.error("--recovery-policy rule 僅適用於含 mapek-qos 或 mapek-ml 的實驗")
    dirs = check_installation(args.om2m_dir.expanduser().resolve())
    check_ports()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    batch = len(seeds) > 1
    out = ROOT / "results" / "auto" / (f"{stamp}-batch" if batch else f"{stamp}-seed{seeds[0]}")
    try:
        out.mkdir(parents=True)
    except FileExistsError as exc:
        raise RuntimeError(f"結果目錄已存在，為避免覆蓋，請稍後重試。{out}") from exc
    log(f"結果目錄 {out}")

    shared_meta = {
        "mode_arg": args.mode,
        "order_policy": args.order,
        "cores": args.cores,
        "ram_mb": args.ram_mb,
        "request_timeout_s": args.request_timeout,
        "probe_timeout_s": args.probe_timeout,
        "pool_mode": args.pool_mode,
        "pool_workers": args.pool_workers,
        "mni": C.MNI,
        "recovery_policy": args.recovery_policy,
        "qos_normal_rtt_ms": args.qos_normal_rtt_ms,
        "qos_critical_rtt_ms": args.qos_critical_rtt_ms,
        "rule_cpu_cores": args.rule_cpu_cores,
        "rule_ram_mb": args.rule_ram_mb,
        "overload_floor": args.overload_floor if "mapek-ml" in base_modes else None,
        "switch_penalty_ms": args.switch_penalty_ms,
        "use_window": not args.no_window,
        "use_hysteresis": not args.no_hysteresis,
        "use_dwell": not args.no_dwell,
        "tag": args.tag,
        "cse_warmup_s": args.warmup,
        "cse_startup_timeout_s": args.startup_timeout,
        "model_sha256": SHA256 if "mapek-ml" in base_modes else None,
    }
    for seed in seeds:
        modes = ordered_modes(args.mode, seed, args.order)
        log(f"seed={seed} 執行順序：{list(modes)}")
        started_at = datetime.now().isoformat(timespec="seconds")
        log_prefix = f"seed{seed}" if batch else None
        subdir = experiment_subdir(args, seed, modes)
        for mode in modes:
            if subdir != f"om2m_seed{seed}":
                run_mode(args, mode, out, dirs, seed=seed, log_prefix=log_prefix, subdir=subdir)
            else:
                run_mode(args, mode, out, dirs, seed=seed, log_prefix=log_prefix)
        folder = out / subdir
        seed_meta = dict(
            shared_meta,
            seed=seed,
            execution_order=list(modes),
            started_at=started_at,
            finished_at=datetime.now().isoformat(timespec="seconds"),
        )
        (folder / "experiment_meta.json").write_text(
            json.dumps(seed_meta, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        postprocess(folder, modes, trust_model=args.trust_model)
        log(f"完成 seed={seed}，實驗結果保存在 {folder}")

    if batch:
        batch_meta = dict(shared_meta, seeds=seeds, finished_at=datetime.now().isoformat(timespec="seconds"))
        (out / "batch_meta.json").write_text(
            json.dumps(batch_meta, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        postprocess_batch(out)
        log(f"全部 seeds 完成，彙整結果保存在 {out}")


def interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"執行失敗，{exc}")

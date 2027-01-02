"""直接啟動已設定好的 Eclipse OM2M，確認 IN 與 MN 就緒後再執行實驗。"""
import argparse
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from datetime import datetime
import time
from contextlib import contextmanager, suppress

from core import config as C
from core.experiment_options import run_subdir_name

ROOT = Path(__file__).resolve().parent
RELEASE = "eclipse-om2m-v1-4-1"
OM2M_DIR = ROOT.parent / RELEASE / RELEASE
MODEL = ROOT / "models/random_forest_model.joblib"
SHA256 = "9c03b1f3a3db0eba0f0bb9c0ffcab0183574872dae4acd1027e24c338b27e521"
PORTS = {"in": 8080, "mn": 8282}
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


def log(message):
    print(message, flush=True)


def check_ports():
    for port in PORTS.values():
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(
                    f"無法使用 {port}，請先確認手動啟動的 CSE 已關閉。"
                ) from exc


def check_installation(base):
    """Read both configurations before launching either CSE. Never edit them."""
    dirs = {role: base / f"{role}-cse" for role in PORTS}
    log(f"OM2M 目錄 {base}")
    for role, directory in dirs.items():
        ini = directory / "configuration/config.ini"
        for path in (directory / "start.sh", ini):
            if not path.is_file() or not os.access(path, os.R_OK):
                raise RuntimeError(
                    f"無法讀取 {path}。請用 --om2m-dir 指定含 in-cse 和 mn-cse 的目錄。"
                )
        props = {}
        for line in ini.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            key, sep, value = line.partition("=")
            if sep:
                props[key.strip()] = value.strip()
        port = props.get("org.eclipse.equinox.http.jetty.http.port")
        if port and port != str(PORTS[role]):
            raise RuntimeError(f"{ini} 的連接埠為 {port}，本實驗使用 {PORTS[role]}。")
        reset = props.get("org.eclipse.om2m.dbReset", "未設定")
        log(f"{role.upper()}-CSE  dbReset={reset}")
        if reset.lower() != "true":
            log("注意：無法確認啟動時會清空資料庫，前一次實驗的資料可能保留。")
        else:
            log("注意：啟動時 OM2M 會清空此 CSE 的資料庫。")
    return dirs


def model_matches():
    if not MODEL.is_file():
        return False
    digest = hashlib.sha256()
    with MODEL.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest() == SHA256


def listener(group, port):
    """Only accept a Java process in our group that actually owns the port."""
    sockets = set()
    for table in ("tcp", "tcp6"):
        path = Path("/proc/net") / table
        if path.exists():
            for line in path.read_text().splitlines()[1:]:
                fields = line.split()
                if fields[3] == "0A" and int(fields[1].split(":")[1], 16) == port:
                    sockets.add(f"socket:[{fields[9]}]")
    if sockets:
        for comm in Path("/proc").glob("[0-9]*/comm"):
            with suppress(ProcessLookupError, FileNotFoundError, PermissionError):
                pid = int(comm.parent.name)
                if os.getpgid(pid) != group or comm.read_text().strip() != "java":
                    continue
                for fd in (comm.parent / "fd").iterdir():
                    with suppress(FileNotFoundError):
                        if os.readlink(fd) in sockets:
                            return pid
    return None


def healthy(role, timeout=2):
    conn = http.client.HTTPConnection("127.0.0.1", PORTS[role], timeout=timeout)
    try:
        conn.request("GET", f"/~/{role}-cse/{role}-name", headers={
            "X-M2M-Origin": "admin:admin",
            "Authorization": "Basic YWRtaW46YWRtaW4=",
        })
        response = conn.getresponse()
        response.read()
        return response.status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def stop(proc):
    # Group ID belongs to the new session created below, never an external PID.
    with suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
        end = time.monotonic() + 8
        while time.monotonic() < end:
            proc.poll()
            os.killpg(proc.pid, 0)
            time.sleep(0.1)
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=5)
    if proc.stdin:
        proc.stdin.close()


@contextmanager
def managed(command, **kwargs):
    # Defer interrupts until the subprocess has an owner and a cleanup path.
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    pending = []
    old = {sig: signal.signal(sig, lambda n, _: pending.append(n)) for sig in signals}
    proc = None
    try:
        proc = subprocess.Popen(command, start_new_session=True, **kwargs)
        for sig, handler in old.items():
            signal.signal(sig, handler)
        if pending:
            raise KeyboardInterrupt
        yield proc
    finally:
        for sig in signals:
            signal.signal(sig, signal.SIG_IGN)
        try:
            if proc is not None:
                stop(proc)
        finally:
            for sig, handler in old.items():
                signal.signal(sig, handler)


@contextmanager
def cse(role, directory, logs, timeout):
    name = f"{role.upper()}-CSE"
    logfile = logs / f"{role}-cse.log"
    log(f"啟動 {name}，紀錄檔 {logfile}")
    with logfile.open("wb") as stream, managed(
        ["sh", "start.sh"], cwd=directory, stdin=subprocess.PIPE,
        stdout=stream, stderr=subprocess.STDOUT,
    ) as proc:
        try:
            start = time.monotonic()
            next_notice = 10
            while True:
                if proc.poll() is not None:
                    raise RuntimeError(f"{name} 提前結束，請查看 {logfile}")
                elapsed = time.monotonic() - start
                if elapsed >= timeout:
                    raise RuntimeError(f"{name} 在 {timeout} 秒內未就緒，請查看 {logfile}")
                if elapsed >= next_notice:
                    log(f"等待 {name} 就緒，已等 {int(elapsed)} 秒")
                    next_notice += 10
                pid = listener(proc.pid, PORTS[role])
                if pid and healthy(role, min(2, timeout - elapsed)):
                    log(f"{name} 已就緒，PID={pid}，HTTP 200")
                    yield proc.pid, pid
                    return
                time.sleep(min(0.5, timeout - elapsed))
        finally:
            log(f"關閉 {name}")


def confirm_ready(role, process):
    group, pid = process
    if listener(group, PORTS[role]) != pid or not healthy(role):
        raise RuntimeError(f"{role.upper()}-CSE 無法回應或已重啟，取消本次實驗。")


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
        cmd = [
            sys.executable, "run_experiment.py", "--backend", "om2m",
            "--mode", mode, "--seed", str(seed), "--out", str(out),
            "--mn-pid", str(local[1]), "--mn-ram-mb", str(args.ram_mb),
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
        resolved_subdir = subdir or run_subdir_name(
            "om2m",
            seed,
            no_window=getattr(args, "no_window", False) and mode == "mapek",
            no_hysteresis=getattr(args, "no_hysteresis", False) and mode == "mapek",
            no_dwell=getattr(args, "no_dwell", False) and mode == "mapek",
            switch_penalty_ms=getattr(args, "switch_penalty_ms", 0.0),
            overload_floor=getattr(args, "overload_floor", False) and mode == "mapek-ml",
            tag=getattr(args, "tag", None),
        )
        if resolved_subdir != f"om2m_seed{seed}":
            cmd += ["--subdir", resolved_subdir]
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", choices=["trio", "pair", "baseline", "naive", "mapek", *PAIR])
    parser.add_argument("--check", action="store_true", help="只檢查路徑、設定與連接埠，不啟動 CSE")
    parser.add_argument("--om2m-dir", type=Path, default=Path(os.getenv("OM2M_DIR") or OM2M_DIR),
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
    args = parser.parse_args()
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
        subdir = run_subdir_name(
            "om2m",
            seed,
            no_window=args.no_window and "mapek" in modes,
            no_hysteresis=args.no_hysteresis and "mapek" in modes,
            no_dwell=args.no_dwell and "mapek" in modes,
            switch_penalty_ms=args.switch_penalty_ms,
            overload_floor=args.overload_floor and "mapek-ml" in modes,
            tag=args.tag,
        )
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

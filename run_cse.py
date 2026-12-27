"""直接啟動已設定好的 Eclipse OM2M，確認 IN 與 MN 就緒後再執行實驗。"""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from datetime import datetime
import time
from contextlib import contextmanager, suppress

ROOT = Path(__file__).resolve().parent
RELEASE = "eclipse-om2m-v1-4-1"
OM2M_DIR = ROOT.parent / RELEASE / RELEASE
MODEL = ROOT / "models/random_forest_model.joblib"
SHA256 = "9c03b1f3a3db0eba0f0bb9c0ffcab0183574872dae4acd1027e24c338b27e521"
PORTS = {"in": 8080, "mn": 8282}
PAIR = ("mapek-qos", "mapek-ml")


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


def run_mode(args, mode, out, dirs):
    check_ports()
    logs = out / "logs" / mode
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
            "--mode", mode, "--seed", str(args.seed), "--out", str(out),
            "--mn-pid", str(local[1]), "--mn-ram-mb", str(args.ram_mb),
            "--probe", "--request-timeout", "5", "--probe-timeout", "0.3",
            "--pool-mode", args.pool_mode,
            "--pool-workers", str(args.pool_workers),
            "--progress",
        ]
        if mode in PAIR:
            cmd += ["--qos-cpu-cores", str(args.cores)]
        if mode == "mapek-ml":
            cmd += ["--rf-model", str(MODEL), "--trust-model",
                    "--rf-symptom", "1", "--rf-score", "0.005266",
                    "--recovery-policy", args.recovery_policy]
        log(f"開始 {mode}，seed={args.seed}")
        with managed(cmd, cwd=ROOT) as experiment:
            code = experiment.wait()
            if code:
                raise subprocess.CalledProcessError(code, cmd)
    settings = out / f"om2m_seed{args.seed}" / mode / "run_config.json"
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", choices=["pair", "baseline", "naive", "mapek", *PAIR])
    parser.add_argument("--check", action="store_true", help="只檢查路徑、設定與連接埠，不啟動 CSE")
    parser.add_argument("--om2m-dir", type=Path, default=Path(os.getenv("OM2M_DIR") or OM2M_DIR),
                        help="包含 in-cse 和 mn-cse 的目錄")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--startup-timeout", type=int, default=180, help="每個 CSE 最長等待秒數")
    parser.add_argument("--warmup", type=int, default=0, help="兩邊就緒後額外等待秒數")
    parser.add_argument("--cores", type=int, default=len(os.sched_getaffinity(0)))
    ram = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024**2)
    parser.add_argument("--ram-mb", type=int, default=ram)
    parser.add_argument("--trust-model", action="store_true", help="確認信任模型來源")
    parser.add_argument("--recovery-policy", choices=["original", "rule"], default="original")
    parser.add_argument("--pool-mode", choices=["shared", "split"], default="shared",
                        help="共用或平分 MN/IN POST 執行緒池")
    parser.add_argument("--pool-workers", type=int, default=64,
                        help="MN 與 IN 的 POST 總執行緒數")
    args = parser.parse_args()
    if not args.mode and not args.check:
        parser.error("請指定實驗模式，或使用 --check 檢查設定")
    modes = PAIR if args.mode == "pair" else (args.mode,)
    if args.cores <= 0 or args.ram_mb <= 0 or args.warmup < 0:
        parser.error("核心數、記憶體須為正數，暖機秒數不可為負")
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
    if "mapek-ml" in modes:
        if not args.trust_model:
            parser.error("確認模型來源可信後，請加上 --trust-model")
        if not model_matches():
            parser.error("找不到指定版本的 RF 模型，請參考 models/README.md")
    elif args.recovery_policy != "original":
        parser.error("--recovery-policy rule 僅適用於含 ML 的實驗")
    dirs = check_installation(args.om2m_dir.expanduser().resolve())
    check_ports()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = ROOT / "results" / "auto" / f"{stamp}-seed{args.seed}"
    try:
        out.mkdir(parents=True)
    except FileExistsError as exc:
        raise RuntimeError(f"結果目錄已存在，為避免覆蓋，請稍後重試。{out}") from exc
    log(f"結果目錄 {out}")
    for mode in modes:
        run_mode(args, mode, out, dirs)
    folder = out / f"om2m_seed{args.seed}"
    postprocess(folder, modes, trust_model=args.trust_model)
    log(f"完成，實驗結果保存在 {folder}")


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

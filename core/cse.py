"""Manage the two local CSE processes and their readiness checks."""
from contextlib import contextmanager, suppress
import http.client
import os
from pathlib import Path
import signal
import socket
import subprocess
import time

PORTS = {"in": 8080, "mn": 8282}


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

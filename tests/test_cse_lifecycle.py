"""Regression checks for the launcher and CSE lifecycle (no OM2M needed)."""
from contextlib import contextmanager, redirect_stdout
import io
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core import cse as lifecycle
from core.experiment_options import parse_args, parse_cse_args
import run_cse


class CSELifecycleTest(unittest.TestCase):
    def test_check_installation_validates_ports_without_editing_files(self):
        with TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            root = Path(tmp)
            for role, port in lifecycle.PORTS.items():
                directory = root / f"{role}-cse"
                (directory / "configuration").mkdir(parents=True)
                (directory / "start.sh").touch()
                ini = directory / "configuration/config.ini"
                ini.write_text(
                    f"org.eclipse.equinox.http.jetty.http.port={port}\n"
                    "org.eclipse.om2m.dbReset=true\n"
                )
            dirs = lifecycle.check_installation(root)
            self.assertEqual(dirs, {role: root / f"{role}-cse" for role in lifecycle.PORTS})
            ini = dirs["mn"] / "configuration/config.ini"
            original = ini.read_bytes().replace(b"8282", b"8080")
            ini.write_bytes(original)
            with self.assertRaisesRegex(RuntimeError, "8282"):
                lifecycle.check_installation(root)
            self.assertEqual(ini.read_bytes(), original)

    def test_managed_cleans_up_and_restores_handlers_after_interrupt(self):
        proc = object()
        signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        old = {sig: signal.getsignal(sig) for sig in signals}
        with (
            patch.object(lifecycle.subprocess, "Popen", return_value=proc) as popen,
            patch.object(lifecycle, "stop") as stop,
        ):
            with self.assertRaises(KeyboardInterrupt):
                with lifecycle.managed(["fake"], cwd="/tmp") as child:
                    self.assertIs(child, proc)
                    raise KeyboardInterrupt
            popen.assert_called_once_with(["fake"], start_new_session=True, cwd="/tmp")
            stop.assert_called_once_with(proc)
        self.assertEqual({sig: signal.getsignal(sig) for sig in signals}, old)

    def test_mn_start_failure_releases_in_without_starting_experiment(self):
        events = []
        @contextmanager
        def fake_cse(role, *_):
            events.append(f"start {role}")
            if role == "mn":
                raise RuntimeError("MN failed")
            try:
                yield (100, 101)
            finally:
                events.append(f"stop {role}")

        with (
            TemporaryDirectory() as tmp,
            patch.object(run_cse, "check_ports"),
            patch.object(run_cse, "cse", fake_cse),
            patch.object(run_cse, "managed") as child,
        ):
            args = SimpleNamespace(seed=1, startup_timeout=2)
            with self.assertRaisesRegex(RuntimeError, "MN failed"):
                run_cse.run_mode(args, "baseline", Path(tmp), {"in": ".", "mn": "."})
        child.assert_not_called()
        self.assertEqual(events, ["start in", "start mn", "stop in"])

    def test_child_failure_releases_both_cses_in_reverse_order(self):
        events = []
        @contextmanager
        def fake_cse(role, *_):
            events.append(f"start {role}")
            try:
                yield (100, 101)
            finally:
                events.append(f"stop {role}")
        @contextmanager
        def fake_managed(*_, **__):
            events.append("start experiment")
            try:
                yield SimpleNamespace(wait=lambda: 5)
            finally:
                events.append("stop experiment")

        _, args, _, _ = parse_cse_args(Path("."), None, ["baseline"])
        with (
            TemporaryDirectory() as tmp,
            redirect_stdout(io.StringIO()),
            patch.object(run_cse, "check_ports"),
            patch.object(run_cse, "cse", fake_cse),
            patch.object(run_cse, "confirm_ready"),
            patch.object(run_cse, "managed", fake_managed),
        ):
            with self.assertRaises(subprocess.CalledProcessError) as result:
                run_cse.run_mode(args, "baseline", Path(tmp), {"in": ".", "mn": "."})
            self.assertEqual(result.exception.returncode, 5)
        self.assertEqual(events, [
            "start in", "start mn", "start experiment",
            "stop experiment", "stop mn", "stop in",
        ])

    def test_trio_guardrail_command_is_valid_for_every_child_mode(self):
        _, args, seeds, modes = parse_cse_args(
            Path("."), None,
            ["trio", "--seed", "3", "--trust-model", "--ml-guardrails",
             "--cores", "8", "--ram-mb", "10000", "--tag", "example"],
        )
        subdir = run_cse.experiment_subdir(args, seeds[0], modes)
        self.assertEqual(subdir, "om2m_seed3_floor_example")
        for mode in modes:
            with self.subTest(mode=mode):
                cmd, resolved = run_cse.build_experiment_command(
                    args, mode, 3, Path("results"), 42, subdir,
                )
                child = parse_args(cmd[2:])
                self.assertEqual(resolved, subdir)
                self.assertEqual(child.subdir, subdir)
                self.assertEqual(child.mode, mode)
                self.assertEqual(child.overload_floor, mode == "mapek-ml")
                self.assertEqual(
                    child.recovery_policy,
                    "original" if mode == "baseline" else "rule",
                )
                self.assertEqual(child.mn_pid, 42)


if __name__ == "__main__":
    unittest.main()

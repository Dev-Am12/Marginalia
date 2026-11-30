"""Supervised launcher for starting a per-run Marginalia session."""

from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO, Any, cast

from marginalia.clock import SystemClock
from marginalia.gateway.mandate_io import load_mandate
from marginalia.gateway.runlayout import create_run_layout
from marginalia.supervisor.core import sanitize_trigger

from .render import format_completion_summary, format_status_line
from .summary import write_run_summary


def _quote_arg(path: Path) -> str:
    value = str(path)
    if os.name == "nt":
        return f'"{value}"'
    return "'" + value.replace("'", "'\\''") + "'"


def _mandate_kill_timings(mandate_path: Path) -> tuple[float, float]:
    if not mandate_path.is_file():
        return 3.0, 10.0
    mandate, _ = load_mandate(mandate_path)
    return float(mandate.kill.hard_kill_after_s), float(mandate.kill.wedge_s)


def _forward_interrupt(supervisor_proc: subprocess.Popen[bytes]) -> None:
    if supervisor_proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", signal.SIGINT)
            supervisor_proc.send_signal(ctrl_break)
        else:
            supervisor_proc.send_signal(signal.SIGINT)
    except (OSError, ValueError):
        return


def _supervisor_popen_kwargs(
    *,
    platform: str | None = None,
    log_stream: IO[bytes] | None = None,
) -> dict[str, Any]:
    """Build Popen keyword arguments for launching the supervisor process."""
    target_platform = sys.platform if platform is None else platform
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL}
    if log_stream is not None:
        kwargs["stdout"] = log_stream
        kwargs["stderr"] = subprocess.STDOUT
    if target_platform == "win32":
        kwargs["creationflags"] = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        kwargs["start_new_session"] = True
    return kwargs


def _spawn_supervisor(
    argv: list[str], *, log_stream: IO[bytes] | None = None
) -> subprocess.Popen[bytes]:
    kwargs = _supervisor_popen_kwargs(log_stream=log_stream)
    return cast(
        "subprocess.Popen[bytes]",
        subprocess.Popen(argv, **kwargs),  # noqa: S603 - explicit argv; shell remains false.
    )


def _spawn_monitor_if_present(
    *,
    state_dir: Path,
    chain_path: Path,
    anchor_path: Path,
    run_id: str,
) -> subprocess.Popen[bytes] | None:
    if importlib.util.find_spec("marginalia.monitor") is None:
        return None
    argv = [
        sys.executable,
        "-m",
        "marginalia.monitor",
        "--state-dir",
        str(state_dir),
        "--chain",
        str(chain_path),
        "--anchor",
        str(anchor_path),
        "--run-id",
        run_id,
    ]
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL)  # noqa: S603 - fixed argv.


def run_launcher(
    *,
    workspace: Path,
    watch: bool = False,
    llm_mode: str = "replay",
    as_of: str | None = None,
    mandate_path: Path = Path("mandate.example.yaml"),
    state_dir: Path | None = None,
    cassette_dir: Path | None = None,
    no_tui: bool = False,
) -> int:
    """Create per-run paths, launch supervisor + optional monitor, and return its exit code."""
    resolved_state_dir = (
        Path(state_dir).resolve() if state_dir is not None else (Path.cwd() / "state").resolve()
    )
    resolved_state_dir.mkdir(parents=True, exist_ok=True)
    latch_path = resolved_state_dir / "KILLED.latch"
    if latch_path.exists():
        quoted_state_dir = _quote_arg(resolved_state_dir)
        print(
            "*** MARGINALIA KILL LATCH IS SET; REFUSING TO START ***\n"
            f"Reset with: marginalia reset --state-dir {quoted_state_dir}"
        )
        return 3

    hard_kill_after_s, wedge_s = _mandate_kill_timings(mandate_path)
    layout_root = resolved_state_dir.parent if state_dir is not None else Path.cwd()
    layout = create_run_layout(layout_root, SystemClock(), state_root=resolved_state_dir)

    agent_argv = [
        sys.executable,
        "-m",
        "marginalia.agent",
        "--workspace",
        str(workspace),
        "--state-dir",
        str(layout.state_root),
        "--staging-dir",
        str(layout.staging_root),
        "--run-id",
        layout.run_id,
        "--chain",
        str(layout.audit_path),
        "--anchor",
        str(layout.anchor_path),
        "--mandate",
        str(mandate_path),
        "--llm-mode",
        llm_mode,
    ]
    if as_of is not None:
        agent_argv.extend(["--as-of", as_of])
    if cassette_dir is not None:
        agent_argv.extend(["--cassette-dir", str(cassette_dir)])
    agent_argv.append("--watch" if watch else "--once")

    supervisor_argv = [
        sys.executable,
        "-m",
        "marginalia.supervisor",
        "run",
        "--state-dir",
        str(layout.state_root),
        "--chain",
        str(layout.audit_path),
        "--anchor",
        str(layout.anchor_path),
        "--hard-kill-after-s",
        str(hard_kill_after_s),
        "--wedge-s",
        str(wedge_s),
        "--",
        *agent_argv,
    ]

    use_tui = (not no_tui) and sys.stdout.isatty()
    has_monitor = use_tui and importlib.util.find_spec("marginalia.monitor") is not None
    console_log_file: IO[bytes] | None = None
    monitor_proc: subprocess.Popen[bytes] | None = None
    previous_handler: object = None
    installed_handler = False
    last_status_at = 0.0
    try:
        if has_monitor:
            console_log_file = (layout.run_state / "console.log").open("ab")
            supervisor_proc = _spawn_supervisor(supervisor_argv, log_stream=console_log_file)
        else:
            supervisor_proc = _spawn_supervisor(supervisor_argv)

        if use_tui:
            monitor_proc = _spawn_monitor_if_present(
                state_dir=layout.state_root,
                chain_path=layout.audit_path,
                anchor_path=layout.anchor_path,
                run_id=layout.run_id,
            )

        if threading.current_thread() is threading.main_thread():

            def handle_sigint(_signum: int, _frame: object) -> None:
                _forward_interrupt(supervisor_proc)

            previous_handler = signal.signal(signal.SIGINT, handle_sigint)
            installed_handler = True

        while True:
            try:
                exit_code = supervisor_proc.wait(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                if use_tui and monitor_proc is None:
                    now = time.monotonic()
                    if now - last_status_at >= 1.0:
                        last_status_at = now
                        print(
                            format_status_line(
                                layout.run_id,
                                layout.heartbeat_path,
                                layout.audit_path,
                            ),
                            flush=True,
                        )
            except KeyboardInterrupt:
                _forward_interrupt(supervisor_proc)
    finally:
        if installed_handler:
            signal.signal(signal.SIGINT, cast(Any, previous_handler))
        if monitor_proc is not None and monitor_proc.poll() is None:
            monitor_proc.terminate()
            try:
                monitor_proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                monitor_proc.kill()
                monitor_proc.wait(timeout=2.0)
        if console_log_file is not None:
            console_log_file.close()

    write_run_summary(
        run_id=layout.run_id,
        run_state_dir=layout.run_state,
        chain_path=layout.audit_path,
        anchor_path=layout.anchor_path,
        staging_dir=layout.staging_root,
        exit_code=int(exit_code),
    )
    summary = format_completion_summary(
        layout.run_id,
        layout.audit_path,
        layout.anchor_path,
        int(exit_code),
    )
    print(summary, flush=True)
    return int(exit_code)


__all__ = ["run_launcher", "sanitize_trigger"]

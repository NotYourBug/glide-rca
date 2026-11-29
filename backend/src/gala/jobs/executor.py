"""Supervise one fixed Windows stage and collect its bounded metadata."""

import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from . import child, windows_job
from .windows_job import job_name

__all__ = ["ExecutionError", "execute", "job_name", "reap"]

_THREAD_VARIABLES = ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "BLIS_NUM_THREADS",
                     "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS")


class ExecutionError(RuntimeError):
    def __init__(self, code: str, metrics: dict | None = None):
        super().__init__(code)
        self.code = code
        self.metrics = metrics if metrics is not None else {}


def reap(name: str) -> None:
    try:
        windows_job.reap(name)
    except (OSError, ValueError) as error:
        raise ExecutionError("execution_blocked") from error


def _child_args(path):
    return ["-m", "gala.jobs.child", str(path)]


def _start(path, *, agent=False):
    env = dict(os.environ, **dict.fromkeys(_THREAD_VARIABLES, "1"))
    if not agent:
        env.pop("DEEPSEEK_API_KEY", None)
    python = sys._base_executable
    if os.path.normcase(python) != os.path.normcase(sys.executable):
        # As in CPython's Windows multiprocessing, bypass the venv relay but retain its packages.
        env["__PYVENV_LAUNCHER__"] = sys.executable
    return subprocess.Popen(
        [python, "-P", *_child_args(path)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, shell=False, close_fds=True, bufsize=0,
        creationflags=subprocess.CREATE_NO_WINDOW, env=env,
    )


def _require_current(deadline, alive, metrics):
    if time.monotonic() >= deadline:
        raise ExecutionError("deadline_exceeded", metrics)
    if not alive():
        raise ExecutionError("execution_revoked", metrics)
    if time.monotonic() >= deadline:
        raise ExecutionError("deadline_exceeded", metrics)


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _result(job):
    from ..artifacts import ANALYSIS_FILES
    from ..snapshot import _safe_path

    operation = job["operation"]
    data = child.read_json(_safe_path(job["result_path"]), child.RESULT_LIMIT)
    sid = data["snapshot_id"]
    if (data["operation"] != operation or not isinstance(sid, str) or not re.fullmatch(r"[a-f0-9-]{1,64}", sid)
            or not _digest(data["content_digest"]) or not _digest(data["manifest_sha256"])
            or type(data["quality_degraded"]) is not bool):
        raise ValueError("Invalid result identity metadata")
    expected = job.get("manifest_sha256")
    if expected is not None and data["manifest_sha256"] != expected:
        raise ValueError("Invalid result manifest hash")
    common = {"operation", "relative_path", "snapshot_id", "content_digest", "manifest_sha256", "quality_degraded"}
    if operation == "diagnose":
        files = data["files"]
        tops = data["top_candidates"]
        if (data["relative_path"] != "." or data["status"] not in {"provisional", "insufficient_evidence"}
                or not isinstance(data["execution_id"], str) or not re.fullmatch(r"[0-9a-f]{32}", data["execution_id"])
                or not isinstance(tops, list) or len(tops) > 5 or any(not isinstance(name, str) for name in tops)
                or set(files) != set(child.REPORT_FILES)
                or any(set(item) != {"sha256", "bytes"} or type(item["bytes"]) is not int or item["bytes"] < 0
                       or not _digest(item["sha256"]) for item in files.values())
                or sum(item["bytes"] for item in files.values()) > job["quota_bytes"]):
            raise ValueError("Invalid report result metadata")
        expected_keys = common | {"files", "status", "execution_id", "top_candidates"}
    elif operation == "agent":
        files = data["files"]
        tops = data["top_candidates"]
        if (data["relative_path"] != "." or data["status"] not in {
                "supported", "provisional", "insufficient_evidence"}
                or data["model_status"] not in {"success", "no_candidates", "baseline_fallback", "budget_blocked"}
                or not isinstance(tops, list) or len(tops) > 6 or type(data["partial"]) is not bool
                or set(files) != set(ANALYSIS_FILES)
                or any(set(item) != {"sha256", "bytes"} or type(item["bytes"]) is not int or item["bytes"] < 0
                       or not _digest(item["sha256"]) for item in files.values())
                or sum(item["bytes"] for item in files.values()) > job["quota_bytes"]):
            raise ValueError("Invalid analysis result metadata")
        expected_keys = common | {"files", "status", "model_status", "top_candidates", "partial"}
    else:
        expected_path = sid if operation == "collect" else "."
        if (data["relative_path"] != expected_path or type(data["all_sources_unavailable"]) is not bool
                or not isinstance(data["incident"], dict) or not isinstance(data["window"], dict)):
            raise ValueError("Invalid snapshot result metadata")
        expected_keys = common | {"incident", "window", "all_sources_unavailable"}
    if set(data) != expected_keys:
        raise ValueError("Unexpected stage result metadata")
    return data


def _run(job_file, job, handle, deadline, alive):
    start = time.monotonic()
    metrics = {}
    stop_requested = None
    stop_error = None
    watchdog = None

    def stop_at_deadline():
        nonlocal stop_requested, stop_error
        stop_requested = time.monotonic()
        metrics["stop_delay_seconds"] = max(0, stop_requested - deadline)
        try:
            handle.stop()
        except OSError as error:
            stop_error = error
        finally:
            metrics["cleanup_seconds"] = time.monotonic() - stop_requested

    try:
        process = _start(job_file, agent=job["operation"] == "agent" and not job["agent"]["data"]["mock"])
    except OSError as error:
        raise ExecutionError("execution_unavailable", metrics) from error
    bound = False
    try:
        try:
            handle.attach(process)
            bound = True
            from ..snapshot import _write

            _write(job_file.with_suffix(".pid"), str(process.pid).encode("ascii"))
            # A blocked lease read must not postpone the OS stop request.
            timer = threading.Timer(max(0, deadline - time.monotonic()), stop_at_deadline)
            try:
                timer.start()
            except RuntimeError as error:
                raise ExecutionError("execution_unavailable", metrics) from error
            watchdog = timer
            _require_current(deadline, alive, metrics)
            process.stdin.write(b"\x01")
            process.stdin.close()
        except OSError as error:
            _require_current(deadline, alive, metrics)
            raise ExecutionError("execution_unavailable", metrics) from error
        while True:
            _require_current(deadline, alive, metrics)
            if handle.memory_limit_reached():
                raise ExecutionError("resource_limit", metrics)
            code = process.poll()
            if code is not None and not handle.active():
                break
            time.sleep(min(0.25, max(0, deadline - time.monotonic())))
        if code:
            raise ExecutionError(child.EXIT_CODES.get(code, "execution_failed"), metrics)
        try:
            result = _result(job)
        except (OSError, ValueError, AttributeError, KeyError, TypeError) as error:
            raise ExecutionError("artifact_corrupt", metrics) from error
        _require_current(deadline, alive, metrics)
    except ExecutionError as error:
        if error.code == "deadline_exceeded":
            metrics.setdefault("stop_delay_seconds", max(0, time.monotonic() - deadline))
        raise
    except OSError as error:
        raise ExecutionError("execution_blocked", metrics) from error
    finally:
        cleanup_start = time.monotonic()
        try:
            if watchdog is not None:
                watchdog.cancel()
                watchdog.join()
            if stop_requested is not None:
                cleanup_start = stop_requested
                if stop_error is not None:
                    raise stop_error
            elif bound:
                handle.stop()
            if not process.stdin.closed:
                process.stdin.close()
            process.wait(timeout=max(0, windows_job.CLEANUP_SECONDS - (time.monotonic() - cleanup_start)))
            metrics["peak_job_bytes"] = handle.peak_bytes()
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ExecutionError("execution_blocked", metrics) from error
        finally:
            metrics["elapsed_seconds"] = cleanup_start - start
            metrics.setdefault("cleanup_seconds", time.monotonic() - cleanup_start)
    _require_current(deadline, alive, metrics)
    return {**result, **metrics}


def execute(job_file: Path, job_name: str, deadline: float, alive: Callable[[], bool]) -> dict:
    """Run a stage with its pre-registered name and absolute monotonic deadline."""
    _require_current(deadline, alive, {})
    try:
        job_file = Path(job_file).absolute()
        job = child.read_job(job_file)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ExecutionError("execution_failed") from error
    try:
        handle = windows_job.WindowsJob(job_name)
    except FileExistsError as error:
        raise ExecutionError("execution_blocked") from error
    except (OSError, ValueError) as error:
        raise ExecutionError("execution_unavailable") from error
    with handle:
        _require_current(deadline, alive, {})
        return _run(job_file, job, handle, deadline, alive)

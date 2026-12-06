"""Run learner code in a Vercel Sandbox microVM instead of on the backend.

Vercel's function runtime refuses ``prctl``, so the kernel layers in
``sandbox_guard`` never switch on there, and the in-process checks alone cannot
stop every raw-memory trick numpy allows. A Vercel Sandbox is a separate
Firecracker microVM per run: it is created from a snapshot that already holds
Python, numpy, Qiskit, Aer and matplotlib, has no network at all, and is destroyed
after the run. Inside it the usual worker runs, and its kernel filter works.

Used only when ``QI_SANDBOX_SNAPSHOT`` names a snapshot (see
``scripts/build_sandbox_snapshot.py``). If the sandbox cannot be used, learners
get a plain message: the code never falls back to running on the backend.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading

logger = logging.getLogger(__name__)

SNAPSHOT_ENV = "QI_SANDBOX_SNAPSHOT"
# Where scripts/build_sandbox_snapshot.py installs Python's packages in the snapshot.
SANDBOX_PYTHON = "/vercel/qi/bin/python"
SANDBOX_MPLCONFIGDIR = "/vercel/mpl"
# Vercel Hobby allows 10 sandboxes at once; leave room for the snapshot builder.
MAX_PARALLEL = 8
BUSY_WAIT_SECONDS = 10.0
_slots = threading.BoundedSemaphore(MAX_PARALLEL)

_WORKER_FILES = ("__init__.py", "notebook_engine.py", "sandbox_guard.py")
_CORE_DIR = os.path.dirname(os.path.abspath(__file__))

BUSY = "The code runner is busy right now. Please try again in a few seconds."
UNAVAILABLE = "The code runner is unavailable right now. Please try again in a minute."

# Runs inside the sandbox with the payload on stdin. It writes the worker's files,
# runs the worker exactly as the backend would locally, and prints one JSON
# envelope. Only standard library, so it starts fast.
BOOTSTRAP = r'''
import json, os, stat, subprocess, sys, tempfile
p = json.load(sys.stdin)
code_dir = tempfile.mkdtemp(prefix="qi-code-")
run_dir = tempfile.mkdtemp(prefix="qi-sandbox-")
for rel, text in p["files"].items():
    path = os.path.join(code_dir, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": run_dir, "TMPDIR": run_dir,
       "LANG": "C.UTF-8", "PYTHONPATH": code_dir, "PYTHONDONTWRITEBYTECODE": "1", **p["env"]}
result_path = os.path.join(run_dir, "result.json")
out = {"result": None, "timeout": False, "crash": ""}
with tempfile.TemporaryFile() as err:
    try:
        subprocess.run([sys.executable, "-m", "backend.core.notebook_engine", result_path, str(p["timeout"])],
                       input=p["code"], text=True, stdout=subprocess.DEVNULL, stderr=err,
                       cwd=run_dir, env=env, timeout=p["timeout"])
    except subprocess.TimeoutExpired:
        out["timeout"] = True
    try:
        fd = os.open(result_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with open(fd, encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if stat.S_ISREG(info.st_mode) and info.st_size <= p["max_bytes"]:
                out["result"] = handle.read()
    except OSError:
        pass
    if out["result"] is None and not out["timeout"]:
        end = err.seek(0, os.SEEK_END)
        err.seek(max(0, end - 8000))
        out["crash"] = err.read().decode("utf-8", "replace").strip()[-2000:]
sys.stdout.write(json.dumps(out))
'''


def configured() -> bool:
    return bool(os.environ.get(SNAPSHOT_ENV, "").strip())


def missing_snapshot() -> dict:
    from backend.core.notebook_engine import _failure

    logger.error("%s is not set, so learner code is refused on Vercel", SNAPSHOT_ENV)
    return _failure(UNAVAILABLE)


@contextlib.contextmanager
def request_headers(headers):
    """Offer this request's headers to the SDK, which signs in with ``x-vercel-oidc-token``."""
    try:
        from vercel.headers import HeadersContext
    except ImportError:  # pragma: no cover - SDK not installed (local without it)
        yield
        return
    with HeadersContext(dict(headers)).use():
        yield


def _payload(code: str, timeout: float) -> bytes:
    from backend.core.notebook_engine import MAX_RESULT_BYTES, _SINGLE_THREAD_ENV

    files = {}
    for name in _WORKER_FILES:
        with open(os.path.join(_CORE_DIR, name), encoding="utf-8") as handle:
            files[f"backend/core/{name}"] = handle.read()
    env = {**_SINGLE_THREAD_ENV, "MPLCONFIGDIR": SANDBOX_MPLCONFIGDIR}
    return json.dumps({"files": files, "code": code, "timeout": timeout, "env": env,
                       "max_bytes": MAX_RESULT_BYTES}).encode()


def _run_in_sandbox(payload: bytes, timeout: float) -> bytes:
    """The only code that talks to Vercel: one fresh, offline microVM per run."""
    from vercel.sandbox import NetworkPolicy, SandboxResources, SnapshotSource
    from vercel.sandbox import sync as sandbox

    box = sandbox.create_sandbox(
        source=SnapshotSource(snapshot_id=os.environ[SNAPSHOT_ENV].strip()),
        network_policy=NetworkPolicy.deny_all(),
        resources=SandboxResources(vcpus=1, memory=2048),
        # A backstop: the microVM stops itself even if the destroy below never happens.
        execution_time_limit=timeout + 20,
    )
    try:
        done = box.run_command(SANDBOX_PYTHON, ["-c", BOOTSTRAP], input=payload,
                               kill_after=timeout + 15, capture_output=True)
        return done.stdout
    finally:
        # Destroying takes about 3 s; the learner should not wait for it.
        threading.Thread(target=_destroy, args=(box,), daemon=True).start()


def _destroy(box) -> None:
    try:
        box.__exit__(None, None, None)  # the SDK's managed cleanup: stop and destroy
    except Exception as error:  # the time limit above still stops it
        logger.warning("could not destroy a vercel sandbox: %s", type(error).__name__)


def _from_envelope(stdout: bytes, timeout: float) -> dict:
    from backend.core import notebook_engine as engine

    unreadable = engine._failure("The sandbox returned an unreadable result.")
    if len(stdout) > engine.MAX_RESULT_BYTES * 2:
        return engine._failure("The program's output was too large to return.")
    try:
        envelope = json.loads(stdout)
    except ValueError:
        return unreadable
    if not isinstance(envelope, dict):
        return unreadable
    if envelope.get("timeout") is True:
        return engine._timeout_failure(timeout)
    result = envelope.get("result")
    if isinstance(result, str):
        try:
            return engine._result_from_data(json.loads(result))
        except ValueError:
            return unreadable
    crash = envelope.get("crash")
    detail = crash[-engine.CRASH_DETAIL_CHARS:] if isinstance(crash, str) else ""
    return engine._failure("The sandbox process exited unexpectedly (possibly out of memory).\n" + detail)


def run(code: str, timeout: float) -> dict:
    """Run already-validated code in a Vercel Sandbox and return the worker's result."""
    from backend.core.notebook_engine import _failure

    if not _slots.acquire(timeout=BUSY_WAIT_SECONDS):
        return _failure(BUSY)
    try:
        stdout = _run_in_sandbox(_payload(code, timeout), timeout)
    except Exception as error:  # the SDK, the network, a quota: never run it here instead
        logger.warning("vercel sandbox failed: %s: %s", type(error).__name__, str(error)[:300])
        return _failure(UNAVAILABLE)
    finally:
        _slots.release()
    return _from_envelope(stdout, timeout)

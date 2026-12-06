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
# Vercel Hobby allows 10 sandboxes at once across every backend instance. Each
# slot is held until its sandbox is destroyed, so this counts live microVMs.
MAX_PARALLEL = 6
BUSY_WAIT_SECONDS = 10.0
_slots = threading.BoundedSemaphore(MAX_PARALLEL)

_WORKER_FILES = ("__init__.py", "notebook_engine.py", "sandbox_guard.py")
_CORE_DIR = os.path.dirname(os.path.abspath(__file__))

# How much of a failed bootstrap's stderr is kept for the log.
STDERR_TAIL_BYTES = 2000
# The backend's own Vercel project and team. Not secrets; they pin which OIDC
# tokens are accepted, so a forged x-vercel-oidc-token header is never used.
EXPECTED_PROJECT_ID = os.environ.get("VERCEL_PROJECT_ID") or "prj_RF9t5XWbVF2E7lze4rFXVGsb9bAP"
EXPECTED_OWNER_ID = os.environ.get("VERCEL_TEAM_ID") or "team_GALf7zuXlM5kc4I8zsalPRRw"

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
out = {"result": None, "timeout": False, "too_large": False, "crash": ""}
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
            if not stat.S_ISREG(info.st_mode):
                pass
            elif info.st_size > p["max_bytes"]:
                out["too_large"] = True
            else:
                out["result"] = handle.read()
    except (OSError, ValueError):
        pass
    if out["result"] is None and not out["timeout"] and not out["too_large"]:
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


def _verified(token: str) -> bool:
    """Whether Vercel signed this OIDC token for this backend project and team."""
    try:
        from vercel.oidc import verify_vercel_oidc_token

        verify_vercel_oidc_token(token, project_id=EXPECTED_PROJECT_ID, owner_id=EXPECTED_OWNER_ID)
        return True
    except Exception as error:  # a forged, expired or foreign token, or no key yet
        logger.warning("ignored an OIDC token that did not verify: %s", type(error).__name__)
        return False


@contextlib.contextmanager
def request_headers(headers):
    """Give the SDK this request's Vercel OIDC token, and nothing else, once it verifies.

    The SDK signs in with ``x-vercel-oidc-token`` and caches tokens process-wide
    without checking them, so a client-sent header must never reach it unchecked.
    """
    if not configured():
        yield
        return
    from vercel.headers import HeadersContext

    getlist = getattr(headers, "getlist", None)
    tokens = getlist("x-vercel-oidc-token") if getlist else [headers.get("x-vercel-oidc-token")]
    token = next((value for value in tokens if value and _verified(value)), None)
    with HeadersContext({"x-vercel-oidc-token": token} if token else {}).use():
        yield


class _Capped:
    """A write-only stream for the SDK that keeps at most ``limit`` bytes.

    ``keep="head"`` keeps the start (and notes an overflow); ``keep="tail"`` the end.
    """

    def __init__(self, limit: int, keep: str = "head"):
        self.limit, self.keep, self.size, self.overflow = limit, keep, 0, False
        self.data = bytearray()

    def write(self, chunk: bytes) -> int:
        self.size += len(chunk)
        if self.keep == "tail":
            self.data = (self.data + chunk)[-self.limit:]
        elif len(self.data) + len(chunk) <= self.limit:
            self.data += chunk
        else:
            self.overflow = True
        return len(chunk)

    def flush(self) -> None:
        pass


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
    """The only code that talks to Vercel: one fresh, offline microVM per run.

    The caller's slot is handed to the teardown thread, which releases it once the
    sandbox is gone; if creation fails the slot is released here.
    """
    from vercel.sandbox import NetworkPolicy, SandboxResources, SnapshotSource
    from vercel.sandbox import sync as sandbox

    try:
        box = sandbox.create_sandbox(
            source=SnapshotSource(snapshot_id=os.environ[SNAPSHOT_ENV].strip()),
            network_policy=NetworkPolicy.deny_all(),
            resources=SandboxResources(vcpus=1, memory=2048),
            # A backstop: the microVM stops itself even if the destroy below never happens.
            execution_time_limit=timeout + 20,
        )
    except BaseException:
        _slots.release()
        raise
    stdout, stderr = _Capped(_max_stdout_bytes()), _Capped(STDERR_TAIL_BYTES, keep="tail")
    try:
        done = box.run_command(SANDBOX_PYTHON, ["-c", BOOTSTRAP], input=payload,
                               kill_after=timeout + 15, stdout=stdout, stderr=stderr)
    finally:
        # Destroying takes about 3 s; the learner should not wait for it.
        threading.Thread(target=_destroy, args=(box,), daemon=True).start()
    if done.returncode or stdout.overflow:
        logger.warning("vercel sandbox bootstrap: exit %s, %s bytes out, stderr tail: %s",
                       done.returncode, stdout.size, bytes(stderr.data).decode("utf-8", "replace")[-500:])
    return b"" if stdout.overflow else bytes(stdout.data)


def _max_stdout_bytes() -> int:
    from backend.core.notebook_engine import MAX_RESULT_BYTES

    return 2 * MAX_RESULT_BYTES  # the result, escaped once more inside the envelope


def _destroy(box) -> None:
    try:
        box.__exit__(None, None, None)  # the SDK's managed cleanup: stop and destroy
    except Exception as error:  # the time limit above still stops it
        logger.warning("could not destroy a vercel sandbox: %s", type(error).__name__)
    finally:
        _slots.release()


def _from_envelope(stdout: bytes, timeout: float) -> dict:
    from backend.core import notebook_engine as engine

    unreadable = engine._failure("The sandbox returned an unreadable result.")
    too_large = engine._failure("The program's output was too large to return.")
    if len(stdout) > _max_stdout_bytes():
        return too_large
    try:
        envelope = json.loads(stdout)
    except ValueError:
        return unreadable
    if not isinstance(envelope, dict):
        return unreadable
    if envelope.get("timeout") is True:
        return engine._timeout_failure(timeout)
    if envelope.get("too_large") is True:
        return too_large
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
        payload = _payload(code, timeout)
    except BaseException:
        _slots.release()
        raise
    try:
        stdout = _run_in_sandbox(payload, timeout)  # releases the slot when the VM is gone
    except Exception as error:  # the SDK, the network, a quota: never run it here instead
        logger.warning("vercel sandbox failed: %s: %s", type(error).__name__, str(error)[:300])
        return _failure(UNAVAILABLE)
    return _from_envelope(stdout, timeout)

"""Learner code on Vercel runs in a Vercel Sandbox microVM, never on the backend itself.

The SDK is replaced by a fake whose "sandbox" runs the real bootstrap script in a
local process, so these tests exercise everything except Vercel's own service.
"""

import json
import subprocess
import sys
import threading
import time

import pytest
from vercel.sandbox import NetworkPolicy

from backend.core import notebook_engine, vercel_sandbox
from backend.core.notebook_engine import execute_notebook_code

BELL = (
    "from qiskit import QuantumCircuit, transpile\n"
    "from qiskit_aer import AerSimulator\n"
    "qc = QuantumCircuit(2)\nqc.h(0)\nqc.cx(0, 1)\nqc.measure_all()\n"
    "sim = AerSimulator()\n"
    "print(sorted(sim.run(transpile(qc, sim), shots=50).result().get_counts()))\n"
)


def run_bootstrap_locally(payload: bytes, timeout: float) -> bytes:
    """What the sandbox does: run the bootstrap with the payload on stdin."""
    done = subprocess.run(
        [sys.executable, "-c", vercel_sandbox.BOOTSTRAP], input=payload, capture_output=True, timeout=timeout + 15
    )
    assert done.returncode == 0, done.stderr.decode()
    return done.stdout


@pytest.fixture(autouse=True)
def roomy_slots(monkeypatch):
    # The real _run_in_sandbox hands each slot to its teardown thread; the fakes
    # below do not, so give every test plenty.
    monkeypatch.setattr(vercel_sandbox, "_slots", threading.Semaphore(1000))


@pytest.fixture
def fake_sandbox(monkeypatch):
    calls = []

    def fake(payload, timeout):
        calls.append(json.loads(payload))
        return run_bootstrap_locally(payload, timeout)

    monkeypatch.setenv(vercel_sandbox.SNAPSHOT_ENV, "snap_test")
    monkeypatch.setattr(vercel_sandbox, "_run_in_sandbox", fake)
    return calls


def test_without_a_snapshot_the_local_worker_is_used(monkeypatch):
    monkeypatch.delenv(vercel_sandbox.SNAPSHOT_ENV, raising=False)
    monkeypatch.setattr(vercel_sandbox, "_run_in_sandbox", lambda *a: pytest.fail("sandbox used"))
    assert execute_notebook_code("print(2 + 2)")["stdout"].strip() == "4"


def test_with_a_snapshot_learner_code_runs_in_the_sandbox(fake_sandbox, monkeypatch):
    monkeypatch.setattr(notebook_engine, "_run_in_worker", lambda *a: pytest.fail("ran on the backend"))
    result = execute_notebook_code(BELL)
    assert result["success"], result["error"]
    assert result["stdout"].strip() == "['00', '11']"
    [payload] = fake_sandbox
    assert payload["code"] == BELL
    assert set(payload["files"]) == {
        "backend/core/__init__.py", "backend/core/notebook_engine.py", "backend/core/sandbox_guard.py",
    }


def test_figures_come_back_from_the_sandbox(fake_sandbox):
    if notebook_engine.plt is None:
        pytest.skip("matplotlib not installed")
    result = execute_notebook_code("plt.plot([0, 1], [1, 0])\n")
    assert result["success"], result["error"]
    assert result["figures"][0].startswith(b"\x89PNG")


def test_code_is_still_checked_before_it_is_sent(fake_sandbox):
    result = execute_notebook_code("from numpy import __builtins__ as b\n")
    assert result["success"] is False
    assert "Security Restriction" in result["error"]
    assert fake_sandbox == []


def test_a_timeout_inside_the_sandbox_is_reported_plainly(fake_sandbox):
    result = execute_notebook_code("while True:\n    pass\n", timeout=1)
    assert result["success"] is False
    assert result["error"].startswith("Timeout")


def test_a_crash_inside_the_sandbox_reports_its_tail(monkeypatch):
    envelope = {"result": None, "timeout": False, "crash": "x" * 9000 + "MemoryError"}
    monkeypatch.setenv(vercel_sandbox.SNAPSHOT_ENV, "snap_test")
    monkeypatch.setattr(vercel_sandbox, "_run_in_sandbox", lambda *a: json.dumps(envelope).encode())
    result = execute_notebook_code("print(1)")
    assert result["success"] is False
    assert result["error"].endswith("MemoryError")
    assert len(result["error"]) < 2500


@pytest.mark.parametrize(
    "stdout",
    [b"", b"not json", b"[1, 2]", json.dumps({"result": "{\"success\": \"yes\"}"}).encode(), b"x" * (13 * 1024 ** 2)],
)
def test_anything_odd_from_the_sandbox_is_refused(monkeypatch, stdout):
    monkeypatch.setenv(vercel_sandbox.SNAPSHOT_ENV, "snap_test")
    monkeypatch.setattr(vercel_sandbox, "_run_in_sandbox", lambda *a: stdout)
    result = execute_notebook_code("print(1)")
    assert result["success"] is False


def test_when_the_sandbox_service_fails_code_never_runs_on_the_backend(monkeypatch, caplog):
    def broken(*args):
        raise ConnectionError("quota exceeded")

    monkeypatch.setenv(vercel_sandbox.SNAPSHOT_ENV, "snap_test")
    monkeypatch.setattr(vercel_sandbox, "_run_in_sandbox", broken)
    monkeypatch.setattr(notebook_engine, "_run_in_worker", lambda *a: pytest.fail("fell back to the backend"))
    with caplog.at_level("WARNING", logger="backend.core.vercel_sandbox"):
        result = execute_notebook_code("print(1)")
    assert result["success"] is False
    assert "try again" in result["error"]
    assert "quota exceeded" not in result["error"]  # details go to the log, not to learners
    assert any("ConnectionError" in r.getMessage() for r in caplog.records)


def test_too_many_runs_at_once_get_a_busy_message(monkeypatch):
    monkeypatch.setenv(vercel_sandbox.SNAPSHOT_ENV, "snap_test")
    monkeypatch.setattr(vercel_sandbox, "_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(vercel_sandbox, "BUSY_WAIT_SECONDS", 0.1)
    vercel_sandbox._slots.acquire()
    try:
        result = execute_notebook_code("print(1)")
    finally:
        vercel_sandbox._slots.release()
    assert result["success"] is False
    assert "busy" in result["error"]


def test_the_kernel_guard_report_from_the_sandbox_reaches_the_log(fake_sandbox, monkeypatch):
    notebook_engine.KERNEL_GUARD = {}
    assert execute_notebook_code("print(1)")["success"]
    assert set(notebook_engine.KERNEL_GUARD) == {"seccomp", "landlock"}


def test_only_a_verified_oidc_token_reaches_the_sdk(monkeypatch):
    from starlette.datastructures import Headers
    from vercel.headers import get_headers

    monkeypatch.setenv(vercel_sandbox.SNAPSHOT_ENV, "snap_test")
    monkeypatch.setattr(vercel_sandbox, "_verified", lambda token: token == "signed-by-vercel")
    # A client's forged header comes first; Vercel's own one second.
    both = Headers(raw=[(b"x-vercel-oidc-token", b"forged"), (b"x-vercel-oidc-token", b"signed-by-vercel"),
                        (b"cookie", b"qi_session=secret")])
    with vercel_sandbox.request_headers(both):
        assert dict(get_headers()) == {"x-vercel-oidc-token": "signed-by-vercel"}
    with vercel_sandbox.request_headers(Headers({"x-vercel-oidc-token": "forged"})):
        assert dict(get_headers()) == {}
    assert get_headers() is None


def test_a_forged_oidc_token_does_not_verify():
    import base64 as b64

    def part(data):
        return b64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    forged = ".".join([part({"alg": "none"}), part({"exp": 4102444800, "project_id": "prj_attacker"}), ""])
    assert vercel_sandbox._verified(forged) is False


def test_each_run_gets_an_offline_microvm_and_is_not_kept_waiting_for_its_teardown(monkeypatch):
    from vercel.sandbox import sync as sdk

    created, destroyed = {}, threading.Event()

    class FakeBox:
        def run_command(self, command, args, **options):
            created["command"] = (command, args[0], options["kill_after"])
            options["stdout"].write(b"{}")

            class Done:
                returncode = 0

            return Done()

        def __exit__(self, *exc):
            time.sleep(1)  # destroying a real sandbox takes seconds
            destroyed.set()

    def fake_create(**options):
        created.update(options)
        return FakeBox()

    monkeypatch.setenv(vercel_sandbox.SNAPSHOT_ENV, " snap_test ")
    monkeypatch.setattr(sdk, "create_sandbox", fake_create)
    monkeypatch.setattr(vercel_sandbox, "_slots", threading.BoundedSemaphore(1))
    vercel_sandbox._slots.acquire()  # what run() does before calling it
    started = time.perf_counter()
    assert vercel_sandbox._run_in_sandbox(b"{}", 15) == b"{}"
    assert time.perf_counter() - started < 0.5
    assert created["source"].snapshot_id == "snap_test"
    assert created["network_policy"] == NetworkPolicy.deny_all()
    assert created["execution_time_limit"] == 35
    assert created["command"] == (vercel_sandbox.SANDBOX_PYTHON, "-c", 30)
    assert destroyed.wait(5)
    # The slot is free again only once the microVM is gone.
    assert vercel_sandbox._slots.acquire(timeout=2)


def test_on_vercel_without_a_snapshot_code_is_refused_not_run_on_the_backend(monkeypatch, caplog):
    monkeypatch.delenv(vercel_sandbox.SNAPSHOT_ENV, raising=False)
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setattr(notebook_engine, "_run_in_worker", lambda *a: pytest.fail("ran on the backend"))
    with caplog.at_level("ERROR", logger="backend.core.vercel_sandbox"):
        result = execute_notebook_code("print(1)")
    assert result["success"] is False
    assert "try again" in result["error"]
    assert any(vercel_sandbox.SNAPSHOT_ENV in r.getMessage() for r in caplog.records)


def test_output_streams_are_capped_while_they_arrive():
    head = vercel_sandbox._Capped(10)
    for _ in range(5):
        head.write(b"abcd")
    assert (bytes(head.data), head.overflow, head.size) == (b"abcdabcd", True, 20)
    tail = vercel_sandbox._Capped(6, keep="tail")
    tail.write(b"0123456789")
    assert bytes(tail.data) == b"456789"


def test_a_flooding_sandbox_is_refused_without_keeping_its_output(monkeypatch):
    from vercel.sandbox import sync as sdk

    class FloodBox:
        def run_command(self, command, args, **options):
            for _ in range(40):
                options["stdout"].write(b"x" * 1024 ** 2)

            class Done:
                returncode = 0

            return Done()

        def __exit__(self, *exc):
            pass

    monkeypatch.setenv(vercel_sandbox.SNAPSHOT_ENV, "snap_test")
    monkeypatch.setattr(sdk, "create_sandbox", lambda **o: FloodBox())
    monkeypatch.setattr(notebook_engine, "MAX_RESULT_BYTES", 1024 ** 2)
    result = execute_notebook_code("print(1)")
    assert result["success"] is False


def test_an_oversized_result_in_the_sandbox_says_so(monkeypatch):
    envelope = {"result": None, "timeout": False, "too_large": True, "crash": ""}
    monkeypatch.setenv(vercel_sandbox.SNAPSHOT_ENV, "snap_test")
    monkeypatch.setattr(vercel_sandbox, "_run_in_sandbox", lambda *a: json.dumps(envelope).encode())
    assert "too large" in execute_notebook_code("print(1)")["error"]


def test_a_failed_sandbox_creation_frees_its_slot(monkeypatch):
    from vercel.sandbox import sync as sdk

    def refuse(**options):
        raise ConnectionError("over quota")

    monkeypatch.setenv(vercel_sandbox.SNAPSHOT_ENV, "snap_test")
    monkeypatch.setattr(sdk, "create_sandbox", refuse)
    monkeypatch.setattr(vercel_sandbox, "_slots", threading.BoundedSemaphore(1))
    for _ in range(3):
        assert "unavailable" in execute_notebook_code("print(1)")["error"]


def test_a_busy_sandbox_on_the_reference_run_is_not_remembered(monkeypatch):
    from backend.core import exercise_checker

    solution = "from qiskit import QuantumCircuit\nqc = QuantumCircuit(1)\nqc.h(0)\n"
    task = {"solution": solution, "match": "state"}
    real_run = exercise_checker.run_and_inspect
    calls = {"reference": 0}

    def flaky(code):
        if code == solution:
            calls["reference"] += 1
            if calls["reference"] == 1:
                return {"ok": False, "error": vercel_sandbox.BUSY, "stdout": ""}
        return real_run(code)

    monkeypatch.setattr(exercise_checker, "run_and_inspect", flaky)
    monkeypatch.setattr(exercise_checker, "_REFERENCES", {})
    learner = solution + "# my answer\n"
    first = exercise_checker.check_code_task(learner, task)
    assert first["passed"] is False
    assert first["message"] == vercel_sandbox.BUSY  # the real reason, not "the reference failed"
    assert exercise_checker.check_code_task(learner, task)["passed"] is True
    assert exercise_checker.check_code_task(learner, task)["passed"] is True
    assert calls["reference"] == 2  # retried once, then remembered

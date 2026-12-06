"""While code runs in Vercel Sandboxes (a monthly quota), each learner's runs are limited."""

import json

from fastapi.testclient import TestClient
import pytest

from backend.auth.store import engine_for
from backend.core import vercel_sandbox
from backend.main import app
from backend.routers import execute as execute_router

ORIGIN = "http://localhost:3000"
PROXY_KEY = "proxy-test-key-0123456789abcdef"
OK = json.dumps({"result": json.dumps({"success": True, "stdout": "1\n", "stderr": "", "error": None, "figures": []})})


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_DATABASE_URL", f"sqlite:///{tmp_path}/runs.sqlite3")
    monkeypatch.setenv("AUTH_JWT_SECRET", "run-limit-test-only-key-at-least-32-characters")
    monkeypatch.setenv("AUTH_FRONTEND_URL", ORIGIN)
    monkeypatch.setenv("FEEDBACK_PROXY_KEY", PROXY_KEY)
    for key in ["VERCEL", "APP_ENV", "TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN"]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(vercel_sandbox.SNAPSHOT_ENV, "snap_test")
    monkeypatch.setattr(vercel_sandbox, "_run_in_sandbox", lambda *a: OK.encode())
    monkeypatch.setattr(execute_router, "RUNS_PER_LEARNER", 3)
    monkeypatch.setattr(execute_router, "DIRECT_RUNS", 4)
    with TestClient(app, headers={"Origin": ORIGIN}) as browser:
        yield browser
    engine_for.cache_clear()


def proxied(ip):
    return {"X-Learner-IP": ip, "X-Feedback-Proxy-Key": PROXY_KEY}


def test_each_learner_gets_their_own_run_limit(client):
    codes = [client.post("/execute", json={"code": "print(1)"}, headers=proxied("203.0.113.7")).status_code
             for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    assert client.post("/execute", json={"code": "print(1)"}, headers=proxied("198.51.100.2")).status_code == 200


def test_exercise_checks_count_towards_the_same_limit(client):
    for _ in range(3):
        assert client.post("/execute", json={"code": "print(1)"}, headers=proxied("203.0.113.9")).status_code == 200
    check = client.post("/course/exercise", json={"lesson_id": "superposition", "code": "qc = 1"},
                        headers=proxied("203.0.113.9"))
    assert check.status_code == 429


def test_callers_that_skip_the_proxy_share_one_small_cap(client):
    codes = [client.post("/execute", json={"code": "print(1)"}, headers={"X-Forwarded-For": f"192.0.2.{i}"}).status_code
             for i in range(5)]
    assert codes[-1] == 429


def test_without_the_sandbox_local_runs_are_not_limited(client, monkeypatch):
    monkeypatch.delenv(vercel_sandbox.SNAPSHOT_ENV)
    codes = {client.post("/execute", json={"code": "print(1)"}, headers=proxied("203.0.113.7")).status_code
             for _ in range(5)}
    assert codes == {200}

"""POST /course/exercise is anonymous and starts sandbox processes, so its load is capped."""
import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from backend.core.course_content import course_content
from backend.main import app
from backend.routers import course

RUNS_AT_ONCE = 2
LESSON_ID = next(lesson["id"] for lesson in course_content()["lessons"] if lesson.get("code_task"))


def _check(client):
    return client.post("/course/exercise", json={"lesson_id": LESSON_ID, "code": "x = 1"}).status_code


def test_exercise_checks_are_turned_away_when_busy(monkeypatch):
    started = threading.Semaphore(0)
    finish = threading.Event()

    def slow_check(code, task):
        started.release()
        finish.wait(10)
        return {"passed": False, "message": "", "stdout": ""}

    monkeypatch.setattr(course, "check_code_task", slow_check)
    with TestClient(app) as client, ThreadPoolExecutor(RUNS_AT_ONCE + 1) as pool:
        running = [pool.submit(_check, client) for _ in range(RUNS_AT_ONCE)]
        try:
            assert all(started.acquire(timeout=5) for _ in running)
            extra = pool.submit(_check, client).result(timeout=5)
        finally:
            finish.set()
        assert extra == 429
        assert [job.result() for job in running] == [200] * RUNS_AT_ONCE
        assert _check(client) == 200  # the slots are free again


def test_a_failed_check_gives_its_slot_back(monkeypatch):
    def broken_check(code, task):
        raise RuntimeError("checker failed")

    monkeypatch.setattr(course, "check_code_task", broken_check)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert [_check(client) for _ in range(RUNS_AT_ONCE + 1)] == [500] * (RUNS_AT_ONCE + 1)

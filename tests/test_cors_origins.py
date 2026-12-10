"""CORS must not grant credentialed access to arbitrary third-party origins."""

from fastapi.testclient import TestClient

from backend.main import app

client = TestClient(app)


def preflight(origin: str):
    return client.options(
        "/auth/me",
        headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
    )


def test_any_hf_space_is_not_trusted():
    # Anyone can publish a Hugging Face Space, so the whole domain must not be trusted.
    assert preflight("https://attacker.hf.space").headers.get("access-control-allow-origin") is None


def test_local_dev_origin_still_allowed():
    assert preflight("http://localhost:3000").headers.get("access-control-allow-origin") == "http://localhost:3000"

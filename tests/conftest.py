"""Tests run against a real server process, over real HTTP and a real MCP client."""

import os
import socket
import subprocess
import sys
import time

import httpx
import pytest


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start(app: str, port: int, env: dict) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", app, "--port", str(port), "--log-level", "warning"], env={**os.environ, **env, "PORT": str(port)}
    )
    for _ in range(100):
        try:
            httpx.get(f"http://127.0.0.1:{port}/healthz")
            return process
        except httpx.TransportError:
            time.sleep(0.2)
    process.kill()
    raise RuntimeError(f"{app} did not start")


def _env(tmp_path_factory, **extra) -> dict:
    db = tmp_path_factory.mktemp("db") / "test.db"
    # Set TEST_DATABASE_URL to an empty Postgres database to run the same tests there.
    return {
        "DATABASE_URL": os.getenv("TEST_DATABASE_URL", f"sqlite:///{db}"),
        "JWT_SECRET": "test-secret-test-secret-test-secret!",
        "LLM_API_KEY": "",
        "ORDER_SIM_SECONDS": "2,4,5,6",
        "CONFIRMATION_TTL_SECONDS": "600",
        **extra,
    }


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    """Twiggy with no LLM key: the rule-based planner answers."""
    port = _free_port()
    process = _start("app.main:app", port, _env(tmp_path_factory))
    yield f"http://127.0.0.1:{port}"
    process.kill()


@pytest.fixture(scope="session")
def llm_server(tmp_path_factory):
    """Twiggy talking to a scripted fake LLM."""
    fake_port, port = _free_port(), _free_port()
    fake = _start("tests.fake_llm:app", fake_port, {})
    process = _start(
        "app.main:app",
        port,
        _env(
            tmp_path_factory,
            LLM_API_KEY="fake",
            LLM_FIRST_TOKEN_SECONDS="1",
            LLM_MODELS="fake-a,fake-b",
            LLM_BASE_URL=f"http://127.0.0.1:{fake_port}/v1",
        ),
    )
    yield f"http://127.0.0.1:{port}"
    process.kill()
    fake.kill()

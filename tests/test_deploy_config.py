"""Deployment wiring guards (docker-compose.yml).

Regression: the redis healthcheck expands $REDIS_PASSWORD *inside* the
container ($$ escape), but the service never received the variable — so it
fell back to the default password, got WRONGPASS against the
install.sh-generated server password, stayed unhealthy forever, and the
bot (depends_on: service_healthy) never started on a fresh VPS.
"""
import re
from pathlib import Path

import pytest

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.yml"


def _redis_block() -> str:
    text = COMPOSE.read_text(encoding="utf-8")
    match = re.search(r"\n  redis:\n(.*?)\n  db:", text, re.S)
    assert match, "redis service block not found in docker-compose.yml"
    return match.group(1)


class TestRedisHealthcheckWiring:
    def test_server_requires_env_password(self):
        block = _redis_block()
        assert '--requirepass "${REDIS_PASSWORD:-' in block

    def test_healthcheck_expands_password_in_container(self):
        block = _redis_block()
        # $$ escapes compose interpolation: expanded by the container shell.
        assert "$${REDIS_PASSWORD" in block

    def test_container_env_provides_the_password(self):
        block = _redis_block()
        # Without this, the healthcheck above can never authenticate.
        assert re.search(r"^\s+REDIS_PASSWORD:\s", block, re.M), (
            "redis service must set REDIS_PASSWORD in its environment so the "
            "in-container healthcheck uses the same password as the server"
        )

    def test_bot_waits_for_redis_health(self):
        text = COMPOSE.read_text(encoding="utf-8")
        assert re.search(
            r"redis:\s*\n\s+condition: service_healthy", text), (
            "bot depends_on redis must keep condition: service_healthy")

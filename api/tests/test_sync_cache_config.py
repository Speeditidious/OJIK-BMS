"""Sync cache environment configuration validation."""
import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_sync_cache_version_defaults_and_env_override(monkeypatch):
    monkeypatch.delenv("SYNC_CACHE_VERSION", raising=False)
    assert Settings(_env_file=None).SYNC_CACHE_VERSION == 1
    monkeypatch.setenv("SYNC_CACHE_VERSION", "7")
    assert Settings(_env_file=None).SYNC_CACHE_VERSION == 7


@pytest.mark.parametrize("value", ["-1", "not-a-number"])
def test_sync_cache_version_rejects_invalid_values(monkeypatch, value):
    monkeypatch.setenv("SYNC_CACHE_VERSION", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.asyncio
async def test_capabilities_uses_environment_and_user_version(monkeypatch):
    from types import SimpleNamespace
    from app.core.config import settings
    from app.routers.sync import get_sync_capabilities

    monkeypatch.setattr(settings, "SYNC_CACHE_VERSION", 7)
    monkeypatch.setattr(settings, "SYNC_FINGERPRINT_ENABLED", False)
    result = await get_sync_capabilities(SimpleNamespace(sync_cache_version=3))
    assert result["sync_cache_version"] == "7.3"
    # The server switch disables client filtering (legacy full play-data uploads).
    assert result["fingerprint_enabled"] is False
    monkeypatch.setattr(settings, "SYNC_FINGERPRINT_ENABLED", True)
    result = await get_sync_capabilities(SimpleNamespace(sync_cache_version=0))
    from time import time

    assert abs(result.pop("server_now") - time()) < 5
    assert result == {"sync_cache_version": "7.0", "fingerprint_enabled": True,
                      "fingerprint_protocol": 1, "final_batch_finalization": True}


def test_fingerprint_switch_reads_environment(monkeypatch):
    monkeypatch.delenv("SYNC_FINGERPRINT_ENABLED", raising=False)
    assert Settings(_env_file=None).SYNC_FINGERPRINT_ENABLED is True
    monkeypatch.setenv("SYNC_FINGERPRINT_ENABLED", "false")
    assert Settings(_env_file=None).SYNC_FINGERPRINT_ENABLED is False
    monkeypatch.setenv("SYNC_FINGERPRINT_ENABLED", "maybe")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.asyncio
async def test_capabilities_does_not_query_scores():
    """The capability lookup must stay O(1): no database dependency at all."""
    import inspect

    from app.routers.sync import get_sync_capabilities

    assert "db" not in inspect.signature(get_sync_capabilities).parameters

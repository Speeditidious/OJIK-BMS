import pytest

from scripts import reset_bmz_test_player as reset


@pytest.mark.parametrize("option,value", [
    ("--player", "00000000-0000-0000-0000-000000000000"),
    ("--database", "ojik_bms"),
    ("--project", "ojik-bms"),
    ("--database-host", "localhost"),
    ("--database-port", "5432"),
    ("--redis-port", "6379"),
    ("--api-port", "8000"),
    ("--queue", "production"),
])
def test_invalid_identity_never_calls_docker(monkeypatch, tmp_path, option, value):
    monkeypatch.setattr(reset, "docker", lambda *_a, **_k: pytest.fail("unexpected connection"))
    with pytest.raises(SystemExit):
        reset.main(["--evidence", str(tmp_path), option, value])


def test_defaults_to_dry_run(tmp_path):
    assert not reset.arguments(["--evidence", str(tmp_path)]).apply


def test_reset_sql_targets_only_allowlisted_score_and_stat_rows():
    assert "DELETE FROM user_scores WHERE " + reset.SCORES in reset.RESET
    assert "DELETE FROM user_player_stats WHERE " + reset.STATS in reset.RESET
    assert "lr2" not in reset.SCORES.replace("bmz_lr2oraja", "")
    assert "sync_cache_version" not in reset.RESET

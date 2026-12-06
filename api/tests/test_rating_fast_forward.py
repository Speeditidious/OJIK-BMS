"""Partial replay must equal the corresponding suffix of full replay."""
import random
import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services import rating_derived_data


@pytest.mark.parametrize("seed", [31, 90210, 777])
@pytest.mark.asyncio
async def test_partial_replay_matches_full_suffix_for_seeded_histories(monkeypatch, seed):
    rng = random.Random(seed)
    user_id, table_id = uuid.uuid4(), uuid.uuid4()
    table = SimpleNamespace(table_id=table_id, top_n=2)
    targets = [{"sha256": f"{i:064x}", "md5": None, "level": "12"} for i in range(4)]
    targets[0] = {"sha256": None, "md5": "a" * 32, "level": "12"}
    targets[1]["md5"] = "b" * 32
    rows = []
    start = date(2026, 1, 1)
    for day in range(8):
        for _ in range(3):
            index = rng.randrange(4)
            target = targets[index]
            md5_only = target["md5"] is not None and rng.choice([True, False])
            imported = rng.choice([True, False])
            rows.append({"fumen_sha256": None if md5_only else target["sha256"],
                         "fumen_md5": target["md5"],
                         "clear_type": 5, "exscore": rng.randrange(1000, 1800), "rate": 80,
                         "rank": "AA", "min_bp": 10,
                         "client_type": "bmz_beatoraja" if imported else "lr2",
                         "options": {"bmz_import_only": True} if imported else {},
                         "effective_ts": datetime(2026, 1, 1, 12, tzinfo=UTC) + timedelta(days=day)})

    async def query(**_kwargs):
        return targets, rows

    monkeypatch.setattr(rating_derived_data, "_query_table_score_history", query)
    monkeypatch.setattr("app.services.ranking_dashboard._contribution_value", lambda score, level, *_: (float(score.exscore or 0) if score else 0.0, level))
    full = await rating_derived_data._build_user_table_rating_derived_rows(user_id, table, object(), {start + timedelta(days=2)})
    for offset in range(9):
        boundary = start + timedelta(days=offset)
        previous = [row for row in full[0] if row["effective_date"] < boundary]
        last = previous[-1] if previous else None
        partial = await rating_derived_data._build_user_table_rating_derived_rows(
            user_id, table, object(), {start + timedelta(days=2)}, start_date=boundary,
            previous_checkpoint=(last["exp"], last["rating"]) if last else None,
        )
        assert partial[0] == [row for row in full[0] if row["effective_date"] >= boundary]
        assert partial[1] == [row for row in full[1] if row["effective_date"] >= boundary]
        assert partial[2] == {day: keys for day, keys in full[2].items() if day >= boundary}


@pytest.mark.asyncio
async def test_partial_replay_preserves_subthreshold_checkpoint_accumulation(monkeypatch):
    """The boundary comparison uses the last emitted checkpoint, not current state."""
    uid, tid = uuid.uuid4(), uuid.uuid4()
    table = SimpleNamespace(table_id=tid, top_n=1)
    key = ("a" * 64, None)
    targets = [{"sha256": key[0], "md5": None, "level": "12"}]
    rows = [{"fumen_sha256": key[0], "fumen_md5": None, "effective_ts": datetime(2026, 1, day, tzinfo=UTC), "value": value, "client_type": "lr2"} for day, value in [(1, 0.6e-9), (2, 1.2e-9)]]

    async def query(**_kwargs):
        return targets, rows

    def apply(row, _targets, _s2m, _m2s, _best, values, _table):
        values[key] = row["value"]
        return key, True

    monkeypatch.setattr(rating_derived_data, "_query_table_score_history", query)
    monkeypatch.setattr(rating_derived_data, "_apply_history_row", apply)
    full = await rating_derived_data._build_user_table_rating_derived_rows(uid, table, object(), set())
    partial = await rating_derived_data._build_user_table_rating_derived_rows(
        uid, table, object(), set(), start_date=date(2026, 1, 2), previous_checkpoint=None,
    )
    assert full[0][0]["effective_date"] == date(2026, 1, 2)
    assert partial[0] == full[0]


def test_top_n_heap_ties_between_none_and_text_keys_do_not_crash():
    """Equal values with md5-only and sha-only keys used to raise TypeError."""
    from app.services.ranking_dashboard import _heap_tiebreak, _promote_top_n

    values = {("a" * 64, None): 5.0, (None, "b" * 32): 5.0, ("c" * 64, "d" * 32): 5.0}
    top_set: set = set()
    heap: list = []
    for key, value in values.items():
        _promote_top_n(key, value, 2, top_set, heap, values)
    assert len(top_set) == 2
    # Previous successful comparisons keep their order (text vs text, None == None).
    assert (_heap_tiebreak(("a", "x")) < _heap_tiebreak(("b", "a"))) == (("a", "x") < ("b", "a"))
    assert (_heap_tiebreak((None, "b")) < _heap_tiebreak((None, "c"))) == ("b" < "c")

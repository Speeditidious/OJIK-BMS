"""The publisher's prefetched dan check must equal the per-course SQL check."""
import random
import secrets
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from .test_sync_idempotency import _disposable_url


def _dan(title, course, priority, source=None):
    return SimpleNamespace(dan_title=title, course_name=course, source_table=source, priority=priority)


def _config(tables):
    by_slug = {table.slug: table for table in tables}
    return SimpleNamespace(tables=tables, get_table_by_slug=by_slug.get)


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(6))
async def test_prefetched_dan_clearance_matches_per_course_queries(seed):
    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.ranking_calculator import check_dan_clearance, load_dan_clearance_inputs

    rng = random.Random(seed)
    engine = create_async_engine(url)
    uid, tag = uuid.uuid4(), secrets.token_hex(4)
    own, other = uuid.uuid4(), uuid.uuid4()
    md5 = [secrets.token_hex(16) for _ in range(8)]
    sha = [secrets.token_hex(32) for _ in range(8)]
    # Course member lists: complete, partially known sha256, LIKE-special characters,
    # empty, unknown sha256 entirely, length mismatch between md5 and sha256 lists.
    course_specs = [
        ("c-full", own, [md5[0], md5[1]], [sha[0], sha[1]], True),
        ("c-partial", own, [md5[2], md5[3]], [sha[2], None], True),
        ("c-md5only", own, [md5[4], md5[5]], [], True),
        ("c-like", own, ["a_%b", md5[6]], [None, None], True),
        ("c-empty", own, [], [], True),
        ("c-mismatch", other, [md5[0], md5[7]], [sha[0]], True),
        ("c-inactive", own, [md5[1], md5[2]], [sha[1], sha[2]], False),
    ]

    def stored_hash(kind):
        if kind == "lr2-full":
            return "f" * 32 + md5[0] + md5[1]
        if kind == "bea-full":
            return sha[0] + sha[1]
        if kind == "bea-partial":
            return sha[2] + secrets.token_hex(32)
        if kind == "lr2-md5only":
            return "0" * 32 + md5[4] + md5[5]
        if kind == "like-literal":
            return "x" + "a_%b" + md5[6]
        if kind == "like-wild":
            return "ZZZ" + "aQQQb" + md5[6]       # '_' and '%' act as wildcards
        if kind == "mismatch":
            return "9" * 32 + md5[0] + md5[7]
        if kind == "short":
            return sha[0]
        return secrets.token_hex(64)

    kinds = ["lr2-full", "bea-full", "bea-partial", "lr2-md5only", "like-literal", "like-wild", "mismatch", "short", "noise"]
    clients = ["lr2", "beatoraja", "bmz_beatoraja"]
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username) VALUES (:id, :name)"), {"id": uid, "name": f"dan-{uid}"})
            for table_id in (own, other):
                await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, :name, false)"),
                                   {"id": table_id, "name": f"dan-{tag}-{table_id}"})
            for name, table_id, md5_list, sha_list, active in course_specs:
                await conn.execute(text("""
                    INSERT INTO courses (id, name, source_table_id, md5_list, sha256_list, is_active)
                    VALUES (gen_random_uuid(), :name, :table_id, CAST(:md5 AS jsonb), CAST(:sha AS jsonb), :active)
                """), {"name": f"{name}-{tag}", "table_id": table_id, "md5": __import__("json").dumps(md5_list),
                       "sha": __import__("json").dumps(sha_list), "active": active})
            for _ in range(rng.randint(5, 25)):
                client = rng.choice(clients)
                options = None
                if client.startswith("bmz_"):
                    options = '{"bmz_import_only": %s}' % rng.choice(["true", "false"])
                await conn.execute(text("""
                    INSERT INTO user_scores (id, user_id, client_type, fumen_hash_others, clear_type, options, synced_at)
                    VALUES (gen_random_uuid(), :uid, :client, :hash, :clear, CAST(:options AS jsonb), now())
                """), {"uid": uid, "client": client, "hash": stored_hash(rng.choice(kinds)),
                       "clear": rng.choice([None, 0, 1, 2, 3, 5, 7]), "options": options})
        dans_own = [_dan(f"D{index}", f"{spec[0]}-{tag}", rng.randint(1, 5)) for index, spec in enumerate(course_specs)]
        dans_linked = [_dan("L1", f"c-mismatch-{tag}", 3, source="other"), _dan("L2", f"c-full-{tag}", 9)]
        tables = [
            SimpleNamespace(slug="own", table_id=own, dans=dans_own, linked_dan_table=None),
            SimpleNamespace(slug="other", table_id=other, dans=dans_linked, linked_dan_table=None),
            SimpleNamespace(slug="linked", table_id=uuid.uuid4(), dans=[], linked_dan_table="own"),
            SimpleNamespace(slug="none", table_id=uuid.uuid4(), dans=[], linked_dan_table=None),
        ]
        config = _config(tables)
        async with AsyncSession(engine) as session:
            inputs = await load_dan_clearance_inputs(uid, session)
            for table in tables:
                expected = await check_dan_clearance(uid, table, config, session)
                assert await check_dan_clearance(uid, table, config, session, inputs=inputs) == expected, table.slug
            # Duplicate active courses fail identically on both paths.
            async with engine.begin() as conn:
                await conn.execute(text("""
                    INSERT INTO courses (id, name, source_table_id, md5_list, sha256_list, is_active)
                    VALUES (gen_random_uuid(), :name, :table_id, '[]'::jsonb, '[]'::jsonb, true)
                """), {"name": f"c-full-{tag}", "table_id": own})
            duplicated = await load_dan_clearance_inputs(uid, session)
            with pytest.raises(MultipleResultsFound):
                await check_dan_clearance(uid, tables[0], config, session)
            with pytest.raises(MultipleResultsFound):
                await check_dan_clearance(uid, tables[0], config, session, inputs=duplicated)
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM courses WHERE name LIKE :pattern"), {"pattern": f"%-{tag}"})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id = ANY(:ids)"), {"ids": [own, other]})
            await conn.execute(text("DELETE FROM ranking_content_revisions WHERE table_id = ANY(:ids)"), {"ids": [own, other]})
        await engine.dispose()


def test_like_emulation_matches_postgres_semantics_for_escapes():
    from app.services.ranking_calculator import _sql_like

    assert _sql_like("abc", "a_c") and not _sql_like("abbc", "a_c")
    assert _sql_like("xxabc", "%abc") and not _sql_like("abcx", "%abc")
    assert _sql_like("a_c", "a\\_c") and not _sql_like("abc", "a\\_c")
    assert _sql_like("a%c", "a\\%c") and not _sql_like("abbc", "a\\%c")
    assert _sql_like("line\nbreak", "line_break")
    with pytest.raises(ValueError):
        _sql_like("a", "a\\")

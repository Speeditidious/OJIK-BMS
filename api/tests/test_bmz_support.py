"""BMZ additions preserve existing client score semantics."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from app.models.score import UserScore
from app.routers.scores import long_note_mode_label
from app.routers.sync import ScoreSyncItem, _compute_score_fields
from app.services.initial_sync import is_initial_sync_timestamp
from app.services.score_row_detail import (
    decode_arrangement,
    match_course_from_hash,
    normalize_judgments,
)
from app.utils.client_types import (
    is_bmz,
    judgment_family,
    score_client_filter,
    stats_client_type,
)
from app.utils.score_rank import notes_from_judgments


@pytest.mark.parametrize('client_type', ['bmz_beatoraja', 'bmz_lr2oraja', 'bmz_lr2oraja_dx'])
def test_bmz_uses_beatoraja_judgments_and_shared_stats(client_type):
    """Each BMZ rule has independent scores and a shared player-stat family."""
    assert is_bmz(client_type)
    assert judgment_family(client_type) == 'beatoraja'
    assert stats_client_type(client_type) == 'bmz'
    judgments = {'epg': 70, 'lpg': 20, 'egr': 6, 'lgr': 4}
    assert _compute_score_fields(client_type, judgments, 100) == (190, 95.0, 'MAX-')
    assert notes_from_judgments(client_type, judgments) == 100
    assert normalize_judgments(client_type, judgments)['fast_total_excluding_pgreat'] == 6
    now = datetime.now(UTC)
    assert is_initial_sync_timestamp({'bmz': now.isoformat()}, client_type, now + timedelta(hours=2))
    assert not is_initial_sync_timestamp({'bmz': now.isoformat()}, client_type, now + timedelta(hours=4))


def test_bmz_filter_cannot_match_unrelated_client_names():
    """Aggregate BMZ filters use exact supported rule names."""
    sql = str(score_client_filter(UserScore.client_type, 'bmz').compile(dialect=postgresql.dialect(), compile_kwargs={'literal_binds': True}))
    assert 'bmz_beatoraja' in sql and 'bmz_lr2oraja_dx' in sql
    assert judgment_family('lr2') == 'lr2'
    assert stats_client_type('beatoraja') == 'beatoraja'


@pytest.mark.parametrize('policy,label', [('ForceLn','LN'),('ForceCn','CN'),('ForceHcn','HCN'),('ForceHln','HLN'),('AutoLn','AUTO LN'),('AutoCn','AUTO CN'),('AutoHcn','AUTO HCN')])
def test_bmz_long_note_mode(policy, label):
    """BMZ stores its LN policy directly instead of Beatoraja mode integers."""
    assert long_note_mode_label('bmz_lr2oraja', {'ln_policy':policy}) == label


def test_bmz_arrangement_requires_recognized_seed_scheme():
    """Unrecognized BMZ seeds must not display invented reconstructed lanes."""
    opts = {'arrange':'Random', 'random_seed':1234, 'seed_scheme':'future'}
    result = decode_arrangement('bmz_lr2oraja', opts, 7)
    assert result['option_label'] == 'RANDOM'
    assert not result['lane_groups']
    opts['seed_scheme'] = 'beatoraja_24bit_v1'
    assert len(decode_arrangement('bmz_lr2oraja', opts, 7)['lane_groups'][0]['lanes']) == 7
    assert decode_arrangement('bmz_lr2oraja', {'arrange':'FRandom'}, 7)['option_label'] == 'FRANDOM'


def test_bmz_courses_match_sha256_sequences():
    """BMZ aggregate course hashes match their ordered SHA256 stage hashes."""
    course = SimpleNamespace(sha256_list=['a'*64,'b'*64], md5_list=['c'*32, None])
    assert match_course_from_hash([course], 'a'*64+'b'*64, 'bmz_lr2oraja') is course
    assert match_course_from_hash([course], 'c'*32, 'lr2') is None


@pytest.mark.asyncio
async def test_unknown_clients_are_skipped_with_errors():
    """One unsupported item must not reject or persist an otherwise valid sync."""
    from unittest.mock import AsyncMock, MagicMock

    from app.routers.sync import PlayerStats, SyncRequest, sync_data
    db = MagicMock()
    db.commit = AsyncMock()
    result = await sync_data(SyncRequest(scores=[ScoreSyncItem(client_type='bmz_typo', clear_type=4)], player_stats=[PlayerStats(client_type='bmz_typo')]), False, SimpleNamespace(id='unused'), db)
    assert result.skipped_scores == 1
    assert len(result.errors) == 2
    db.execute.assert_not_called()


@pytest.mark.asyncio
async def test_lr2_can_fill_only_missing_bmz_metadata():
    """LR2 fills a BMZ-created NULL minimum BPM without replacing existing detail."""
    from app.routers.fumens import (
        FumenDetailItem,
        FumenDetailSyncRequest,
        sync_fumen_details,
    )
    from tests.test_fumen_keymode_sync import (
        _make_existing_row,
        _make_mock_db,
        _make_user,
    )
    row = _make_existing_row(md5='a'*32, keymode=7, bpm_min=None)
    db = _make_mock_db(existing_by_md5={'a'*32:row})
    result = await sync_fumen_details(FumenDetailSyncRequest(items=[FumenDetailItem(md5='a'*32,client_type='lr2',bpm_min=90,keymode=14)]), _make_user(), db)
    assert result.enriched == 1


def test_known_hashes_advertises_bpm_min_backfill():
    """Clients need a targeted LR2 backfill list independent of chart completeness."""
    from app.routers.fumens import KnownHashesResponse
    response = KnownHashesResponse(complete_sha256=[], complete_md5=[], partial_sha256=[], partial_md5=[])
    assert response.bpm_min_missing_md5 == []


@pytest.mark.asyncio
async def test_goal_default_resolves_bmz_to_a_score_rule():
    """A shared BMZ stats identity cannot itself be used as a score goal lane."""
    from unittest.mock import AsyncMock, MagicMock

    from app.routers.goals import _resolve_default_client_type
    first, second = MagicMock(), MagicMock()
    first.scalars.return_value.first.return_value = 'bmz'
    second.scalars.return_value.first.return_value = 'bmz_lr2oraja'
    db = SimpleNamespace(execute=AsyncMock(side_effect=[first,second]))
    assert await _resolve_default_client_type('test', db) == 'bmz_lr2oraja'


def test_course_row_details_include_bmz_ln_policy():
    """Expanded course records expose the same LN policy field as song records."""
    from app.routers.scores import CourseRowDetailRecord
    record = CourseRowDetailRecord(score_id='test',client_type='bmz_lr2oraja',judgment_detail=None,option_label='RANDOM',long_note_mode='CN')
    assert record.long_note_mode == 'CN'


@pytest.mark.parametrize('tied', [False, True])
def test_bmz_rules_share_one_source_badge(tied):
    """Best fields from two BMZ rules still belong to the BMZ driver."""
    from app.services.client_aggregation import PerClientBest, aggregate_source_client
    first = PerClientBest('bmz_lr2oraja', clear_type=5, exscore=180, min_bp=10)
    second = PerClientBest('bmz_beatoraja', clear_type=5, exscore=180 if tied else 190, min_bp=10 if tied else 20)
    label, _ = aggregate_source_client([first, second])
    assert label == 'BMZ'


def test_bmz_badge_keeps_single_rule_and_mixed_driver_details():
    """Single BMZ rules retain their tooltip label and true driver mixes stay MIX."""
    from app.services.client_aggregation import PerClientBest, aggregate_source_client
    bmz = PerClientBest('bmz_lr2oraja', clear_type=5, exscore=180, min_bp=10)
    assert aggregate_source_client([bmz]) == ('BMZ (LR2oraja)', None)
    legacy = PerClientBest('lr2', clear_type=4, exscore=190, min_bp=20)
    label, detail = aggregate_source_client([bmz, legacy])
    assert label == 'MIX'
    assert detail['clear_type'] == 'BMZ (LR2oraja)'
    assert detail['exscore'] == 'LR'


def test_weaker_legacy_score_does_not_mix_a_bmz_only_source():
    """Noncontributing legacy records do not change a BMZ source badge."""
    from app.services.client_aggregation import PerClientBest, aggregate_source_client
    entries = [
        PerClientBest('lr2', clear_type=1, exscore=50, min_bp=100),
        PerClientBest('bmz_lr2oraja', clear_type=5, exscore=180, min_bp=10),
        PerClientBest('bmz_beatoraja', clear_type=4, exscore=190, min_bp=20),
    ]
    assert aggregate_source_client(entries)[0] == 'BMZ'


@pytest.mark.asyncio
async def test_new_bmz_metadata_accepts_same_batch_lr2_minimum_bpm():
    """LR2 fills the omitted minimum BPM before a new BMZ row is inserted."""
    from sqlalchemy.dialects import postgresql

    from app.routers.fumens import (
        FumenDetailItem,
        FumenDetailSyncRequest,
        sync_fumen_details,
    )
    from tests.test_fumen_keymode_sync import _make_mock_db, _make_user
    db = _make_mock_db()
    execute = db.execute
    inserted = []
    async def capture(statement, *args, **kwargs):
        if statement.is_insert:
            inserted.append(statement.compile(dialect=postgresql.dialect()).params)
        return await execute(statement, *args, **kwargs)
    db.execute = capture
    result = await sync_fumen_details(FumenDetailSyncRequest(items=[
        FumenDetailItem(client_type='bmz', sha256='a'*64, md5='b'*32, keymode=7),
        FumenDetailItem(client_type='lr2', md5='b'*32, bpm_min=90, keymode=7),
    ]), _make_user(), db)
    assert result.inserted == 1
    assert inserted[0]['bpm_min_m0'] == 90

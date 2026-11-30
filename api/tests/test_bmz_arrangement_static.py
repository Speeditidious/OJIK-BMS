"""BMZ deterministic arrangements do not depend on a random seed encoding."""

import pytest

from app.services.score_row_detail import decode_arrangement


@pytest.mark.parametrize("client", ["bmz_lr2oraja", "bmz_beatoraja", "bmz_lr2oraja_dx"])
@pytest.mark.parametrize("keymode", [5, 7, 10, 14])
@pytest.mark.parametrize("arrange", ["Normal", "Mirror"])
@pytest.mark.parametrize("scheme", [None, "legacy_shared_v3", "future_seed_scheme"])
def test_static_bmz_lanes_ignore_random_seed_scheme(client, keymode, arrange, scheme):
    """Imported or native NORMAL/MIRROR lanes are known without seed reconstruction."""
    options = {"arrange": arrange, "arrange_2p": arrange, "double_option": "Off"}
    if scheme is not None:
        options["seed_scheme"] = scheme
    result = decode_arrangement(client, options, keymode)
    assert result["unavailable_reason"] is None
    count = keymode // 2 if keymode in (10, 14) else keymode
    expected = list(range(1, count + 1))
    if arrange == "Mirror":
        expected.reverse()
    assert [group["lanes"] for group in result["lane_groups"]] == [expected] * (2 if keymode in (10, 14) else 1)


def test_bmz_random_still_requires_recognized_seed_scheme():
    """A seed from an unknown generator cannot be decoded as a Beatoraja seed."""
    result = decode_arrangement("bmz_lr2oraja", {"arrange": "Random", "random_seed": 123, "seed_scheme": "legacy_shared_v3"}, 7)
    assert result["lane_groups"] is None
    assert result["unavailable_reason"] == "score_metadata_missing"


def test_bmz_dp_random_second_side_still_requires_recognized_seed_scheme():
    """A deterministic first side cannot make an unknown random second side decodable."""
    result = decode_arrangement("bmz_lr2oraja", {"arrange": "Normal", "arrange_2p": "Random", "seed_scheme": "future"}, 14)
    assert result["lane_groups"] is None


def test_bmz_static_battle_remains_unavailable():
    """Static lane knowledge does not bypass unsupported battle handling."""
    result = decode_arrangement("bmz_lr2oraja", {"arrange": "Normal", "double_option": "Battle"}, 7)
    assert result["unavailable_reason"] == "assist_option_unsupported"

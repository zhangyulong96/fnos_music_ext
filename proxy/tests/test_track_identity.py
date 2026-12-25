"""Regression matrix for local/online recording identity and online dedup."""
import importlib

import pytest

from proxy.track_identity import (
    identities_match,
    matches_any_identity,
    same_track,
    track_identity,
)

p = importlib.import_module("proxy.app")

LOCAL_TARGET = {
    "guid": "local:target",
    "title": "土坡上的狗尾巴草",
    "artist": "卢润泽",
    "album": "土坡上的狗尾巴草",
    "duration": 195987,
}
ONLINE_TARGET = {
    "id": "kuwo:417670843",
    "source": "kuwo",
    "title": "土坡上的狗尾草",
    "artist": "卢润泽",
    "album": "土坡上的狗尾巴草",
    "duration_s": 195,
}


def online(sid="kuwo:1", title="Song", artist="Artist", duration=200, **kw):
    return {"id": sid, "source": sid.split(":")[0], "title": title,
            "artist": artist, "album": "Album", "duration_s": duration, **kw}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setitem(p.CONF, "musicdl_enabled", True)
    monkeypatch.setitem(p.CONF, "online_sources", "Kuwo,Migu")
    monkeypatch.setitem(p.CONF, "search_list_path", "data.list")
    monkeypatch.setitem(p.CONF, "search_show_source", False)
    monkeypatch.setitem(p.CONF, "online_limit", 50)


def test_target_local_flac_ms_and_kuwo_typo_match():
    """The reported failure: one missing 巴 and ms-vs-seconds must merge."""
    assert same_track(LOCAL_TARGET, ONLINE_TARGET) is True


@pytest.mark.parametrize("left,right", [
    ("Love Story", "love-story"),
    ("ＬＯＶＥ ＳＴＯＲＹ", "Love Story"),
    ("聽媽媽的話", "听妈妈的话"),
    ("生日快乐", "生日快樂"),
    ("Adele", "ＡＤＥＬＥ"),
])
def test_title_equivalents_width_case_punctuation_and_traditional(left, right):
    assert same_track(online(title=left), online(sid="netease:1", title=right, duration=200, **{"source": "netease"}))


@pytest.mark.parametrize("left,right", [
    ("周杰倫", "周杰伦"),
    ("劉德華", "刘德华"),
    ("陳奕迅", "陈奕迅"),
    ("Simon & Garfunkel", "Simon and Garfunkel"),
    ("A / B", "A&B"),
    ("A、B", "A,B"),
    ("A feat. B", "A / B"),
    ("A ft. B", "B;A"),
    ("A x B", "A、B"),
])
def test_artist_equivalents_scripts_separators_and_order(left, right):
    assert same_track(online(artist=left), online(sid="netease:1", artist=right, **{"source": "netease"}))


def test_artist_alias_and_feature_credit_normalization():
    assert same_track(
        online(artist="周杰伦 (Jay Chou)"),
        online(sid="netease:1", artist="周杰伦", **{"source": "netease"}),
    )
    assert same_track(online(artist="A (feat. B)"), online(sid="netease:1", artist="A/B", **{"source": "netease"}))


@pytest.mark.parametrize("online_artist", ["刘皓轩", "卢润泽/宫巴", "卢润泽 Tribute"])
def test_artist_mismatch_is_never_merged(online_artist):
    online_item = {**ONLINE_TARGET, "artist": online_artist}
    assert same_track(LOCAL_TARGET, online_item) is False


@pytest.mark.parametrize("title", ["卢润泽 - 土坡上的狗尾草", "卢润泽-土坡上的狗尾草"])
def test_artist_title_prefix_is_stripped(title):
    assert same_track(LOCAL_TARGET, {**ONLINE_TARGET, "title": title}) is True


def test_wrong_artist_title_prefix_is_not_stripped():
    item = {**ONLINE_TARGET, "title": "刘皓轩 - 土坡上的狗尾草"}
    assert same_track(LOCAL_TARGET, item) is False


@pytest.mark.parametrize("suffix", [
    " (Live)", " (现场版)", " (DJ版)", " (DJ艺腾版)", " (伴奏)", " (纯享版)",
    " (女版)", " (藏语版)", " (民谣版)", " (慢摇版)", " (加速版)", " (片段)",
    " (铃声版)", " - Live", " - DJ版", " - 伴奏", " - Remix",
    " (Cover: 郭聪明)", " (cover 郭聪明)",
])
def test_version_variants_do_not_merge_into_plain_song(suffix):
    variant = {**ONLINE_TARGET, "title": "土坡上的狗尾巴草" + suffix}
    assert same_track(LOCAL_TARGET, variant) is False


def test_explicit_version_field_is_treated_as_a_version():
    assert same_track(online(), online(sid="netease:1", version="remix", **{"source": "netease"})) is False
    assert same_track(online(title="Song (Live)"), online(sid="netease:1", version="live", **{"source": "netease"}))


def test_equivalent_version_spellings_match():
    assert same_track(online(title="Song (Live)"), online(sid="netease:1", title="Song - 现场版", **{"source": "netease"}))
    assert same_track(online(title="Song (Remix)"), online(sid="netease:1", title="Song (混音版)", **{"source": "netease"}))
    assert same_track(online(title="Song (伴奏)"), online(sid="netease:1", title="Song - Instrumental", **{"source": "netease"}))
    assert same_track(online(title="Song", version="Original"), online(title="Song"))


@pytest.mark.parametrize("annotation", [
    "(电影《不能说的秘密》主题曲)", "（电视剧片尾曲）", "(OST)", "(原声带)",
])
def test_release_context_annotations_are_ignored(annotation):
    item = {**ONLINE_TARGET, "title": "土坡上的狗尾巴草" + annotation}
    assert same_track(LOCAL_TARGET, item) is True


def test_unknown_bracket_annotation_stays_separate_conservatively():
    item = {**ONLINE_TARGET, "title": "土坡上的狗尾巴草 (爷在声乐界修仙)"}
    assert same_track(LOCAL_TARGET, item) is False


@pytest.mark.parametrize("left,right,expected", [
    ({"duration": 236000}, {"duration_s": 236}, True),
    ({"duration": 236000}, {"duration_s": 238}, True),
    ({"duration": 236000}, {"duration_s": 238.01}, False),
    ({"duration": 236000}, {"duration_s": 233.99}, False),
    ({"duration": 236000}, {"duration_ms": 236000}, True),
    ({"duration_ms": 236000}, {"duration_s": 236}, True),
    ({"duration_ms": "236000"}, {"duration": "236000"}, True),
    ({"duration": 269000}, {"duration_s": 267}, True),
    ({"duration": 0}, {"duration_s": 236}, False),
    ({"duration": -1}, {"duration_s": 236}, False),
    ({"duration": float("nan")}, {"duration_s": 236}, False),
])
def test_duration_units_tolerance_and_invalid_values(left, right, expected):
    left_item = {k: v for k, v in online(title="晴天").items() if k != "duration_s"}
    right_item = {k: v for k, v in online(sid="netease:1", title="晴天").items() if k != "duration_s"}
    left_item.update(left)
    right_item.update(right)
    assert same_track(left_item, right_item) is expected


def test_old_local_payload_without_duration_keeps_exact_title_dedupe():
    bare_local = {k: v for k, v in LOCAL_TARGET.items() if k != "duration"}
    exact = online(title="土坡上的狗尾巴草", artist="卢润泽", duration=195)
    typo = {**ONLINE_TARGET}
    # Strict online-vs-online dedup still refuses unknown duration.
    assert same_track(bare_local, exact) is False
    # Local anchors keep historical exact title/artist behavior, not fuzzy guesses.
    assert matches_any_identity(exact, [track_identity(bare_local)], duration_required=False) is True
    assert matches_any_identity(typo, [track_identity(bare_local)], duration_required=False) is False


def test_known_duration_difference_blocks_exact_title_match():
    local = {**LOCAL_TARGET, "duration": 195987}
    radio_edit = {**ONLINE_TARGET, "title": "土坡上的狗尾巴草", "duration_s": 210}
    assert same_track(local, radio_edit) is False
    assert matches_any_identity(radio_edit, [track_identity(local)], duration_required=False) is False


@pytest.mark.parametrize("left,right", [
    ("Believer", "Beliver"),
    ("土坡上的狗尾巴草", "土坡上的狗尾草"),
    ("This Is A Very Long Song Title", "This Is A Very Long Sang Tytle"),
])
def test_bounded_fuzzy_title_accepts_typos(left, right):
    assert same_track(online(title=left), online(sid="netease:1", title=right, **{"source": "netease"})) is True


@pytest.mark.parametrize("left,right", [
    ("晴天", "雨天"),
    ("告白气球", "告白汽球"),
    ("小幸运", "小辛运"),
    ("Hello World", "Hella Wurld"),
    ("Believe", "Believa"),
])
def test_short_and_distant_titles_do_not_fuzzy_merge(left, right):
    """The last pair is one edit at ratio 6/7 (< 0.86) and must stay separate."""
    assert same_track(online(title=left), online(sid="netease:1", title=right, **{"source": "netease"})) is False


@pytest.mark.parametrize("left,right", [
    ("Love Story Part 1", "Love Story Part 2"),
    ("歌曲001", "歌曲002"),
    ("第1章", "第2章"),
    ("Vol. 1", "Vol. 2"),
])
def test_sequel_or_catalogue_numbers_never_fuzzy_merge(left, right):
    assert same_track(online(title=left), online(sid="netease:1", title=right, **{"source": "netease"})) is False


def test_same_sequel_number_with_different_punctuation_matches():
    assert same_track(
        online(title="Love Story, Pt. 1"),
        online(sid="netease:1", title="love story pt 1", **{"source": "netease"}),
    )


def test_metadata_object_shape_artists_list_album_dict_duration_ms():
    local = {
        "guid": "local:1",
        "title": "土坡上的狗尾巴草",
        "artists": [{"name": "卢润泽"}],
        "album": {"name": "土坡上的狗尾巴草"},
        "duration_ms": 195987,
    }
    identity = track_identity(local)
    assert identity.artists == frozenset({"卢润泽"})
    assert identity.album == "土坡上的狗尾巴草"
    assert 195.9 < identity.duration_s < 196.0
    assert same_track(local, ONLINE_TARGET) is True


def test_album_differences_do_not_block_the_same_recording():
    assert same_track(online(album="Album A"), online(sid="netease:1", album="Greatest Hits", **{"source": "netease"}))


def test_online_dedup_target_sources_merge_into_alternatives_and_keep_versions():
    raw = [
        ONLINE_TARGET,
        online("netease:1", "土坡上的狗尾巴草", "卢润泽", 195),
        online("migu:1", "土坡上的狗尾巴草", "卢润泽", 196),
        {**ONLINE_TARGET, "id": "kuwo:live", "title": "土坡上的狗尾巴草 (Live)"},
        {**ONLINE_TARGET, "id": "kuwo:dj", "title": "土坡上的狗尾巴草 (DJ版)"},
    ]
    merged = p.deduplicate_online_items(raw)
    assert [x["id"] for x in merged] == ["kuwo:417670843", "kuwo:live", "kuwo:dj"]
    assert [x["id"] for x in merged[0]["_alternatives"]] == ["netease:1", "migu:1"]


def test_merge_filters_local_duplicate_and_counts_only_appended_versions():
    envelope = {"data": {"list": [dict(LOCAL_TARGET), {"guid": "local:other", "title": "晴天",
                       "artist": "周杰伦", "album": "叶惠美", "duration": 269000}], "total": 2}}
    raw = [
        ONLINE_TARGET,
        online("netease:1", "土坡上的狗尾巴草", "卢润泽", 195),
        {**ONLINE_TARGET, "id": "kuwo:live", "title": "土坡上的狗尾巴草 (Live)"},
        {**ONLINE_TARGET, "id": "kuwo:dj", "title": "土坡上的狗尾巴草 (DJ版)"},
    ]
    merged = p.merge_online_tracks(envelope, raw, selected=True)
    result = merged["data"]["list"]
    assert len(result) == 4
    assert merged["data"]["total"] == 4
    assert "kuwo:417670843" not in [x.get("id") for x in result]
    assert any(x["title"] == "土坡上的狗尾巴草 (Live)" for x in result)
    assert any(x["title"] == "土坡上的狗尾巴草 (DJ版)" for x in result)


def test_online_window_filters_typo_against_local_identity():
    entry = {"items": [
        ONLINE_TARGET,
        {**ONLINE_TARGET, "id": "kuwo:live", "title": "土坡上的狗尾巴草 (Live)", "duration_s": 230},
        online("kuwo:other", "晴天", "周杰伦", 269),
    ]}
    local_identity = [track_identity(LOCAL_TARGET)]
    window = p._online_window(entry, 1, 10, local_total=1, local_keys=local_identity)
    assert [x["id"] for x in window] == ["kuwo:live", "kuwo:other"]

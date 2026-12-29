"""播放记录与周/月/年播放总结：事件聚合、周期边界、卡片注入与毫秒级接口。"""
import json
import time
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

import proxy.app as appmod
from proxy import fncharts, play_stats
from proxy.app import CONF, app, fake_official_guid


@pytest.fixture(autouse=True)
def _isolate_play_stats(tmp_path, monkeypatch):
    monkeypatch.setenv("FNMUSIC_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FNMUSIC_PLAY_LOG_DIR", str(tmp_path / "play_log"))
    monkeypatch.setattr(play_stats, "_SNAPSHOTS", {})
    monkeypatch.setattr(play_stats, "_LOCAL_CURSORS", {})
    monkeypatch.setattr(play_stats, "_REFRESHING", set())
    monkeypatch.setattr(play_stats, "_local_rows", lambda db_path, user_guid: [])
    monkeypatch.setattr(fncharts, "cards", lambda *a, **kw: [])
    monkeypatch.setitem(CONF, "play_stats_enabled", True)
    appmod._FAKE_GUID_REVERSE.clear()
    appmod._FAKE_GUID_LOADED = False
    appmod._REGISTRY_WARMED = False
    appmod._FAKE_GUID_REGISTRY_PATH = str(tmp_path / "fake_guid_registry.jsonl")


def _upstream_authed(handler=None):
    def wrapped(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/user/me"):
            return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"guid": "user-a"}})
        if handler is not None:
            return handler(request)
        return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"list": []}})
    return httpx.AsyncClient(transport=httpx.MockTransport(wrapped), base_url="http://unix")


def _event(ts, guid, title, artist="歌手", duration_s=200, origin="online", **extra):
    ev = {"ts": int(ts), "guid": guid, "title": title, "artist": artist,
          "album": "专辑", "duration_s": duration_s, "source": "kuwo", "origin": origin}
    ev.update(extra)
    return ev


def test_period_bounds_week_month_year():
    now = datetime(2026, 12, 29, 15, 0, 0).timestamp()
    bounds = play_stats.period_bounds(now)
    assert datetime.fromtimestamp(bounds["week"][0]).weekday() == 0
    assert datetime.fromtimestamp(bounds["month"][0]).day == 1
    assert datetime.fromtimestamp(bounds["year"][0]).month == 1
    assert bounds["week"][1] > bounds["week"][0]
    assert bounds["week"][0] >= bounds["month"][0] >= bounds["year"][0]


def test_record_play_aggregates_periods_and_recent():
    now = time.time()
    play_stats.record_play("user-a", "online:kuwo:1", {"title": "晴天", "artist": "周杰伦", "duration_s": 269})
    play_stats.record_play("user-a", "online:kuwo:2", {"title": "稻香", "artist": "周杰伦", "duration_s": 223})
    # 同秒同曲重复上报应去重
    play_stats.record_play("user-a", "online:kuwo:1", {"title": "晴天", "artist": "周杰伦", "duration_s": 269})
    snap = play_stats.get_snapshot("user-a")
    assert len(snap["recent"]) == 2
    assert snap["recent"][0]["title"] == "稻香"
    for period in ("week", "month", "year"):
        assert snap["periods"][period]["plays"] == 2
        assert snap["periods"][period]["duration_s"] == 492
    assert snap["periods"]["week"]["plays"] == 2
    data = play_stats.summary("user-a")
    assert data["week"]["plays"] == 2
    assert data["year"]["top_artists"][0] == {"name": "周杰伦", "plays": 2}
    assert data["recent_count"] == 2
    # 事件日志落盘，重启后 refresh 可重建
    lines = open(play_stats.play_log_path("user-a"), encoding="utf-8").read().strip().splitlines()
    assert len(lines) >= 2
    play_stats._SNAPSHOTS.clear()
    rebuilt = play_stats.refresh("user-a", "/nonexistent/music.db")
    assert len(rebuilt["recent"]) == 2
    assert rebuilt["periods"]["week"]["plays"] == 2
    assert now > 0


def test_events_outside_current_period_excluded():
    bounds = play_stats.period_bounds()
    snap = play_stats._empty_snapshot()
    play_stats._apply_event(snap, _event(bounds["week"][0] - 86400 * 40, "online:kuwo:old", "旧歌"), bounds)
    play_stats._apply_event(snap, _event(bounds["week"][0] + 60, "online:kuwo:new", "新歌"), bounds)
    assert snap["periods"]["year"]["plays"] == 2
    assert snap["periods"]["month"]["plays"] == (
        2 if bounds["month"][0] <= bounds["week"][0] - 86400 * 40 else 1)
    assert snap["periods"]["week"]["plays"] == 1
    assert len(snap["recent"]) == 2


def test_cards_and_entry_from_guid():
    play_stats.record_play("user-a", "online:kuwo:1", {"title": "晴天", "artist": "周杰伦", "duration_s": 269})
    cards = play_stats.cards("user-a", fake_official_guid)
    assert [c["name"].split(" · ")[0] for c in cards] == list(play_stats.CARD_LABELS.values())
    assert all(c["trackCount"] == 1 for c in cards)
    for cid in play_stats.CARD_IDS:
        entry = play_stats.entry_from_guid(
            appmod.resolve_real_guid(fake_official_guid(play_stats.GUID_PREFIX + cid)))
        assert entry and entry["id"] == cid
        tracks, name = play_stats.tracks_for(cid, "user-a")
        assert len(tracks) == 1 and name.startswith(play_stats.CARD_LABELS[cid])
    assert play_stats.entry_from_guid("plain-guid") is None


def test_local_play_count_delta_converted_to_events(monkeypatch):
    row = {"guid": "local-track-1", "title": "本地歌", "artists": "本地歌手",
           "album": "本地专辑", "duration_ms": 180000, "track_id": 42, "cover_guid": "cover-1"}
    calls = []

    def fake_rows(db_path, user_guid):
        calls.append(1)
        updated = "2026-12-29 10:00:00+08:00" if len(calls) >= 2 else "2020-01-01 10:00:00+08:00"
        return [(42, 2 if len(calls) >= 2 else 1, updated, row)]

    monkeypatch.setattr(play_stats, "_local_rows", fake_rows)
    play_stats.refresh("user-a")  # 首次建基线
    play_stats.refresh("user-a")  # play_count 1 -> 2 折算一条事件
    snap = play_stats.get_snapshot("user-a")
    assert snap["periods"]["week"]["plays"] == 1
    assert snap["recent"][0]["origin"] == "local"
    assert snap["recent"][0]["local_row"]["cover_guid"] == "cover-1"


def test_api_playlist_summary_and_event_report_performance():
    app.state.upstream_client = _upstream_authed()
    with TestClient(app) as client:
        # 预热假 guid 注册表
        assert client.get("/music/api/v1/playlist/list").status_code == 200
        r = client.post("/music/api/v1/event/report", json={"events": [{
            "eventType": "track_play",
            "payload": {"trackGUID": "online:kuwo:228908", "title": "晴天", "artist": "周杰伦",
                        "album": "叶惠美", "duration": 269000},
        }]})
        assert r.status_code == 200 and r.json()["code"] == 0

        t0 = time.perf_counter()
        resp = client.get("/music/api/v1/playlist/list")
        list_ms = (time.perf_counter() - t0) * 1000
        assert resp.status_code == 200
        names = [p["name"] for p in resp.json()["data"]["list"]]
        for label in play_stats.CARD_LABELS.values():
            assert any(n.startswith(label) for n in names), names
        assert list_ms < 100

        stats_guid = fake_official_guid(play_stats.GUID_PREFIX + "play-week")
        t0 = time.perf_counter()
        detail = client.get("/music/api/v1/playlist/detail", params={"guid": stats_guid})
        detail_ms = (time.perf_counter() - t0) * 1000
        assert detail.status_code == 200 and detail.json()["data"]["name"].startswith("本周播放")
        assert detail_ms < 20

        t0 = time.perf_counter()
        tracks = client.get("/music/api/v1/track/playlist-detail/list", params={"playlistGUID": stats_guid})
        tracks_ms = (time.perf_counter() - t0) * 1000
        assert tracks.status_code == 200
        assert tracks.json()["data"]["total"] >= 1
        assert tracks_ms < 100

        t0 = time.perf_counter()
        summary = client.get("/music/api/v1/play-stats/summary")
        summary_ms = (time.perf_counter() - t0) * 1000
        assert summary.status_code == 200 and summary.json()["data"]["week"]["plays"] >= 1
        assert summary_ms < 20

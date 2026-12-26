"""QQ 榜单匹配缓存与刷新兜底：重启后不丢榜、不返回空列表。"""
import json
import time

from proxy import fncharts


def _reset_maps():
    with fncharts._LOCK:
        fncharts._QQ_MATCHED_MAP.clear()
        fncharts._QQ_MATCH_TS_MAP.clear()
        fncharts._QQ_WORKER_MAP.clear()
        fncharts._QQ_COVER_MAP.clear()
        fncharts._QQ_COUNT_MAP.clear()
        fncharts._CACHE.clear()


def _track(rank, title):
    return {"title": title, "artist": "歌手", "source": "kuwo",
            "id": f"kuwo:{rank}", "guid": f"online:kuwo:{rank}", "chart_rank": rank}


def test_qq_chart_disk_cache_hit_without_network(tmp_path, monkeypatch):
    _reset_maps()
    monkeypatch.setattr(fncharts, "QQ_CHARTS_DIR", str(tmp_path / "qq_charts"))
    fncharts._QQ_COVER_MAP[26] = "https://example.invalid/chart-cover.jpg"
    matched = [_track(1, "甲"), _track(2, "乙")]
    fncharts._qq_chart_store("qq-top:26", "热歌", [{"title": "甲"}], matched)

    def boom(*args, **kwargs):
        raise AssertionError("fresh disk cache must not hit QQ or bridge")

    monkeypatch.setattr(fncharts, "_qq_hot", boom)
    monkeypatch.setattr(fncharts.httpx, "get", boom)
    tracks, name = fncharts._qq_resolved("qq-top:26")
    assert [t["title"] for t in tracks] == ["甲", "乙"]
    assert name == "热歌"
    assert fncharts.qq_chart_busy("qq-top:26") is False


def test_qq_chart_worker_incremental_and_persist(tmp_path, monkeypatch):
    _reset_maps()
    monkeypatch.setattr(fncharts, "QQ_CHARTS_DIR", str(tmp_path / "qq_charts"))
    monkeypatch.setattr(fncharts, "_allowed_sources", lambda: {"kuwo"})
    raw = [{"title": "甲", "artist": "歌手", "chart_rank": 1},
           {"title": "乙", "artist": "歌手", "chart_rank": 2},
           {"title": "丙", "artist": "歌手", "chart_rank": 3}]
    monkeypatch.setattr(fncharts, "_qq_hot", lambda topid: (raw, "热歌"))

    class Resp:
        is_success = True

        def __init__(self, kw):
            self.kw = kw

        def json(self):
            title = self.kw.split()[0]
            guid = f"online:kuwo:{title}"
            return {"items": [{"title": title, "artist": "歌手", "source": "kuwo",
                               "id": "kuwo:" + title, "guid": guid}]}

    def fake_get(url, params=None, timeout=None):
        return Resp(params["keyword"])

    monkeypatch.setattr(fncharts.httpx, "get", fake_get)
    tracks, name = fncharts._qq_resolved("qq-hot")
    assert tracks == [] and name == "热歌"
    deadline = time.time() + 5
    while fncharts.qq_chart_busy("qq-hot") and time.time() < deadline:
        time.sleep(0.02)
    assert not fncharts.qq_chart_busy("qq-hot")
    tracks, _ = fncharts._qq_resolved("qq-hot")
    assert [t["chart_rank"] for t in tracks] == [1, 2, 3]
    doc = json.loads(open(fncharts._qq_chart_path("qq-hot"), encoding="utf-8").read())
    assert [t["chart_rank"] for t in doc["matched"]] == [1, 2, 3]


def test_qq_chart_cards_expose_cover_and_full_count(tmp_path, monkeypatch):
    _reset_maps()
    monkeypatch.setattr(fncharts, "QQ_CHARTS_DIR", str(tmp_path / "qq_charts"))
    monkeypatch.setattr(fncharts, "QQ_CHART_LIMIT", 100)
    raw = [{"title": f"曲{i}", "artist": "歌手", "chart_rank": i} for i in range(1, 101)]

    def fake_hot(topid):
        time.sleep(0.4)
        fncharts._QQ_COVER_MAP[topid] = "http://y.gtimg.cn/music/photo_new/chart.jpg"
        return raw, "热歌"

    monkeypatch.setattr(fncharts, "_qq_hot", fake_hot)
    monkeypatch.setattr(fncharts, "_qq_match_worker", lambda *args: None)
    fake_guid = lambda real: ("f" * 32)
    start = time.monotonic()
    cards = fncharts.cards("u", "unused", fake_guid, enabled=["qq-hot"])
    assert time.monotonic() - start < 0.2, "首页卡片不能同步等 QQ 榜单网络"
    deadline = time.time() + 5
    while fncharts.qq_chart_busy("qq-hot") and time.time() < deadline:
        time.sleep(0.02)
    cards = fncharts.cards("u", "unused", fake_guid, enabled=["qq-hot"])
    card = next(c for c in cards if c["name"].startswith("QQ 巅峰榜"))
    assert card["coverId"] == "track_" + ("f" * 32)
    assert card["trackCount"] == 100
    assert fncharts.qq_cover_url("qq-hot") == "http://y.gtimg.cn/music/photo_new/chart.jpg"


def test_qq_chart_snapshot_never_blocks_on_hot(tmp_path, monkeypatch):
    """过期缓存刷新放进后台线程，请求路径只读快照，毫秒级返回。"""
    _reset_maps()
    monkeypatch.setattr(fncharts, "QQ_CHARTS_DIR", str(tmp_path / "qq_charts"))
    fncharts._qq_chart_store("qq-top:26", "热歌", [{"title": "甲"}], [_track(1, "甲")])
    path = fncharts._qq_chart_path("qq-top:26")
    doc = json.loads(open(path, encoding="utf-8").read())
    doc["ts"] = int(time.time() - fncharts._QQ_TTL - 10)
    json.dump(doc, open(path, "w", encoding="utf-8"), ensure_ascii=False)

    def slow_hot(topid):
        time.sleep(0.5)
        return [{"title": "新歌", "artist": "歌手", "chart_rank": 1}], "热歌"

    monkeypatch.setattr(fncharts, "_qq_hot", slow_hot)
    monkeypatch.setattr(fncharts, "_qq_match_worker", lambda *args: None)
    start = time.monotonic()
    tracks, name = fncharts._qq_snapshot("qq-top:26")
    assert time.monotonic() - start < 0.2
    assert [t["title"] for t in tracks] == ["甲"] and name == "热歌"


def test_qq_chart_stale_cache_kept_when_refresh_fails(tmp_path, monkeypatch):
    _reset_maps()
    monkeypatch.setattr(fncharts, "QQ_CHARTS_DIR", str(tmp_path / "qq_charts"))
    monkeypatch.setattr(fncharts, "_allowed_sources", lambda: {"kuwo"})
    old = [_track(1, "旧榜")]
    fncharts._qq_chart_store("qq-top:72", "动漫", [{"title": "旧榜", "artist": "歌手", "chart_rank": 1}], old)
    path = fncharts._qq_chart_path("qq-top:72")
    doc = json.loads(open(path, encoding="utf-8").read())
    doc["ts"] = int(time.time() - fncharts._QQ_TTL - 10)
    json.dump(doc, open(path, "w", encoding="utf-8"), ensure_ascii=False)

    monkeypatch.setattr(fncharts, "_qq_hot", lambda topid: (_ for _ in ()).throw(RuntimeError("qq down")))
    monkeypatch.setattr(fncharts.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bridge down")))
    tracks, name = fncharts._qq_resolved("qq-top:72")
    assert [t["title"] for t in tracks] == ["旧榜"] and name == "动漫"
    deadline = time.time() + 5
    while fncharts.qq_chart_busy("qq-top:72") and time.time() < deadline:
        time.sleep(0.02)
    tracks, _ = fncharts._qq_resolved("qq-top:72")
    assert [t["title"] for t in tracks] == ["旧榜"]


def test_qq_chart_static_cover_routes_to_chart_pic(tmp_path, monkeypatch):
    """榜单卡片封面请求必须走到 QQ 榜单封面链，不能落进官方资源 404 回退。"""
    from fastapi import Response
    from fastapi.testclient import TestClient
    from proxy import app as proxy_app

    _reset_maps()
    monkeypatch.setattr(fncharts, "QQ_CHARTS_DIR", str(tmp_path / "qq_charts"))
    fncharts._QQ_COVER_MAP[26] = "http://y.gtimg.cn/music/photo_new/chart.jpg"
    seen: dict[str, str] = {}

    async def fake_delivery(url, guid=""):
        seen["url"], seen["guid"] = url, guid
        return Response(content=b"chart-cover", media_type="image/jpeg")

    monkeypatch.setattr(proxy_app, "_online_cover_delivery", fake_delivery)
    fake = proxy_app.fake_official_guid("fnchart:qq-hot")
    with TestClient(proxy_app.app) as client:
        resp = client.get("/music/api/v1/static/cover", params={"id": "track_" + fake})
    assert resp.status_code == 200
    assert resp.content == b"chart-cover"
    assert seen["url"] == "http://y.gtimg.cn/music/photo_new/chart.jpg"
    assert seen["guid"] == "fnchart:qq-hot"


def test_qq_chart_detail_and_list_count_match(monkeypatch):
    """外部卡片 trackCount 与点进榜单曲目数一致，客户端按 size=30 也要拿到完整榜单。"""
    from fastapi.testclient import TestClient
    from proxy import app as proxy_app

    tracks = [_track(i, f"曲{i}") for i in range(1, 101)]
    monkeypatch.setattr(fncharts, "tracks_for", lambda *a, **k: (tracks, "热歌"))
    monkeypatch.setattr(fncharts, "qq_chart_busy", lambda *a: False)
    monkeypatch.setattr(fncharts, "qq_chart_count", lambda *a: 100)
    monkeypatch.setattr(proxy_app, "build_online_track", lambda it: dict(it))
    monkeypatch.setattr(proxy_app, "register_online_meta", lambda objs: None)
    monkeypatch.setattr(proxy_app, "_schedule_local_prewarm", lambda objs: None)
    monkeypatch.setattr(proxy_app, "_schedule_chart_warmup", lambda *a, **k: None)

    async def fake_auth(request, client):
        return True, "u-test", None

    async def fake_hint(objs):
        return None

    monkeypatch.setattr(proxy_app, "_probe_upstream_auth", fake_auth)
    monkeypatch.setattr(proxy_app, "mark_local_hint_on_tracks", fake_hint)
    fake = proxy_app.fake_official_guid("fnchart:qq-hot")
    with TestClient(proxy_app.app) as client:
        detail = client.get("/music/api/v1/playlist/detail", params={"guid": fake})
        listing = client.get("/music/api/v1/track/playlist-detail/list",
                             params={"playlistGUID": fake, "page": 1, "size": 30})
    assert detail.status_code == 200 and listing.status_code == 200
    assert detail.json()["data"]["trackCount"] == 100
    data = listing.json()["data"]
    assert data["total"] == 100 and len(data["list"]) == 100

    # 榜单卡片数与可下发匹配数保持一致（原始 100 首中仅 97 首匹配到可播源）
    with fncharts._LOCK:
        fncharts._QQ_MATCHED_MAP["qq-hot"] = tracks[:97]
        fncharts._QQ_MATCH_TS_MAP["qq-hot"] = time.time()
    cards = fncharts.cards("u", "unused", lambda real: "f" * 32, enabled=["qq-hot"])
    assert cards[0]["trackCount"] == 97
    assert client.get("/music/api/v1/playlist/detail", params={"guid": fake}).json()["data"]["trackCount"] == 97


def test_qq_chart_open_does_not_wait_for_match_worker(monkeypatch):
    """榜单详情与列表不等待后台匹配完成，打开即返回当前快照，避免转圈。"""
    from fastapi.testclient import TestClient
    from proxy import app as proxy_app

    tracks = [_track(i, f"曲{i}") for i in range(1, 21)]
    monkeypatch.setattr(fncharts, "tracks_for", lambda *a, **k: (tracks, "热歌"))
    busy_calls: list[str] = []
    monkeypatch.setattr(
        fncharts, "qq_chart_busy",
        lambda cid: (busy_calls.append(cid), True)[1],
    )
    monkeypatch.setattr(fncharts, "qq_chart_count", lambda *a: 100)
    monkeypatch.setattr(proxy_app, "build_online_track", lambda it: dict(it))
    monkeypatch.setattr(proxy_app, "register_online_meta", lambda objs: None)
    monkeypatch.setattr(proxy_app, "_schedule_local_prewarm", lambda objs: None)
    monkeypatch.setattr(proxy_app, "_schedule_chart_warmup", lambda *a, **k: None)

    async def fake_auth(request, client):
        return True, "u-test", None

    async def fake_hint(objs):
        return None

    monkeypatch.setattr(proxy_app, "_probe_upstream_auth", fake_auth)
    monkeypatch.setattr(proxy_app, "mark_local_hint_on_tracks", fake_hint)
    fake = proxy_app.fake_official_guid("fnchart:qq-hot")
    with TestClient(proxy_app.app) as client:
        detail = client.get("/music/api/v1/playlist/detail", params={"guid": fake})
        listing = client.get("/music/api/v1/track/playlist-detail/list",
                             params={"playlistGUID": fake, "page": 1, "size": 30})
    assert detail.status_code == 200 and listing.status_code == 200
    assert busy_calls == [], "打开榜单不应等待后台匹配 worker"
    assert len(listing.json()["data"]["list"]) == 20

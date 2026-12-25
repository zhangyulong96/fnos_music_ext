"""QQ 榜单匹配缓存与刷新兜底：重启后不丢榜、不返回空列表。"""
import json
import time

from proxy import fncharts


def _reset_maps():
    with fncharts._LOCK:
        fncharts._QQ_MATCHED_MAP.clear()
        fncharts._QQ_MATCH_TS_MAP.clear()
        fncharts._QQ_WORKER_MAP.clear()
        fncharts._CACHE.clear()


def _track(rank, title):
    return {"title": title, "artist": "歌手", "source": "kuwo",
            "id": f"kuwo:{rank}", "guid": f"online:kuwo:{rank}", "chart_rank": rank}


def test_qq_chart_disk_cache_hit_without_network(tmp_path, monkeypatch):
    _reset_maps()
    monkeypatch.setattr(fncharts, "QQ_CHARTS_DIR", str(tmp_path / "qq_charts"))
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

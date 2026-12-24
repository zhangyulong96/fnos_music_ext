"""music-bridge 缓存元数据：空白条目不能盖掉真实标题，缺失时从详情/歌词头补齐。"""
import importlib
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BRIDGE = str(ROOT / "music-bridge")
if BRIDGE not in sys.path:
    sys.path.insert(0, BRIDGE)

bridge = importlib.import_module("server")


def _reset_items(monkeypatch):
    monkeypatch.setattr(bridge, "_ITEMS", {})
    monkeypatch.setattr(bridge, "_LYRICS", {})
    monkeypatch.setattr(bridge, "_INTERNAL_TOKEN", "test-token")


def test_warmup_keeps_real_title_over_blank_history_entry(monkeypatch):
    _reset_items(monkeypatch)
    real_guid = "online:kuwo:270880103"
    sid = "kuwo:270880103"
    # 模拟桥接冷启动：play_history 里只有空标题的条目
    bridge._ITEMS[sid] = {"item": {"id": sid, "source": "kuwo", "title": "", "artist": ""},
                          "keyword": "", "ts": time.time()}
    bridge.internal_warmup(
        {"items": [{"id": sid, "guid": real_guid, "title": "愿与愁", "artist": "林俊杰",
                    "album": "重拾_快乐", "duration_s": 231}], "ids": []},
        x_internal_token="test-token",
    )
    item = bridge._ITEMS[sid]["item"]
    assert item["title"] == "愿与愁"
    assert item["artist"] == "林俊杰"
    assert item["album"] == "重拾_快乐"
    assert item["duration_s"] == 231

    # 一次缺少歌手的新预热不能抹掉已有标题
    bridge.internal_warmup(
        {"items": [{"id": sid, "title": "", "artist": "林俊杰", "album": ""}], "ids": []},
        x_internal_token="test-token",
    )
    assert bridge._ITEMS[sid]["item"]["title"] == "愿与愁"
    assert bridge._ITEMS[sid]["item"]["album"] == "重拾_快乐"

    monkeypatch.setattr(bridge.ms, "lyric_for", lambda item: "")
    info = bridge.info(id=sid)
    assert info["title"] == "愿与愁"
    assert info["artist"] == "林俊杰"


def test_info_fills_missing_metadata_from_detail_and_lyric_header(monkeypatch):
    _reset_items(monkeypatch)
    sid = "kuwo:270880103"
    bridge._ITEMS[sid] = {"item": {"id": sid, "source": "kuwo", "title": "", "artist": ""},
                          "keyword": "", "ts": time.time()}
    lyric = "[0.00]愿与愁 - 林俊杰\n[1.83]词：小寒\n[12.96]岁月在默数三四五六\n"
    monkeypatch.setattr(bridge.ms, "lyric_for", lambda item: lyric)
    monkeypatch.setattr(bridge.ms, "detail_for", lambda item: {})
    monkeypatch.setattr(bridge.ms, "cover_for", lambda item: "")
    info = bridge.info(id=sid)
    assert info["title"] == "愿与愁"
    assert info["artist"] == "林俊杰"
    assert "岁月在默数" in info["lyric"]
    assert bridge._ITEMS[sid]["item"]["title"] == "愿与愁"


def test_lyric_header_does_not_overwrite_known_title(monkeypatch):
    _reset_items(monkeypatch)
    sid = "kuwo:1"
    bridge._ITEMS[sid] = {"item": {"id": sid, "source": "kuwo", "title": "正确标题", "artist": ""},
                          "keyword": "", "ts": time.time()}
    monkeypatch.setattr(bridge.ms, "lyric_for",
                        lambda item: "[0.00]别的歌 - 林俊杰\n[1.00]正文\n")
    monkeypatch.setattr(bridge.ms, "detail_for", lambda item: {})
    monkeypatch.setattr(bridge.ms, "cover_for", lambda item: "")
    info = bridge.info(id=sid)
    assert info["title"] == "正确标题"
    assert info["artist"] == ""


def test_kuwo_lyric_timestamps_are_valid_lrc(monkeypatch):
    """酷我裸秒 time 必须转成 [mm:ss.xx]，否则客户端把整首歌词当纯文本不能滚动。"""
    monkeypatch.setattr(
        bridge.ms,
        "_kuwo_detail",
        lambda rid: {"lrclist": [
            {"time": "0.00", "lineLyric": "愿与愁 - 林俊杰"},
            {"time": "1.83", "lineLyric": "词：小寒"},
            {"time": "12.96", "lineLyric": "岁月在默数三四五六"},
            {"time": "61.54", "lineLyric": "下一分钟"},
        ]},
    )
    lyric = bridge.ms.lyric_for({"source": "kuwo", "id": "kuwo:270880103"})
    assert lyric.splitlines() == [
        "[00:00.00]愿与愁 - 林俊杰",
        "[00:01.83]词：小寒",
        "[00:12.96]岁月在默数三四五六",
        "[01:01.54]下一分钟",
    ]


def test_kuwo_missing_lyric_falls_back_to_qq_lrc(monkeypatch):
    """酷我 status=301 没有歌词时，用 QQ 音乐搜索同曲并回退标准 LRC。"""
    ms = bridge.ms
    monkeypatch.setattr(ms, "_QQ_LYRIC_CACHE", {})
    monkeypatch.setattr(ms, "_kuwo_detail", lambda rid: {})

    def fake_json(url, **kwargs):
        if "client_search_cp" in url:
            return {"data": {"song": {"list": [
                {"songmid": "001auUcH4WQs2V", "songname": "恋人",
                 "singer": [{"name": "李荣浩"}]},
            ]}}}
        if "fcg_query_lyric_new" in url:
            return {"lyric": "[ti:恋人]\n[00:00.99]恋人 - 李荣浩\n[00:03.63]第一句"}
        raise AssertionError(url)

    monkeypatch.setattr(ms, "_json", fake_json)
    lyric = ms.lyric_for({
        "source": "kuwo", "id": "kuwo:386305156",
        "title": "恋人", "artist": "李荣浩",
    })
    assert "[00:00.99]恋人 - 李荣浩" in lyric
    assert "[00:03.63]第一句" in lyric


def test_qq_lyric_fallback_rejects_unrelated_song(monkeypatch):
    ms = bridge.ms
    monkeypatch.setattr(ms, "_QQ_LYRIC_CACHE", {})
    monkeypatch.setattr(ms, "_kuwo_detail", lambda rid: {})
    monkeypatch.setattr(ms, "_json", lambda url, **kw: (
        {"data": {"song": {"list": [
            {"songmid": "bad", "songname": "你的回答", "singer": [{"name": "TF_ING张子墨"}]},
        ]}}}
        if "client_search_cp" in url else (_ for _ in ()).throw(AssertionError(url))
    ))
    assert ms.lyric_for({
        "source": "kuwo", "id": "kuwo:1", "title": "シンカ", "artist": "Ado",
    }) == ""

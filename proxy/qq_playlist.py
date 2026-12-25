"""QQ 歌单解析（对齐 Music 项目 core/qq_playlist_dl.py）：分享链接 / 纯 ID / JSON。

供 fnmusic WebUI 后端与宿主代理共同使用；解析结果落盘到共享缓存目录，
由宿主代理侧的 fncharts 后台匹配为可播在线曲目并注入首页歌单。
"""
from __future__ import annotations

import json
import os
import re
import time

import httpx

QQ_PLAYLIST_API = (
    "https://c.y.qq.com/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg"
    "?type=1&json=1&utf8=1&onlysong=0&disstid={pid}"
    "&format=json&g_tk=5381&loginUin=0&hostUin=0&platform=yqq&needNewCode=0"
)
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://y.qq.com/"}
_DEFAULT_CACHE = (
    "/vol1/@appcenter/fnmusic-ext/repo/cache/qq_playlists"
    if os.path.isdir("/vol1/@appcenter/fnmusic-ext/repo")
    else "/repo/cache/qq_playlists"
)
CACHE_DIR = os.environ.get("FNMUSIC_QQ_PLAYLIST_DIR", _DEFAULT_CACHE)


def parse_playlist_id(raw: str) -> int:
    """从分享链接或纯数字中提取歌单 ID。"""
    s = str(raw or "").strip()
    if s.isdigit():
        return int(s)
    m = re.search(r"[?&]id=(\d+)", s)
    if m:
        return int(m.group(1))
    m = re.search(r"/(?:playlist|playsquare|taoge)/(\d+)", s)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d{6,})", s)
    if m:
        return int(m.group(1))
    raise ValueError("无法从输入中解析出 QQ 歌单 ID")


def _json_input(raw: str) -> dict:
    doc = json.loads(raw)
    rows = doc.get("songs") or doc.get("tracks") or doc if isinstance(doc, dict) else doc
    if not isinstance(rows, list):
        raise ValueError("JSON 歌单格式需为歌曲数组或含 songs/tracks 数组")
    tracks = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or row.get("name") or row.get("songname") or "").strip()
        if not title:
            continue
        singer = row.get("artist") or row.get("singer") or ""
        if isinstance(singer, list):
            singer = "/".join(str(s.get("name") or "") for s in singer if isinstance(s, dict))
        tracks.append({
            "title": title,
            "artist": str(singer or "").strip(),
            "album": str(row.get("album") or row.get("albumname") or "").strip(),
            "duration_s": int(row.get("duration_s") or row.get("interval") or 0),
            "songmid": str(row.get("songmid") or row.get("mid") or ""),
            "sizeflac": int(row.get("sizeflac") or 0),
            "chart_rank": len(tracks) + 1,
        })
    if not tracks:
        raise ValueError("JSON 歌单中没有可解析的歌曲")
    pid = int(doc.get("id") or 0) if isinstance(doc, dict) else 0
    if not pid:
        h = 0
        for ch in (str(doc.get("name") or "") if isinstance(doc, dict) else "") + tracks[0]["title"]:
            h = (h * 31 + ord(ch)) & 0xFFFFFFFF
        pid = 100000000 + h
    return {"id": pid, "title": str(doc.get("name") or doc.get("title") or "导入歌单")
            if isinstance(doc, dict) else "导入歌单", "tracks": tracks, "ts": int(time.time())}


def fetch(raw: str) -> dict:
    """解析 QQ 歌单链接 / ID / JSON，返回原始曲目列表。"""
    s = str(raw or "").strip()
    if not s:
        raise ValueError("请输入 QQ 歌单链接、ID 或 JSON")
    if s.startswith("{") or s.startswith("["):
        return _json_input(s)
    pid = parse_playlist_id(s)
    try:
        r = httpx.get(QQ_PLAYLIST_API.format(pid=pid), headers=HEADERS, timeout=12)
        r.raise_for_status()
        doc = r.json()
    except Exception as e:
        raise ValueError(f"QQ 歌单接口请求失败：{e}") from None
    if int(doc.get("code") or 0) != 0:
        raise ValueError(f"QQ 歌单接口返回 code={doc.get('code')}（歌单可能不存在或为私有）")
    cdlist = doc.get("cdlist") or []
    if not isinstance(cdlist, list) or not cdlist:
        raise ValueError("QQ 歌单返回缺少 cdlist")
    cd = cdlist[0]
    title = str(cd.get("dissname") or "").strip() or f"QQ 歌单 {pid}"
    tracks = []
    for entry in (cd.get("songlist") or []):
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("songname") or "").strip()
        if not name:
            continue
        singers = entry.get("singer") or []
        artist = "/".join(str(x.get("name") or "") for x in singers if isinstance(x, dict) and x.get("name"))
        tracks.append({
            "title": name,
            "artist": artist,
            "album": str(entry.get("albumname") or ""),
            "duration_s": int(entry.get("interval") or 0),
            "songmid": str(entry.get("songmid") or ""),
            "sizeflac": int(entry.get("sizeflac") or 0),
            "chart_rank": len(tracks) + 1,
        })
    if not tracks:
        raise ValueError(f"QQ 歌单「{title}」没有返回歌曲")
    return {"id": pid, "title": title, "tracks": tracks, "ts": int(time.time())}


def _path(pid: int) -> str:
    return os.path.join(CACHE_DIR, f"{int(pid)}.json")


def save(raw: str) -> dict:
    """解析并保存歌单；已匹配的可播结果在重解析时保留。"""
    doc = fetch(raw)
    pid = int(doc["id"])
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = _path(pid)
    if os.path.isfile(path):
        try:
            old = json.load(open(path, encoding="utf-8"))
            if old.get("resolved"):
                doc["resolved"] = old["resolved"]
                doc["resolved_ts"] = old.get("resolved_ts", 0)
        except Exception:
            pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    os.replace(tmp, path)
    return doc


def list_saved() -> list[dict]:
    out = []
    if not os.path.isdir(CACHE_DIR):
        return out
    for fn in os.listdir(CACHE_DIR):
        if not fn.endswith(".json"):
            continue
        try:
            doc = json.load(open(os.path.join(CACHE_DIR, fn), encoding="utf-8"))
            out.append({
                "id": doc.get("id"),
                "title": doc.get("title"),
                "count": len(doc.get("tracks") or []),
                "resolved": len(doc.get("resolved") or []),
                "ts": doc.get("ts"),
            })
        except Exception:
            continue
    return sorted(out, key=lambda d: d.get("ts") or 0, reverse=True)


def get_saved(pid: int) -> dict | None:
    path = _path(pid)
    if not os.path.isfile(path):
        return None
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:
        return None


def remove_saved(pid: int) -> bool:
    path = _path(pid)
    if os.path.isfile(path):
        os.remove(path)
        return True
    return False

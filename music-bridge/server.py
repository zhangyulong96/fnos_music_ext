"""fnmusic 代理的 musicdl 契约适配服务，后端复用 Music 项目音源算法。

启动：python3 /repo/music-bridge/server.py
监听：127.0.0.1:8769；代理通过 FNMUSIC_MUSICDL_URL=http://127.0.0.1:8769 接入。
完整实现 /search、/info、/stream、/internal/resolve、/internal/stream，
与官方 musicdl-service 协议一致，使宿主代理无需改动即可走酷我/咪咕直链。
"""

from __future__ import annotations

import os
import glob
import json
import re
import secrets
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import requests
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import RedirectResponse, StreamingResponse

import music_source as ms
from track_dedup import dedup_merge

app = FastAPI(title="fnmusic-music-bridge")

_LOCK = threading.RLock()
_SEARCH_TTL = 300.0
_ITEM_TTL = 4 * 3600.0
_URL_TTL = 900.0
_LYRIC_TTL = 3600.0
_LYRIC_EMPTY_TTL = 60.0
_CACHE_FILE = "/data/bridge_cache.json"
_REPO_DIR = "/repo"
_WARM_INTERVAL = 600.0
_WARM_WORKERS = 2
_WARM_MAX = 60
_INTERNAL_TOKEN = os.environ.get("FNMUSIC_INTERNAL_TOKEN", "").strip()

_SEARCH_CACHE: dict[tuple[str, int, str], tuple[float, list[dict]]] = {}
_ITEMS: dict[str, dict[str, Any]] = {}       # id -> {"item": dict, "keyword": str, "ts": float}
_URLS: dict[str, dict[str, Any]] = {}        # id -> {"ts", "url", "source", "ext", "headers"}
_LYRICS: dict[str, tuple[float, str]] = {}
_SELECTIONS: dict[str, dict[str, Any]] = {}  # selection_id -> description
_WARM_QUEUE: deque[str] = deque()
_WARM_BUSY = 0
_WARM_STATE = {"running": False, "last": 0.0, "count": 0}


def _authorized(token: str | None) -> bool:
    return bool(_INTERNAL_TOKEN) and bool(token) and secrets.compare_digest(token, _INTERNAL_TOKEN)


def _require_internal(token: str | None) -> None:
    if not _authorized(token):
        raise HTTPException(503, "internal authentication unavailable")


def _gc() -> None:
    now = time.time()
    with _LOCK:
        for k in [k for k, (ts, _) in _SEARCH_CACHE.items() if now - ts > _SEARCH_TTL]:
            _SEARCH_CACHE.pop(k, None)
        for k in [k for k, v in _ITEMS.items() if now - v["ts"] > _ITEM_TTL]:
            _ITEMS.pop(k, None)
            _URLS.pop(k, None)
            _LYRICS.pop(k, None)
        for k in [k for k, v in _URLS.items() if now - v["ts"] > _URL_TTL]:
            _URLS.pop(k, None)
        for k, (ts, lyric) in list(_LYRICS.items()):
            if now - ts > (_LYRIC_EMPTY_TTL if not lyric else _LYRIC_TTL):
                _LYRICS.pop(k, None)
        for k in [k for k, v in _SELECTIONS.items() if float(v.get("reuse_deadline") or 0) <= now]:
            _SELECTIONS.pop(k, None)
        while len(_SELECTIONS) >= 512:
            _SELECTIONS.pop(next(iter(_SELECTIONS)))


def _public(item: dict) -> dict:
    return {k: v for k, v in item.items() if not k.startswith("_")}


def _ensure_item(song_id: str) -> dict | None:
    """搜索缓存缺失时按 kuwo:<rid> / migu:<id> 构造最小曲目，支持榜单/收藏直接点播。"""
    if not song_id or ":" not in song_id:
        return None
    source, rid = song_id.split(":", 1)
    if source not in ("kuwo", "migu") or not rid:
        return None
    item = {"id": song_id, "source": source, "_rid": rid,
            "title": "", "artist": "", "album": ""}
    if source == "migu" and ":" in rid:
        rid, copyright_id = rid.split(":", 1)
        item["_rid"] = rid
        item["_copyright_id"] = copyright_id
    with _LOCK:
        entry = _ITEMS.get(song_id)
        if entry:
            return entry["item"]
        _ITEMS[song_id] = {"item": item, "keyword": "", "ts": time.time()}
    return item


def _merge_item_fields(existing: dict, incoming: dict, *, overwrite: bool = False) -> dict:
    """把新拿到的曲目元数据并入缓存条目，空值不覆盖已有真实字段。

    overwrite=True 用于新鲜搜索结果（更新已知展示信息），仍保留删除不掉的内部字段；
    overwrite=False 用于榜单/收藏预热（只补空缺，幂等）。
    """
    if not isinstance(incoming, dict):
        return existing
    for key, value in incoming.items():
        if value is None or value == "" or value == [] or value == {}:
            continue
        if overwrite or key.startswith("_") or not existing.get(key):
            existing[key] = value
    return existing


def _fill_from_lyric_header(item: dict, lyric: str) -> None:
    """标题或歌手仍缺失时，用 LRC 首行「歌名 - 歌手」头补齐（平台常见形态）。"""
    title = str(item.get("title") or "").strip()
    artist = str(item.get("artist") or "").strip()
    if (title and artist) or not lyric:
        return
    for raw in lyric.splitlines()[:8]:
        line = re.sub(r"^\s*\[[^\]]*\]\s*", "", raw).strip()
        if not line:
            continue
        match = re.match(r"^(.+?)\s+-\s+(.+)$", line)
        if not match:
            break
        head, tail = match.group(1).strip(), match.group(2).strip()
        if not title and not artist:
            item["title"], item["artist"] = head, tail
        elif title and not artist and head == title:
            item["artist"] = tail
        elif artist and not title and tail == artist:
            item["title"] = head
        break


def _enrich_item(item: dict, lyric: str = "") -> None:
    """补全缓存条目缺失的元数据：平台详情优先，歌词头兜底。"""
    detail = {}
    try:
        detail = ms.detail_for(item) or {}
    except Exception:
        detail = {}
    if isinstance(detail, dict):
        for key in ("title", "artist", "album", "cover_url", "duration_s"):
            value = detail.get(key)
            if value and not item.get(key):
                item[key] = value
    _fill_from_lyric_header(item, lyric)


def _load_cache() -> None:
    if not os.path.isfile(_CACHE_FILE):
        return
    try:
        with open(_CACHE_FILE, encoding="utf-8") as fp:
            data = json.load(fp)
        now = time.time()
        with _LOCK:
            for sid, entry in (data.get("items") or {}).items():
                if isinstance(entry, dict) and isinstance(entry.get("item"), dict):
                    _ITEMS[sid] = {"item": entry["item"], "keyword": entry.get("keyword", ""),
                                   "ts": float(entry.get("ts") or now)}
            for sid, res in (data.get("urls") or {}).items():
                if isinstance(res, dict) and res.get("url") and now - float(res.get("ts") or 0) <= _URL_TTL:
                    _URLS[sid] = res
            for sid, pair in (data.get("lyrics") or {}).items():
                if isinstance(pair, list) and len(pair) == 2 and pair[1]:
                    ts = float(pair[0] or 0)
                    if now - ts <= _LYRIC_TTL:
                        _LYRICS[sid] = (ts, pair[1])
    except Exception:
        pass


def _save_cache() -> None:
    if not os.path.isdir(os.path.dirname(_CACHE_FILE) or ""):
        return
    with _LOCK:
        payload = {
            "items": dict(_ITEMS),
            "urls": {k: v for k, v in _URLS.items() if time.time() - v["ts"] <= _URL_TTL},
            "lyrics": {k: list(v) for k, v in _LYRICS.items() if v[1]},
        }
    tmp = _CACHE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False)
        os.replace(tmp, _CACHE_FILE)
    except Exception:
        pass


def _extract_repo_ids() -> list[tuple[str, dict]]:
    """从收藏、播放历史、QQ 歌单缓存提取在线曲目，常驻预热直接按 rid 命中。"""
    found: dict[str, dict] = {}
    patterns = (
        os.path.join(_REPO_DIR, "online_favorites", "*.json"),
        os.path.join(_REPO_DIR, "play_history", "*.json"),
        os.path.join(_REPO_DIR, "cache", "qq_playlists", "*.json"),
    )
    for path in [p for pat in patterns for p in glob.glob(pat)]:
        try:
            with open(path, encoding="utf-8", errors="replace") as fp:
                data = json.load(fp)
        except Exception:
            continue
        if isinstance(data, dict):
            rows = data.get("items") or data.get("tracks") or []
        elif isinstance(data, list):
            rows = data
        else:
            continue
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            track = row.get("track") if isinstance(row.get("track"), dict) else row
            guid = str(row.get("guid") or track.get("guid") or "")
            if not guid.startswith("online:"):
                continue
            sid = guid.split(":", 1)[1]
            if sid.startswith(("kuwo:", "migu:")) and sid not in found:
                found[sid] = {
                    "title": str(track.get("title") or ""),
                    "artist": str(track.get("artist") or ""),
                    "source": str(track.get("source") or sid.split(":", 1)[0]),
                }
    return list(found.items())


def _warm_one(sid: str) -> None:
    try:
        res = _resolve_stream_url(sid, "lossless")
    except Exception:
        res = None
    try:
        with _LOCK:
            cached = _LYRICS.get(sid)
        if not cached or not cached[1]:
            item = (_ITEMS.get(sid) or {}).get("item") or _ensure_item(sid)
            if item:
                lyric = ms.lyric_for(item)
                if lyric:
                    with _LOCK:
                        _LYRICS[sid] = (time.time(), lyric)
    except Exception:
        pass
    if res is None:
        with _LOCK:
            _URLS.pop(sid, None)


def _warmup_all() -> None:
    global _WARM_STATE
    if _WARM_STATE["running"]:
        return
    _WARM_STATE["running"] = True
    try:
        rows = _extract_repo_ids()
        now = time.time()
        with _LOCK:
            for sid, meta in rows:
                entry = _ITEMS.get(sid)
                if entry:
                    for k, v in meta.items():
                        if v and not entry["item"].get(k):
                            entry["item"][k] = v
                else:
                    item = {"id": sid, "source": sid.split(":", 1)[0],
                            "_rid": sid.split(":", 1)[1], **meta}
                    _ITEMS[sid] = {"item": item, "keyword": "", "ts": now}
        todo = [sid for sid, _ in rows
                if sid not in _URLS or not (_LYRICS.get(sid) or ("", ""))[1]][:_WARM_MAX]
        if todo:
            with ThreadPoolExecutor(max_workers=_WARM_WORKERS) as pool:
                list(pool.map(_warm_one, todo))
        _save_cache()
        _WARM_STATE.update(last=time.time(), count=len(todo))
    except Exception:
        pass
    finally:
        _WARM_STATE["running"] = False


def _maintenance_loop() -> None:
    while True:
        time.sleep(_WARM_INTERVAL)
        _warmup_all()
        _save_cache()


def _media_headers(source: str) -> dict[str, str]:
    h = {"User-Agent": ms.UA, "Accept-Encoding": "identity"}
    if source == "kuwo":
        h["Referer"] = "http://www.kuwo.cn/"
    elif source == "migu":
        h["Referer"] = "https://h5.nf.migu.cn/"
    elif source == "qq":
        h["Referer"] = "https://y.qq.com/"
    return h


@app.get("/healthz")
def healthz():
    _gc()
    return {
        "ok": True,
        "sources": ["kuwo", "migu"],
        "engine": "music-bridge",
        "internal_auth": bool(_INTERNAL_TOKEN),
        "cache_size": len(_ITEMS),
        "cache_entries": len(_SEARCH_CACHE),
        "warmup": {**_WARM_STATE, "queue": len(_WARM_QUEUE)},
    }


@app.get("/sources")
def sources():
    return {"enabled": ["kuwo", "migu"], "registered": ["KuwoMusicClient", "MiguMusicClient"]}


def _selected_sources(raw: str) -> tuple[bool, bool]:
    sel = {s.strip().lower().removesuffix("musicclient") for s in str(raw or "").split(",") if s.strip()}
    if not sel or "all" in sel:
        return True, True
    return "kuwo" in sel, "migu" in sel


def _query_sources(keyword: str, limit: int, sources: str) -> tuple[list[dict], dict[str, str]]:
    """酷我优先、咪咕按需补足（与 Music 桌面端一致），避免默认搜索白等慢源。"""
    want_kuwo, want_migu = _selected_sources(sources)
    out: list[dict] = []
    errors: dict[str, str] = {}
    if want_kuwo:
        try:
            out.extend(ms.kuwo_search(keyword, 0, limit))
        except Exception as exc:
            errors["kuwo"] = str(exc)[:200]
    if want_migu and (len(out) < limit or not want_kuwo):
        try:
            out.extend(ms.migu_search(keyword, 1, limit - len(out) if want_kuwo else limit))
        except Exception as exc:
            errors["migu"] = str(exc)[:200]
    if not out and errors:
        raise ms.SourceException("在线搜索失败：" + "；".join(errors.values()))
    # 酷我优先，咪咕补足；用与 Music 一致的去重算法消除跨平台同曲
    kuwo = [it for it in out if it.get("source") == "kuwo"]
    migu = [it for it in out if it.get("source") != "kuwo"]
    merged, _stats = dedup_merge([], kuwo + migu)
    return merged[:limit], errors


def _warmup_urls(items: list[dict]) -> None:
    """后台预热全部搜索结果的直链与歌词，点歌即命中缓存。

    最新搜索优先、最多 3 个 worker、单次最多 30 首，避免旧关键词积压。
    """
    global _WARM_BUSY
    with _LOCK:
        # 最新搜索优先：清空尚未开始的旧预热任务，用户当前结果先命中缓存
        _WARM_QUEUE.clear()
        for it in items[:30]:
            sid = it["id"]
            if sid not in _URLS and sid not in _WARM_QUEUE:
                _WARM_QUEUE.append(sid)
        need = min(3 - _WARM_BUSY, len(_WARM_QUEUE))
        if need <= 0:
            return
        _WARM_BUSY += need
    for _ in range(need):
        threading.Thread(target=_warm_loop, daemon=True).start()


def _warm_loop() -> None:
    global _WARM_BUSY
    while True:
        with _LOCK:
            if not _WARM_QUEUE:
                _WARM_BUSY -= 1
                return
            sid = _WARM_QUEUE.popleft()
        try:
            _warm_one(sid)
        except Exception:
            pass


@app.get("/search")
def search(keyword: str = Query(..., min_length=1),
           limit: int = Query(20, ge=1, le=30),
           sources: str = Query("")):
    _gc()
    key = (keyword.strip(), limit, sources.strip())
    with _LOCK:
        hit = _SEARCH_CACHE.get(key)
        if hit:
            _warmup_urls(hit[1])
            return {"ok": True, "cached": True, "keyword": keyword, "items": hit[1],
                    "errors": {}, "engine": "music-bridge"}
    try:
        items, errors = _query_sources(keyword.strip(), limit, sources)
    except Exception as exc:
        raise HTTPException(502, str(exc)) from exc
    now = time.time()
    with _LOCK:
        for it in items:
            entry = _ITEMS.get(it["id"])
            if isinstance(entry, dict) and isinstance(entry.get("item"), dict):
                _merge_item_fields(entry["item"], it, overwrite=True)
                entry["keyword"] = keyword.strip()
                entry["ts"] = now
            else:
                _ITEMS[it["id"]] = {"item": it, "keyword": keyword.strip(), "ts": now}
        public = [_public((_ITEMS.get(it["id"]) or {}).get("item") or it) for it in items]
        _SEARCH_CACHE[key] = (now, public)
    _warmup_urls(items)
    return {"ok": True, "cached": False, "keyword": keyword, "items": public,
            "errors": errors, "engine": "music-bridge"}


@app.get("/info")
def info(id: str = Query(..., min_length=1)):
    _gc()
    with _LOCK:
        entry = _ITEMS.get(id)
        if not entry:
            entry = {"item": _ensure_item(id)} if _ensure_item(id) else None
    if not entry or not entry.get("item"):
        raise HTTPException(404, f"song id {id!r} not found in cache: re-search keyword and source once, then retry")
    item = entry["item"]
    lyric = ""
    with _LOCK:
        cached = _LYRICS.get(id)
        if cached:
            lyric = cached[1]
    if not cached:
        lyric = ms.lyric_for(item)
        with _LOCK:
            _LYRICS[id] = (time.time(), lyric)
    # 持久化缓存里可能还留着旧版裸秒时间戳（[12.96]），输出前统一纠正，
    # 否则重建容器后仍会返回客户端无法滚动的纯文本歌词。
    lyric = ms.normalize_lrc_timestamps(lyric)
    pub = _public(item)
    if not pub.get("title") or not pub.get("artist"):
        _enrich_item(item, lyric)
        pub = _public(item)
    if not pub.get("cover_url"):
        cover = ms.cover_for(item)
        if cover:
            item["cover_url"] = cover
            pub["cover_url"] = cover
    return {
        "ok": True,
        "id": pub.get("id"),
        "source": pub.get("source"),
        "title": pub.get("title"),
        "artist": pub.get("artist"),
        "album": pub.get("album"),
        "duration_s": pub.get("duration_s"),
        "ext": pub.get("ext"),
        "protocol": pub.get("protocol", ""),
        "delivery": pub.get("delivery", ""),
        "quality": pub.get("quality", ""),
        "bitrate": pub.get("bitrate", 0),
        "samplerate": pub.get("samplerate", 0),
        "file_size": pub.get("file_size"),
        "cover_url": pub.get("cover_url"),
        "lyric": lyric,
    }


def _resolve_stream_url(id: str, quality: str,
                        exclude: set[str] | list[str] | None = None,
                        refresh_qq: bool = False) -> dict[str, Any]:
    with _LOCK:
        cached = _URLS.get(id)
        # 无损请求命中已缓存的有损直链时不能复用：重新解析，给 flac 源一次机会。
        lossy_cached = bool(cached) and str(cached.get("ext") or "").lower() in ("mp3", "m4a", "aac")
        if cached and time.time() - cached["ts"] <= _URL_TTL and not (
                quality != "mp3" and lossy_cached):
            return cached
        if lossy_cached:
            _URLS.pop(id, None)
        entry = _ITEMS.get(id)
        if not entry:
            entry = {"item": _ensure_item(id)} if _ensure_item(id) else None
    if not entry or not entry.get("item"):
        raise HTTPException(404, f"song id {id!r} not found in cache")
    item = entry["item"]
    q = "128" if quality == "mp3" else "lossless"
    try:
        url, source, ext = ms.resolve_url(item, q, exclude=exclude, refresh_qq=refresh_qq)
    except Exception as exc:
        raise HTTPException(502, f"failed to resolve url for {id}: {exc}") from exc
    res = {"ts": time.time(), "url": url, "source": source,
           "ext": ext, "headers": _media_headers(source)}
    with _LOCK:
        _URLS[id] = res
    return res


@app.post("/internal/warmup")
def internal_warmup(payload: dict[str, Any],
                    x_internal_token: str | None = Header(None, alias="X-Internal-Token")):
    _require_internal(x_internal_token)
    global _WARM_BUSY
    ids = payload.get("ids") or []
    items = payload.get("items") or []
    now = time.time()
    with _LOCK:
        for it in items[:60]:
            sid = str(it.get("id") or "")
            if sid:
                incoming = {**it, "id": sid, "source": it.get("source") or sid.split(":", 1)[0]}
                entry = _ITEMS.get(sid)
                if isinstance(entry, dict) and isinstance(entry.get("item"), dict):
                    _merge_item_fields(entry["item"], incoming, overwrite=False)
                    entry["ts"] = now
                else:
                    _ITEMS[sid] = {"item": incoming, "keyword": "", "ts": now}
        added = 0
        for raw in ids[:60]:
            sid = str(raw or "")
            if sid.startswith("online:"):
                sid = sid[len("online:"):]
            if ":" not in sid:
                continue
            if sid not in _URLS and sid not in _WARM_QUEUE:
                _WARM_QUEUE.append(sid)
                added += 1
        need = min(3 - _WARM_BUSY, len(_WARM_QUEUE))
        if need > 0:
            _WARM_BUSY += need
    for _ in range(need):
        threading.Thread(target=_warm_loop, daemon=True).start()
    return {"ok": True, "queued": added, "queue": len(_WARM_QUEUE)}


@app.get("/internal/resolve")
def internal_resolve(id: str = Query(..., min_length=1),
                     quality: str = Query(""),
                     x_internal_token: str | None = Header(None, alias="X-Internal-Token")):
    _require_internal(x_internal_token)
    _gc()
    try:
        res = _resolve_stream_url(id, quality)
    except HTTPException as exc:
        raise HTTPException(404 if exc.status_code == 404 else 502, detail=exc.detail) from exc
    now = time.time()
    description: dict[str, Any] = {
        "ok": True,
        "provider": "musicdl",
        "platform": res["source"],
        "canonical_id": id,
        "url": res["url"],
        "server_headers": res["headers"],
        "protocol": "http",
        "ext": res["ext"],
        "actual_quality": "unknown",
        "file_size": None,
        "resolved_at": now,
        "reuse_deadline": now + _URL_TTL,
        "upstream_expires_at": None,
        "expiry_source": "policy",
    }
    with _LOCK:
        for k in [k for k, v in _SELECTIONS.items() if float(v.get("reuse_deadline") or 0) <= now]:
            _SELECTIONS.pop(k, None)
        selection = secrets.token_urlsafe(24)
        description["selection_id"] = selection
        _SELECTIONS[selection] = description
    return description


def _proxy_stream(url: str, headers: dict[str, str],
                  range_header: str | None, ext: str = ""):
    h = dict(headers)
    if range_header:
        h["Range"] = range_header
    try:
        up = requests.get(url, headers=h, stream=True, timeout=(6.0, 30.0))
    except Exception as exc:
        raise HTTPException(502, f"failed to fetch stream from source: {exc}") from exc
    if up.status_code >= 400:
        up.close()
        raise HTTPException(502, f"source returned {up.status_code}")
    out_headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    if ext:
        out_headers["x-audio-ext"] = ext
    for k in ("Content-Type", "Content-Length", "Content-Range"):
        val = up.headers.get(k)
        if val:
            out_headers[k] = val
    status = 206 if "Content-Range" in out_headers or up.status_code == 206 else 200

    def gen():
        try:
            for chunk in up.iter_content(64 * 1024):
                if chunk:
                    yield chunk
        finally:
            up.close()

    return StreamingResponse(gen(), status_code=status, headers=out_headers)


@app.get("/internal/stream")
def internal_stream(selection: str = Query(..., min_length=1),
                    range_header: str | None = Header(None, alias="Range"),
                    x_internal_token: str | None = Header(None, alias="X-Internal-Token")):
    _require_internal(x_internal_token)
    with _LOCK:
        desc = _SELECTIONS.get(selection)
    if desc is None or float(desc.get("reuse_deadline") or 0) <= time.time():
        raise HTTPException(409, "selection expired; restart required")
    return _proxy_stream(desc["url"], desc["server_headers"], range_header)


@app.get("/stream")
def stream(id: str = Query(...),
           proxy: bool = Query(False),
           quality: str = Query(""),
           fresh: bool = Query(False),
           range_header: str | None = Header(None, alias="Range")):
    if fresh:
        with _LOCK:
            _URLS.pop(id, None)
    res = _resolve_stream_url(id, quality)
    if not proxy:
        return RedirectResponse(res["url"], status_code=302)
    try:
        return _proxy_stream(res["url"], res["headers"], range_header, res.get("ext", ""))
    except HTTPException:
        with _LOCK:
            _URLS.pop(id, None)
        if res.get("source") == "qq":
            # QQ vkey 有时效，代理直链失败时重新取一次直链，不把 "qq" 当作失败源跳过。
            try:
                res = _resolve_stream_url(id, quality, refresh_qq=True)
            except HTTPException:
                with _LOCK:
                    _URLS.pop(id, None)
                raise
            return _proxy_stream(res["url"], res["headers"], range_header, res.get("ext", ""))
        try:
            res = _resolve_stream_url(id, quality, exclude=[res.get("source")])
        except HTTPException:
            with _LOCK:
                _URLS.pop(id, None)
            raise
    return _proxy_stream(res["url"], res["headers"], range_header, res.get("ext", ""))


if __name__ == "__main__":
    _load_cache()
    threading.Thread(target=lambda: (time.sleep(3), _warmup_all(), _maintenance_loop()), daemon=True).start()
    uvicorn.run(app, host="0.0.0.0", port=8769, log_level="info")

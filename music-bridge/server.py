"""fnmusic 代理的 musicdl 契约适配服务，后端复用 Music 项目音源算法。

启动：python3 /repo/music-bridge/server.py
监听：127.0.0.1:8769；代理通过 FNMUSIC_MUSICDL_URL=http://127.0.0.1:8769 接入。
"""

from __future__ import annotations

import threading
import time
from typing import Any

import requests
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import RedirectResponse, StreamingResponse

import music_source as ms

app = FastAPI(title="fnmusic-music-bridge")

_LOCK = threading.RLock()
_SEARCH_TTL = 300.0
_ITEM_TTL = 4 * 3600.0
_URL_TTL = 300.0
_LYRIC_TTL = 3600.0

_SEARCH_CACHE: dict[tuple[str, int], tuple[float, list[dict]]] = {}
_ITEMS: dict[str, dict[str, Any]] = {}       # id -> {"item": dict, "keyword": str, "ts": float}
_URLS: dict[str, tuple[float, str, str, str]] = {}  # id -> (ts, url, source, ext)
_LYRICS: dict[str, tuple[float, str]] = {}


def _gc() -> None:
    now = time.time()
    with _LOCK:
        for k in [k for k, (ts, _) in _SEARCH_CACHE.items() if now - ts > _SEARCH_TTL]:
            _SEARCH_CACHE.pop(k, None)
        for k in [k for k, v in _ITEMS.items() if now - v["ts"] > _ITEM_TTL]:
            _ITEMS.pop(k, None)
            _URLS.pop(k, None)
            _LYRICS.pop(k, None)
        for k in [k for k, (ts, *_rest) in _URLS.items() if now - ts > _URL_TTL]:
            _URLS.pop(k, None)
        for k in [k for k, (ts, _) in _LYRICS.items() if now - ts > _LYRIC_TTL]:
            _LYRICS.pop(k, None)


def _public(item: dict) -> dict:
    return {k: v for k, v in item.items() if not k.startswith("_")}


@app.get("/healthz")
def healthz():
    _gc()
    return {
        "ok": True,
        "sources": ["kuwo", "migu"],
        "engine": "music-bridge",
        "cache_size": len(_ITEMS),
        "cache_entries": len(_SEARCH_CACHE),
    }


@app.get("/sources")
def sources():
    return {"enabled": ["kuwo", "migu"], "registered": ["KuwoMusicClient", "MiguMusicClient"]}


@app.get("/search")
def search(keyword: str = Query(..., min_length=1),
           limit: int = Query(20, ge=1, le=30),
           sources: str = Query("")):
    _gc()
    key = (keyword.strip(), limit)
    with _LOCK:
        hit = _SEARCH_CACHE.get(key)
        if hit:
            return {"ok": True, "cached": True, "keyword": keyword, "items": hit[1],
                    "errors": {}, "engine": "music-bridge"}
    try:
        items = ms.search_online(keyword.strip(), limit)
    except Exception as exc:
        raise HTTPException(502, str(exc)) from exc
    now = time.time()
    public = [_public(it) for it in items]
    with _LOCK:
        for it in items:
            _ITEMS[it["id"]] = {"item": it, "keyword": keyword.strip(), "ts": now}
        _SEARCH_CACHE[key] = (now, public)
    return {"ok": True, "cached": False, "keyword": keyword, "items": public,
            "errors": {}, "engine": "music-bridge"}


@app.get("/info")
def info(id: str = Query(..., min_length=1)):
    _gc()
    with _LOCK:
        entry = _ITEMS.get(id)
    if not entry:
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
    pub = _public(item)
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


def _resolve_stream_url(id: str, quality: str) -> tuple[str, str, str]:
    with _LOCK:
        cached = _URLS.get(id)
        if cached and time.time() - cached[0] <= _URL_TTL:
            return cached[1], cached[2], cached[3]
        entry = _ITEMS.get(id)
    if not entry:
        raise HTTPException(404, f"song id {id!r} not found in cache")
    item = entry["item"]
    q = "128" if quality == "mp3" else "lossless"
    try:
        url, source, ext = ms.resolve_url(item, q)
    except Exception as exc:
        raise HTTPException(502, f"failed to resolve url for {id}: {exc}") from exc
    with _LOCK:
        _URLS[id] = (time.time(), url, source, ext)
    return url, source, ext


@app.get("/stream")
def stream(id: str = Query(...),
           proxy: bool = Query(False),
           quality: str = Query(""),
           range_header: str | None = Header(None, alias="Range")):
    url, _src, _ext = _resolve_stream_url(id, quality)
    if not proxy:
        return RedirectResponse(url, status_code=302)
    headers = {"User-Agent": ms.UA, "Referer": "http://www.kuwo.cn/"}
    if range_header:
        headers["Range"] = range_header
    try:
        up = requests.get(url, headers=headers, stream=True, timeout=(6.0, 30.0))
    except Exception as exc:
        with _LOCK:
            _URLS.pop(id, None)
        raise HTTPException(502, f"failed to fetch stream from source for {id}: {exc}") from exc
    if up.status_code >= 400:
        with _LOCK:
            _URLS.pop(id, None)
        up.close()
        # 上游签名短时失效时重新解析一次直链
        url, _src, _ext = _resolve_stream_url(id, quality)
        try:
            up = requests.get(url, headers=headers, stream=True, timeout=(6.0, 30.0))
        except Exception as exc:
            with _LOCK:
                _URLS.pop(id, None)
            raise HTTPException(502, f"failed to fetch stream from source for {id}: {exc}") from exc
        if up.status_code >= 400:
            with _LOCK:
                _URLS.pop(id, None)
            up.close()
            raise HTTPException(502, f"source returned {up.status_code} for {id}")
    out_headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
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


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8769, log_level="info")

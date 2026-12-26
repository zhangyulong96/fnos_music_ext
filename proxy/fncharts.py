"""fnmusic 自有榜单：本地热榜 / 在线热榜 / QQ 巅峰榜。

数据源全部来自 fnmusic 自身（官方 music.db 播放统计、代理 play_history、
QQ 音乐实时榜单），不依赖外部 Music 项目。曲目由 app.py 按本地/在线形态下发。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from collections import Counter
from urllib.parse import quote

import httpx

try:
    from . import recommend as dailyrec
except ImportError:  # uvicorn --app-dir proxy
    import recommend as dailyrec  # type: ignore

GUID_PREFIX = "fnchart:"
QQ_RANKS = ("https://c.y.qq.com/v8/fcg-bin/fcg_myqq_toplist.fcg"
            "?format=json&g_tk=5381&platform=yqq&needNewCode=0")
QQ_CHART = ("https://c.y.qq.com/v8/fcg-bin/fcg_v8_toplist_cp.fcg"
            "?topid={topid}&format=json&page=detail&type=top&song_begin=0"
            "&song_num={limit}&g_tk=5381&platform=yqq&needNewCode=0")
QQ_TOPID = 26  # 巅峰榜·热歌榜（保留兼容）
try:
    QQ_CHART_LIMIT = max(1, min(300, int(os.environ.get("FNMUSIC_QQ_CHART_LIMIT", "100"))))
except (TypeError, ValueError):
    QQ_CHART_LIMIT = 100
QQ_TOPLISTS = [
    (26, "QQ 巅峰榜·热歌"),
    (27, "QQ 巅峰榜·新歌"),
    (62, "QQ 飙升榜"),
    (4, "QQ 巅峰榜·流行指数"),
    (5, "QQ 巅峰榜·内地"),
    (3, "QQ 巅峰榜·欧美"),
    (60, "QQ 抖音热歌榜"),
    (58, "QQ 说唱榜"),
    (59, "QQ 香港地区榜"),
    (63, "QQ DJ舞曲榜"),
    (65, "QQ 国风热歌榜"),
    (72, "QQ 动漫音乐榜"),
]
QQ_TOPNAMES = dict(QQ_TOPLISTS)
ENV_PATH = "/vol1/@appcenter/fnmusic-ext/repo/.env"
OPS_LOG = "/vol1/@appcenter/fnmusic-ext/repo/logs/proxy-ops.log"


def _allowed_sources() -> set[str]:
    """读取 FNMUSIC_ONLINE_SOURCES 白名单，只保留用户启用的在线源。"""
    try:
        with open(ENV_PATH, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("FNMUSIC_ONLINE_SOURCES="):
                    raw = line.split("=", 1)[1].strip().strip("'\"")
                    if raw:
                        return {x.strip().lower().removesuffix("musicclient")
                                for x in raw.split(",") if x.strip()}
    except OSError:
        pass
    return {"kuwo", "migu"}


def _op_log(event: str, **fields) -> None:
    try:
        line = json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                           "event": event, **fields}, ensure_ascii=False)
        with open(OPS_LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


_LOCK = threading.RLock()
_CACHE: dict[str, tuple[float, list[dict], str]] = {}  # chart_id -> (ts, tracks, name)
_TTL = 6 * 3600.0
_QQ_TTL = 3600.0
_BRIDGE = os.environ.get("FNMUSIC_FNCHARTS_BRIDGE", "http://127.0.0.1:8769")
_QQ_MATCHED_MAP: dict[str, list[dict]] = {}
_QQ_MATCH_TS_MAP: dict[str, float] = {}
_QQ_WORKER_MAP: dict[str, threading.Thread] = {}
_QQ_COVER_MAP: dict[int, str] = {}
_QQ_COUNT_MAP: dict[str, int] = {}
_QQ_SEARCH_SLOTS = threading.Semaphore(24)
_QQ_MATCHED: list[dict] = []  # 兼容旧引用
_QQ_MATCH_TS = 0.0
_QQ_WORKER: threading.Thread | None = None

QQPL_DIR = os.environ.get(
    "FNMUSIC_QQ_PLAYLIST_DIR",
    "/vol1/@appcenter/fnmusic-ext/repo/cache/qq_playlists",
)
QQ_CHARTS_DIR = os.path.join(os.path.dirname(QQPL_DIR), "qq_charts")
_QQPL_WORKERS: dict[int, threading.Thread] = {}


def catalog() -> list[dict]:
    out = [
        {"id": "local-top", "name": "本地热榜", "desc": "按本地曲库播放次数排序"},
        {"id": "online-hot", "name": "在线热榜", "desc": "按最近在线播放次数排序"},
    ]
    for topid, name in QQ_TOPLISTS:
        cid = "qq-hot" if topid == QQ_TOPID else f"qq-top:{topid}"
        out.append({"id": cid, "name": name, "desc": "QQ 音乐实时榜单", "topid": topid})
    return out


def _qq_topid(cid: str) -> int:
    return QQ_TOPID if cid == "qq-hot" else (
        int(cid.split(":")[1]) if cid.startswith("qq-top:") else QQ_TOPID)


def qq_cover_url(cid: str) -> str:
    """QQ 榜单自身的歌单封面直链（榜单列表接口下发，随榜单缓存落盘）。"""
    if cid != "qq-hot" and not cid.startswith("qq-top:"):
        return ""
    with _LOCK:
        return _QQ_COVER_MAP.get(_qq_topid(cid), "")


def qq_chart_count(cid: str) -> int:
    """QQ 榜单本次实际拉到的条目数（未拉到时按配置上限展示）。"""
    with _LOCK:
        return int(_QQ_COUNT_MAP.get(cid) or QQ_CHART_LIMIT)


def qq_chart_display_count(cid: str) -> int:
    """卡片展示曲目数：与实际可下发的匹配曲目数一致，避免外面 100 首、点进去 30 首。"""
    with _LOCK:
        matched = len(_QQ_MATCHED_MAP.get(cid) or [])
    raw = qq_chart_count(cid)
    return min(matched, raw) if matched else raw


def entry_from_guid(guid: str) -> dict | None:
    s = str(guid or "")
    if not s.startswith(GUID_PREFIX):
        return None
    cid = s[len(GUID_PREFIX):]
    hit = next((c for c in catalog() if c["id"] == cid), None)
    if hit:
        return hit
    if cid.startswith("qqpl:"):
        try:
            pid = int(cid[5:])
        except ValueError:
            return None
        doc = _qqpl_doc(pid)
        if isinstance(doc, dict):
            return {"id": cid, "name": str(doc.get("title") or f"QQ 歌单 {pid}")}
    return None


def _qqpl_path(pid: int) -> str:
    return os.path.join(QQPL_DIR, f"{int(pid)}.json")


def _qqpl_doc(pid: int) -> dict | None:
    try:
        return json.load(open(_qqpl_path(pid), encoding="utf-8"))
    except Exception:
        return None


def _qqpl_write(pid: int, doc: dict) -> None:
    path = _qqpl_path(pid)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    os.replace(tmp, path)


def _qqpl_catalog() -> list[dict]:
    out = []
    try:
        names = os.listdir(QQPL_DIR)
    except OSError:
        return out
    for fn in names:
        if not fn.endswith(".json"):
            continue
        try:
            pid = int(fn[:-5])
        except ValueError:
            continue
        doc = _qqpl_doc(pid)
        if not isinstance(doc, dict):
            continue
        out.append({
            "id": f"qqpl:{pid}",
            "name": str(doc.get("title") or f"QQ 歌单 {pid}"),
            "count": len(doc.get("tracks") or []),
            "resolved": len(doc.get("resolved") or []),
            "ts": doc.get("ts") or 0,
        })
    return sorted(out, key=lambda d: -d["ts"])


def _qqpl_match_worker(pid: int, raw: list[dict]) -> None:
    from concurrent.futures import ThreadPoolExecutor

    def one(song: dict):
        kw = f"{song.get('title') or ''} {song.get('artist') or ''}".strip()
        if not kw:
            return None
        try:
            with _QQ_SEARCH_SLOTS:
                r = httpx.get(_BRIDGE + "/search", params={"keyword": kw, "limit": 5}, timeout=5)
            items = (r.json().get("items") or []) if r.is_success else []
        except Exception:
            items = []
        allowed = _allowed_sources()
        items = [c for c in items
                 if str(c.get("source") or "").lower().removesuffix("musicclient") in allowed]
        best = max(items, key=lambda c: _match_score(song, c)) if items else None
        if best is not None and _match_score(song, best) >= 1.2:
            item = dict(best)
            item["chart_rank"] = song.get("chart_rank")
            return item
        return None

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(one, raw))
        matched = [x for x in results if x]
        with _LOCK:
            doc = _qqpl_doc(pid)
            if isinstance(doc, dict):
                doc["resolved"] = matched
                doc["resolved_ts"] = int(time.time())
                _qqpl_write(pid, doc)
        _op_log("qqpl_match_done", pid=pid, total=len(raw), matched=len(matched))
    finally:
        with _LOCK:
            _QQPL_WORKERS.pop(pid, None)


def _qqpl_tracks(pid: int) -> tuple[list[dict], str]:
    doc = _qqpl_doc(pid)
    if not isinstance(doc, dict):
        return [], ""
    title = str(doc.get("title") or f"QQ 歌单 {pid}")
    raw = doc.get("tracks") or []
    resolved = doc.get("resolved") or []
    if resolved:
        return resolved, title
    if raw and pid not in _QQPL_WORKERS:
        t = threading.Thread(target=_qqpl_match_worker, args=(pid, raw), daemon=True)
        _QQPL_WORKERS[pid] = t
        t.start()
    return [], title


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "").strip().lower())


def _local_top(user_guid: str, db_path: str) -> list[dict]:
    """按官方 music.db play_history.play_count 降序取本地曲目行。"""
    uid = dailyrec.user_id_from_guid(db_path, user_guid)
    if uid is None:
        return []
    sql = """
        SELECT t.guid, t.title, t.year, t.disc_no, t.track_no, t.isrc,
               t.duration_ms, t.is_cue, t.cover_guid,
               af.path, af.suffix, af.size, af.bitrate, af.sample_rate,
               af.bit_depth, af.channel, af.container, af.codec,
               (SELECT GROUP_CONCAT(a.name, '/')
                  FROM track_artist ta JOIN artist a ON a.id = ta.artist_id
                 WHERE ta.track_id = t.id) AS artists,
               (SELECT GROUP_CONCAT(a.guid, '/')
                  FROM track_artist ta JOIN artist a ON a.id = ta.artist_id
                 WHERE ta.track_id = t.id) AS artist_guids,
               al.guid AS album_guid, al.name AS album, al.release_date,
               ph.play_count
          FROM play_history ph
          JOIN track t ON t.id = ph.track_id
          JOIN audio_file af ON af.id = t.audio_file_id
          LEFT JOIN album al ON al.id = t.album_id
         WHERE ph.user_id = ? AND t.is_audio_file_deleted = 0
           AND t.is_admin_deleted = 0 AND af.is_physical_file_deleted = 0
         ORDER BY ph.play_count DESC, ph.updated_at DESC
         LIMIT 30
    """
    try:
        with dailyrec._music_db(db_path) as con:
            rows = con.execute(sql, (uid,)).fetchall()
    except Exception as e:
        dailyrec.logger.warning("fncharts local-top failed: %s", e)
        return []
    cols = ["guid", "title", "year", "disc_no", "track_no", "isrc", "duration_ms",
            "is_cue", "cover_guid", "path", "suffix", "size", "bitrate", "sample_rate",
            "bit_depth", "channel", "container", "codec", "artists", "artist_guids",
            "album_guid", "album", "release_date", "play_count"]
    out = []
    for row in rows:
        d = dict(zip(cols, row))
        out.append(dailyrec.build_local_track(d))
    return out


def _online_hot(user_guid: str) -> list[dict]:
    """按代理 play_history/<user>.json 的在线播放次数降序。"""
    items = dailyrec.load_online_play_history(user_guid) or []
    counts: Counter = Counter()
    latest: dict[tuple[str, str], dict] = {}
    for it in items:
        tr = it.get("track") if isinstance(it.get("track"), dict) else None
        if not tr:
            continue
        title = str(tr.get("title") or tr.get("name") or "").strip()
        artist = str(tr.get("artist") or "").strip()
        if not title:
            continue
        key = (_norm(title), _norm(artist))
        counts[key] += 1
        latest[key] = tr
    ordered = sorted(counts, key=lambda k: (-counts[k], k[0]))
    return [latest[k] for k in ordered[:30]]


def _qq_hot(topid: int = QQ_TOPID) -> tuple[list[dict], str]:
    """拉取指定 QQ 榜单，返回原始曲目条目（在线可播匹配由 bridge 完成）。"""
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://y.qq.com/"}
    default_name = QQ_TOPNAMES.get(topid, f"QQ 榜单 {topid}")
    try:
        r = httpx.get(QQ_CHART.format(topid=topid, limit=QQ_CHART_LIMIT), headers=headers, timeout=8)
        r.raise_for_status()
        doc = r.json()
        songs = doc.get("songlist") or ((doc.get("data") or {}).get("songlist")) or []
        out = []
        for entry in songs[:QQ_CHART_LIMIT]:
            d = entry.get("data") or {}
            title = str(d.get("songname") or "").strip()
            if not title:
                continue
            singers = d.get("singer") or []
            artist = "/".join(str(s.get("name") or "") for s in singers if s.get("name"))
            out.append({
                "title": title, "artist": artist,
                "album": str(d.get("albumname") or ""),
                "duration_s": int(d.get("interval") or 0),
                "chart_rank": len(out) + 1,
            })
        name = default_name
        try:
            rr = httpx.get(QQ_RANKS, headers=headers, timeout=6)
            for t in ((rr.json().get("data") or {}).get("topList") or []):
                if int(t.get("id") or 0) == topid:
                    name = str(t.get("topTitle") or name)
                    pic = str(t.get("picUrl") or "").strip()
                    if pic.startswith("//"):
                        pic = "https:" + pic
                    if pic.startswith(("http://", "https://")):
                        with _LOCK:
                            _QQ_COVER_MAP[topid] = pic
                    break
        except Exception:
            pass
        return out, name
    except Exception as e:
        dailyrec.logger.warning("fncharts qq chart %s failed: %s", topid, e)
        return [], default_name


def _match_score(want: dict, cand: dict) -> float:
    wt, wa = _norm(want.get("title")), _norm(want.get("artist"))
    ct, ca = _norm(cand.get("title")), _norm(cand.get("artist"))
    if not wt or not ct:
        return 0.0
    score = 2.0 if wt == ct else (1.2 if wt in ct or ct in wt else 0.0)
    if not score:
        return 0.0
    if wa and ca and (wa in ca or ca in wa):
        score += 1.0
    if cand.get("source") == "kuwo":
        score += 0.2
    return score


def _qq_chart_path(cid: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", cid)
    return os.path.join(QQ_CHARTS_DIR, safe + ".json")


def _qq_chart_load(cid: str) -> dict | None:
    try:
        with open(_qq_chart_path(cid), encoding="utf-8") as fh:
            doc = json.load(fh)
        if isinstance(doc, dict) and isinstance(doc.get("matched"), list):
            return doc
    except Exception:
        pass
    return None


def _qq_chart_store(cid: str, name: str, raw: list[dict], matched: list[dict]) -> None:
    with _LOCK:
        cover = _QQ_COVER_MAP.get(_qq_topid(cid), "")
    try:
        os.makedirs(QQ_CHARTS_DIR, exist_ok=True)
        path = _qq_chart_path(cid)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"ts": int(time.time()), "cid": cid, "name": name,
                       "raw": raw, "matched": matched, "cover": cover}, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def _qq_match_worker(raw: list[dict], name: str, cid: str,
                     fallback: list[dict] | None = None) -> None:
    from concurrent.futures import ThreadPoolExecutor, as_completed

    def one(song: dict):
        kw = f"{song.get('title') or ''} {song.get('artist') or ''}".strip()
        if not kw:
            return None
        try:
            with _QQ_SEARCH_SLOTS:
                r = httpx.get(_BRIDGE + "/search",
                              params={"keyword": kw, "limit": 5}, timeout=5)
            items = (r.json().get("items") or []) if r.is_success else []
        except Exception:
            items = []
        allowed = _allowed_sources()
        items = [c for c in items
                 if str(c.get("source") or "").lower().removesuffix("musicclient") in allowed]
        best = max(items, key=lambda c: _match_score(song, c)) if items else None
        if best is not None and _match_score(song, best) >= 1.2:
            item = dict(best)
            item["chart_rank"] = song.get("chart_rank")
            return item
        return None

    previous = list(fallback or [])
    result: list[dict] = []
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(one, song) for song in raw]
            for fut in as_completed(futures):
                try:
                    item = fut.result()
                except Exception:
                    item = None
                if not item:
                    continue
                result.append(item)
                ordered = sorted(result, key=lambda c: int(c.get("chart_rank") or 0))
                with _LOCK:
                    _QQ_MATCHED_MAP[cid] = ordered
                    _QQ_MATCH_TS_MAP[cid] = 0.0
    finally:
        ordered = sorted(result, key=lambda c: int(c.get("chart_rank") or 0))
        with _LOCK:
            if ordered:
                _QQ_MATCHED_MAP[cid] = ordered
                _QQ_MATCH_TS_MAP[cid] = time.time()
            elif previous:
                # 刷新失败时保留上次榜单，5 分钟后再重试
                _QQ_MATCHED_MAP[cid] = previous
                _QQ_MATCH_TS_MAP[cid] = time.time() - _QQ_TTL + 300.0
            else:
                _QQ_MATCHED_MAP[cid] = []
                _QQ_MATCH_TS_MAP[cid] = time.time()
            _QQ_WORKER_MAP.pop(cid, None)
        if ordered:
            _qq_chart_store(cid, name, raw, ordered)
    _op_log("qq_chart_match_done", cid=cid, total=len(raw), matched=len(ordered),
            sources=sorted(_allowed_sources()))


def _qq_resolved(cid: str = "qq-hot") -> tuple[list[dict], str]:
    topid = _qq_topid(cid)
    default_name = QQ_TOPNAMES.get(topid, f"QQ 榜单 {topid}")
    now = time.time()
    with _LOCK:
        matched = _QQ_MATCHED_MAP.get(cid, [])
        ts = _QQ_MATCH_TS_MAP.get(cid, 0.0)
        worker = _QQ_WORKER_MAP.get(cid)
        if matched and now - ts < _QQ_TTL:
            return list(matched), default_name
        if worker is not None and worker.is_alive():
            return list(matched), default_name
    disk = _qq_chart_load(cid)
    raw: list[dict] = []
    name = default_name
    fallback: list[dict] = list(matched)
    if disk:
        raw = disk.get("raw") or []
        name = disk.get("name") or default_name
        d_matched = disk.get("matched") or []
        d_ts = float(disk.get("ts") or 0.0)
        d_cover = str(disk.get("cover") or "")
        with _LOCK:
            if raw:
                _QQ_COUNT_MAP[cid] = len(raw)
            if d_cover:
                _QQ_COVER_MAP[topid] = d_cover
        if d_matched:
            # 老版本缓存没有封面字段：即便曲目仍新也补拉一次榜单，给卡片补上封面
            if d_ts and now - d_ts < _QQ_TTL and d_cover:
                with _LOCK:
                    _QQ_MATCHED_MAP[cid] = d_matched
                    _QQ_MATCH_TS_MAP[cid] = d_ts
                return list(d_matched), name
            if not fallback:
                fallback = list(d_matched)
            with _LOCK:
                _QQ_MATCHED_MAP[cid] = list(fallback)
                _QQ_MATCH_TS_MAP[cid] = 0.0
    if not raw:
        raw, fetched_name = _qq_hot(topid)
        if fetched_name:
            name = fetched_name
    elif not qq_cover_url(cid):
        # 旧缓存没有封面：只补拉一次榜单元数据，失败时继续用已有曲目，不影响榜单可用性
        try:
            refreshed, fetched_name = _qq_hot(topid)
        except Exception:
            refreshed, fetched_name = [], ""
        if refreshed:
            raw = refreshed
            if fetched_name:
                name = fetched_name
    if not raw:
        return fallback, name
    with _LOCK:
        _QQ_COUNT_MAP[cid] = len(raw)
        worker = _QQ_WORKER_MAP.get(cid)
        if worker is None or not worker.is_alive():
            _QQ_MATCHED_MAP[cid] = list(fallback)
            _QQ_MATCH_TS_MAP[cid] = 0.0
            t = threading.Thread(target=_qq_match_worker,
                                 args=(raw, name, cid, fallback), daemon=True)
            _QQ_WORKER_MAP[cid] = t
            t.start()
        cur = list(_QQ_MATCHED_MAP.get(cid) or [])
    return cur, name


def qq_chart_busy(cid: str) -> bool:
    with _LOCK:
        worker = _QQ_WORKER_MAP.get(cid)
        return bool(worker is not None and worker.is_alive())


def _qq_background_refresh(cid: str, topid: int, default_name: str,
                           cached_raw: list[dict], cached_name: str,
                           fallback: list[dict]) -> None:
    """后台刷新单个 QQ 榜单：先拉最新榜单，再走已有匹配流水线。

    请求路径永远不等 QQ 网络（单次 _qq_hot 最多 8s+6s），只消费内存/磁盘快照；
    刷新结果由 _qq_match_worker 增量写入 _QQ_MATCHED_MAP 并落盘。
    """
    with _LOCK:
        worker = _QQ_WORKER_MAP.get(cid)
        if worker is not None and worker.is_alive():
            return

    def _run():
        raw, name = _qq_hot(topid)
        if not raw:
            raw, name = cached_raw, cached_name
        if raw:
            _qq_match_worker(raw, name or default_name, cid, fallback)

    try:
        t = threading.Thread(target=_run, daemon=True, name=f"qq-refresh-{cid}")
        with _LOCK:
            _QQ_WORKER_MAP[cid] = t
        t.start()
    except Exception:
        with _LOCK:
            _QQ_WORKER_MAP.pop(cid, None)


def _qq_snapshot(cid: str = "qq-hot") -> tuple[list[dict], str]:
    """请求路径专用：只读内存/磁盘快照，过期缓存在后台刷新，不同步等 QQ 网络。"""
    topid = _qq_topid(cid)
    default_name = QQ_TOPNAMES.get(topid, f"QQ 榜单 {topid}")
    now = time.time()
    with _LOCK:
        matched = _QQ_MATCHED_MAP.get(cid, [])
        ts = _QQ_MATCH_TS_MAP.get(cid, 0.0)
        if matched and now - ts < _QQ_TTL:
            return list(matched), default_name
    disk = _qq_chart_load(cid)
    raw: list[dict] = []
    name = default_name
    fallback: list[dict] = list(matched)
    if disk:
        raw = disk.get("raw") or []
        name = disk.get("name") or default_name
        d_matched = disk.get("matched") or []
        d_ts = float(disk.get("ts") or 0.0)
        d_cover = str(disk.get("cover") or "")
        with _LOCK:
            if raw:
                _QQ_COUNT_MAP[cid] = len(raw)
            if d_cover:
                _QQ_COVER_MAP[topid] = d_cover
        if d_matched and d_ts and now - d_ts < _QQ_TTL and d_cover:
            with _LOCK:
                _QQ_MATCHED_MAP[cid] = d_matched
                _QQ_MATCH_TS_MAP[cid] = d_ts
            return list(d_matched), name
        if not fallback:
            fallback = list(d_matched)
        with _LOCK:
            _QQ_MATCHED_MAP[cid] = list(fallback)
            _QQ_MATCH_TS_MAP[cid] = 0.0
    _qq_background_refresh(cid, topid, default_name, raw, name, fallback)
    return list(_QQ_MATCHED_MAP.get(cid) or []), name


def warm_all_charts() -> None:
    """服务启动时错峰预热 QQ 榜单，让首个界面请求直接命中内存快照。"""
    ids = [c["id"] for c in catalog()
           if c["id"] == "qq-hot" or str(c["id"]).startswith("qq-top:")]

    def _run():
        for cid in ids:
            try:
                _qq_snapshot(cid)
            except Exception:  # noqa: BLE001 — 预热失败不影响服务
                pass
            time.sleep(2.0)

    threading.Thread(target=_run, daemon=True, name="qq-chart-warmup").start()


def tracks_for(chart_id: str, user_guid: str, db_path: str) -> tuple[list[dict], str]:
    """返回 (曲目列表, 榜单名称)；本地条目已是客户端形态，在线条目需 app.py 转换。"""
    if chart_id.startswith("qqpl:"):
        try:
            return _qqpl_tracks(int(chart_id[5:]))
        except ValueError:
            return [], ""
    now = time.time()
    ttl = _QQ_TTL if (chart_id == "qq-hot" or chart_id.startswith("qq-top:")) else _TTL
    if chart_id == "qq-hot" or chart_id.startswith("qq-top:"):
        return _qq_snapshot(chart_id)
    with _LOCK:
        hit = _CACHE.get(chart_id)
        if hit and now - hit[0] < ttl and (chart_id != "online-hot" or hit[1]):
            return hit[1], hit[2]
    if chart_id == "local-top":
        tracks, name = _local_top(user_guid, db_path), "本地热榜"
    elif chart_id == "online-hot":
        tracks, name = _online_hot(user_guid), "在线热榜"
    elif chart_id == "qq-hot":
        tracks, name = _qq_snapshot()
    else:
        return [], ""
    if tracks:
        with _LOCK:
            _CACHE[chart_id] = (now, tracks, name)
    return tracks, name


def cards(user_guid: str, db_path: str, fake_guid_fn, enabled: list[str] | None = None) -> list[dict]:
    """按启用的入口顺序注入首页歌单卡片列表。"""
    out = []
    ts = int(time.time())
    items = catalog() if enabled is None else [c for cid in enabled for c in catalog() if c["id"] == cid]
    items = items + [
        {"id": d["id"], "name": d["name"], "count": d["count"], "resolved": d["resolved"]}
        for d in _qqpl_catalog()
    ]
    for c in items:
        try:
            if str(c["id"]).startswith("qqpl:"):
                pid = int(c["id"][5:])
                tracks, name = _qqpl_tracks(pid)
                count = len(tracks) or (c.get("count") or c.get("resolved") or 0)
                cover = ""
                if tracks:
                    cover = str(tracks[0].get("cover_url") or tracks[0].get("guid") or "")
                    if cover.startswith("online:"):
                        cover = fake_guid_fn(cover)
                out.append({
                    "guid": fake_guid_fn(GUID_PREFIX + c["id"]),
                    "name": name,
                    "coverId": cover,
                    "createdAt": ts,
                    "updatedAt": ts,
                    "trackCount": count,
                    "isDaily": False,
                })
                continue
            if c["id"] == "qq-hot" or str(c["id"]).startswith("qq-top:"):
                _qq_snapshot(c["id"])  # 只读快照，过期在后台刷新
                fake = fake_guid_fn(GUID_PREFIX + c["id"])
                cover = ("track_" + fake) if qq_cover_url(c["id"]) else ""
                out.append({
                    "guid": fake,
                    "name": c["name"],
                    "coverId": cover,
                    "createdAt": ts,
                    "updatedAt": ts,
                    "trackCount": qq_chart_display_count(c["id"]),
                    "isDaily": False,
                })
                continue
            tracks, name = tracks_for(c["id"], user_guid, db_path)
        except Exception as e:
            dailyrec.logger.warning("fncharts %s failed: %s", c["id"], e)
            continue
        if not tracks:
            continue
        real_guid = GUID_PREFIX + c["id"]
        cover = ""
        first = tracks[0]
        if c["id"] == "local-top":
            cover = str((first.get("album") or {}).get("coverId") or first.get("guid") or "")
        else:
            cover = str(first.get("cover_url") or first.get("guid") or "")
            if cover.startswith("online:"):
                cover = fake_guid_fn(cover)
        out.append({
            "guid": fake_guid_fn(real_guid),
            "name": name,
            "coverId": cover,
            "createdAt": ts,
            "updatedAt": ts,
            "trackCount": len(tracks),
            "isDaily": False,
        })
    return out


def _qqpl_watch_loop() -> None:
    """每 5 秒扫描共享缓存目录，自动为未匹配的 QQ 歌单启动后台匹配。"""
    while True:
        try:
            for d in _qqpl_catalog():
                if d.get("resolved"):
                    continue
                try:
                    pid = int(str(d["id"]).split(":")[1])
                except ValueError:
                    continue
                with _LOCK:
                    busy = pid in _QQPL_WORKERS
                if not busy:
                    _qqpl_tracks(pid)
        except Exception:
            pass
        time.sleep(5)


threading.Thread(target=_qqpl_watch_loop, name="fncharts-qqpl-watch", daemon=True).start()

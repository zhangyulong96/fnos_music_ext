"""Read-only exact library matching, file fingerprints and bounded probe/fault caches."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata

logger = logging.getLogger("fnmusic_proxy.localmatch")

MISS_TTL_S = 30.0        # 未命中阴性缓存上限：过期即重查，新入库歌曲最迟 30s 可见
HIT_TTL_S = 600.0        # 上次命中指纹；实际候选每次重查以排除软删除
FAULT_TTL_S = 300.0      # 故障指纹：5 分钟内跳过
SERVED_TTL_S = 900.0     # “已向客户端供过本地字节”标记的时效
PROBE_TIMEOUT_S = 2.0    # 音轨探测上限（秒）
_ENTRY_CAP = 2048        # 各注册表容量硬顶（防进程生命周期内无限增长）

_LOCK = threading.Lock()
_HITS: dict[str, tuple[dict, float]] = {}
_MISSES: dict[str, float] = {}
_FAULTS: dict[str, tuple[str, int, float, float]] = {}   # guid -> (path, size, mtime, until)
_SERVED: dict[str, tuple[str, int, float, float]] = {}   # guid -> (path, size, mtime, until)
_PROBE_OK: dict[tuple[str, int, float], dict] = {}
_DB_STAMP: dict[str, tuple] = {}          # db_path -> (size, mtime_ns, wal, shm)
_DB_TITLE_INDEX: dict[str, tuple[tuple | None, dict[str, list[dict]]]] = {}

# 歌手分隔符：中西文常见并列写法；& 不拆（乐队名常含 &，误拆会造成错误命中）
_ARTIST_SPLIT_RE = re.compile(
    r"[/、，,;；|]| feat\. | ft\. | featuring | with ", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")
_DB_ARTIST_SEP = "\x1f"   # GROUP_CONCAT 分隔符（与官方库读取口径一致）
# 常见艺名前缀别名：QQ 音乐用「G.E.M.邓紫棋」，本地库常入库为「邓紫棋」
_ARTIST_ALIAS_RE = re.compile(r"^(?:g\.e\.m\.?|gem)\s*(?=[\u4e00-\u9fff])", re.IGNORECASE)
# 下载器/曲库清理写入的伪歌手标签：并非真实演唱者，参与歌手集合相等比较会误伤本地命中。
_SYNTHETIC_ARTIST_TAGS = frozenset({
    "miracle selected artist",
    "artist page redirect cleanup 2023",
})


def normalize_text(value: str) -> str:
    """匹配用规范化：NFKC + casefold + 首尾去空白 + 连续空白折叠。"""
    text = unicodedata.normalize("NFKC", str(value or ""))
    return _WS_RE.sub(" ", text).strip().casefold()


def title_key(value: str) -> str:
    return normalize_text(value)


def split_artist_set(value: str) -> frozenset[str]:
    """拆出规范化后的完整歌手集合；剥离伪歌手标签，空串返回空集合。"""
    raw = unicodedata.normalize("NFKC", str(value or ""))
    if _DB_ARTIST_SEP in raw:
        parts = raw.split(_DB_ARTIST_SEP)
    else:
        parts = _ARTIST_SPLIT_RE.split(raw)
    return frozenset(
        name for p in parts
        if (name := _ARTIST_ALIAS_RE.sub("", title_key(p))) and name not in _SYNTHETIC_ARTIST_TAGS
    )


_CANDIDATE_SQL = """
    SELECT t.id, t.guid, t.title, t.duration_ms,
           af.path, af.size, af.suffix,
           al.name AS album,
           (SELECT GROUP_CONCAT(a.name, char(31))
              FROM track_artist ta JOIN artist a ON a.id = ta.artist_id
             WHERE ta.track_id = t.id) AS artist_values
      FROM track t
      JOIN audio_file af ON af.id = t.audio_file_id
      LEFT JOIN album al ON al.id = t.album_id
     WHERE local_title(t.title) = ?
       AND t.is_audio_file_deleted = 0
       AND t.is_admin_deleted = 0
       AND t.is_cue = 0
       AND af.is_physical_file_deleted = 0
"""


def _privileged_read():
    """官方曲库只读租约：降权后的运行身份过不了 flynos trim.music 目录 ACL。"""
    try:
        from . import musicdb
    except ImportError:
        try:
            import musicdb
        except ImportError:
            return contextlib.nullcontext()
    return musicdb.privileged_read()


def _readable_audio_file(path: str) -> tuple[int, float] | None:
    """文件在盘、非空且可读才可用；返回 (size, mtime) 指纹。"""
    try:
        if not os.path.isfile(path) or not os.access(path, os.R_OK):
            return None
        stat = os.stat(path)
        if stat.st_size <= 0:
            return None
        return int(stat.st_size), float(stat.st_mtime)
    except OSError:
        return None


def _db_stamp(db_path: str) -> tuple | None:
    """曲库文件指纹（含 WAL/SHM），用于判断后台对照缓存是否已过期。"""
    parts = []
    for suffix in ("", "-wal", "-shm"):
        try:
            st = os.stat(f"{db_path}{suffix}")
            parts.append((st.st_size, st.st_mtime_ns))
        except OSError:
            parts.append(None)
    return tuple(parts) if parts[0] is not None else None


def _db_changed(db_path: str) -> bool:
    """曲库被软删除/重建/移除时立即作废对照缓存，避免删歌后仍播旧命中。"""
    stamp = _db_stamp(db_path)
    with _LOCK:
        changed = _DB_STAMP.get(db_path) != stamp
        if changed:
            _DB_STAMP[db_path] = stamp
            _HITS.clear()
            _MISSES.clear()
        return changed


def _select_candidate(rows: list[dict], needle_title: str, needle_artists: frozenset[str],
                      needle_album: str) -> dict | None:
    """Python 侧精确复核（规范化相等 + 完整歌手集合），再按专辑优先/ID 降序选择。"""
    verified: list[dict] = []
    for row in rows:
        if title_key(row.get("title") or "") != needle_title:
            continue
        if split_artist_set(row.get("artist_values") or "") != needle_artists:
            continue
        row = dict(row)
        row["fingerprint"] = _readable_audio_file(str(row.get("path") or ""))
        if row["fingerprint"] is None:
            continue
        verified.append(row)
    if not verified:
        return None
    album_norm = normalize_text(needle_album)
    same_album = [row for row in verified
                  if album_norm and normalize_text(row.get("album") or "") == album_norm]
    pool = same_album or verified
    chosen = max(pool, key=lambda row: int(row.get("id") or 0))
    size, mtime = chosen["fingerprint"]
    try:
        duration_s = float(chosen.get("duration_ms") or 0) / 1000.0
    except (TypeError, ValueError):
        duration_s = 0.0
    return {
        "path": str(chosen.get("path") or ""),
        "size": size,
        "mtime": mtime,
        "ext": str(chosen.get("suffix") or "").lstrip(".").lower() or "mp3",
        "duration_s": duration_s,
        "album": str(chosen.get("album") or ""),
        "track_guid": str(chosen.get("guid") or ""),
        "select_reason": "album" if same_album else "latest",
    }


def resolve_in_library(db_path: str, title: str, artist: str, album: str = "") -> dict | None:
    """按规范化歌名+完整歌手集合在官方曲库匹配可播本地文件；无命中返回 None。

    SQLite 使用同一 Python Unicode 归一化函数筛选全部候选，无数量截断。
    """
    title_s = str(title or "").strip()
    if not title_s or not str(artist or "").strip():
        return None
    needle_title = title_key(title_s)
    needle_artists = split_artist_set(artist)
    if not needle_artists:
        return None
    with _privileged_read():
        if not db_path or not os.path.exists(db_path):
            raise sqlite3.OperationalError("library unavailable")
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        con.create_function("local_title", 1, title_key, deterministic=True)
        try:
            rows = [dict(row) for row in con.execute(_CANDIDATE_SQL, (needle_title,))]
        finally:
            con.close()
    return _select_candidate(rows, needle_title, needle_artists, album)


def resolve_guid(guid: str, needle_fn, db_path: str) -> "dict | None":
    """按 guid 解析本地播放匹配（含正/阴性缓存）；needle_fn 返回 (title, artist, album)。

    命中结果附带触发匹配的在线元数据 meta，供元数据端点零网络重建展示信息。
    """
    now = time.monotonic()
    _db_changed(db_path)
    with _LOCK:
        hit = _HITS.get(guid)
        if hit and now < hit[1]:
            current = _readable_audio_file(hit[0]["path"])
            if current is None:
                if len(_FAULTS) > _ENTRY_CAP:
                    _FAULTS.clear()
                _FAULTS[guid] = (hit[0]["path"], hit[0]["size"], hit[0]["mtime"],
                                 now + FAULT_TTL_S)
                _HITS.pop(guid, None)
                return None
            # 指纹未变直接复用批量对照缓存；文件被替换则重查曲库。
            if current == (hit[0]["size"], hit[0]["mtime"]):
                return dict(hit[0])
            _HITS.pop(guid, None)
        if guid not in _FAULTS and guid in _MISSES and now < _MISSES[guid]:
            return None
    meta = {}
    try:
        values = tuple(needle_fn() or ())
        if len(values) >= 3:
            meta = {
                "title": str(values[0] or ""),
                "artist": str(values[1] or ""),
                "album": str(values[2] or ""),
                "cover_url": str(values[3]) if len(values) > 3 and values[3] else "",
            }
    except Exception as e:  # noqa: BLE001 — 元数据提取失败按未命中处理，不阻断播放
        logger.debug("local match needle failed for %s: %s", guid, type(e).__name__)
    title = meta.get("title") or ""
    artist = meta.get("artist") or ""
    album = meta.get("album") or ""
    match = None
    if title and artist:
        try:
            match = resolve_in_library(db_path, title, artist, album)
        except sqlite3.Error as e:
            logger.debug("local match db error for %s: %s", guid, type(e).__name__)
            return None   # 数据库异常不写阴性缓存
    now = time.monotonic()
    with _LOCK:
        if match is not None:
            match = {**match, "meta": dict(meta)}
            _HITS[guid] = (dict(match), now + HIT_TTL_S)
            _MISSES.pop(guid, None)
            if len(_HITS) > _ENTRY_CAP:
                _HITS.clear()
        else:
            _MISSES[guid] = now + MISS_TTL_S
            _HITS.pop(guid, None)
            if len(_MISSES) > _ENTRY_CAP:
                _MISSES.clear()
        if db_path:
            _DB_STAMP[db_path] = _db_stamp(db_path)
    return dict(match) if match else None


def cache_batch(needles: dict[str, tuple[str, str, str]],
                matches: dict[str, dict],
                meta_by_key: dict[str, dict] | None = None,
                db_path: str = "") -> tuple[int, int]:
    """把单次批量本地对照结果写入命中/阴性缓存，播放时 O(1) 取用、不再查库。

    仅登记 online: guid；榜单缓存条目无 guid 时仍由 resolve_many 负责即时提示。
    """
    now = time.monotonic()
    hits = misses = 0
    with _LOCK:
        for key in needles:
            guid = str(key or "")
            if not guid.startswith("online:"):
                continue
            match = matches.get(key)
            if match is not None:
                entry = dict(match)
                if meta_by_key and key in meta_by_key:
                    entry["meta"] = dict(meta_by_key[key])
                _HITS[guid] = (entry, now + HIT_TTL_S)
                _MISSES.pop(guid, None)
                hits += 1
            else:
                _MISSES[guid] = now + MISS_TTL_S
                _HITS.pop(guid, None)
                misses += 1
        if len(_HITS) > _ENTRY_CAP:
            _HITS.clear()
        if len(_MISSES) > _ENTRY_CAP:
            _MISSES.clear()
        if db_path:
            _DB_STAMP[db_path] = _db_stamp(db_path)
    return hits, misses


def cached_hit(guid: str) -> "dict | None":
    """读取批量对照缓存中仍有效的命中（后台探测预热用）。"""
    now = time.monotonic()
    with _LOCK:
        entry = _HITS.get(guid)
    if not entry or now >= entry[1]:
        return None
    match = entry[0]
    if _readable_audio_file(match.get("path") or "") != (match.get("size"), match.get("mtime")):
        return None
    return dict(match)


def _title_index(db_path: str) -> dict[str, list[dict]]:
    """按规范化歌名分组的本地曲库内存索引；库指纹变化时才重建。"""
    if not db_path or not os.path.exists(db_path):
        return {}
    with _privileged_read():
        stamp = _db_stamp(db_path)
        with _LOCK:
            cached = _DB_TITLE_INDEX.get(db_path)
            if cached is not None and cached[0] == stamp and stamp is not None:
                return cached[1]
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
            con.row_factory = sqlite3.Row
            con.create_function("local_title", 1, title_key, deterministic=True)
            try:
                rows = [dict(row) for row in con.execute(
                    """SELECT t.id, t.guid, t.title, t.duration_ms,
                              af.path, af.size, af.suffix,
                              al.name AS album,
                              (SELECT GROUP_CONCAT(a.name, char(31))
                                 FROM track_artist ta JOIN artist a ON a.id = ta.artist_id
                                WHERE ta.track_id = t.id) AS artist_values
                         FROM track t
                         JOIN audio_file af ON af.id = t.audio_file_id
                         LEFT JOIN album al ON al.id = t.album_id
                        WHERE t.is_audio_file_deleted = 0
                          AND t.is_admin_deleted = 0
                          AND t.is_cue = 0
                          AND af.is_physical_file_deleted = 0"""
                )]
            except sqlite3.Error:
                return {}
            finally:
                con.close()
        except Exception:  # noqa: BLE001 — 曲库不可用时静默降级
            return {}
    by_title: dict[str, list[dict]] = {}
    for row in rows:
        by_title.setdefault(title_key(row.get("title") or ""), []).append(row)
    with _LOCK:
        if len(_DB_TITLE_INDEX) >= 8:
            _DB_TITLE_INDEX.clear()
        _DB_TITLE_INDEX[db_path] = (stamp, by_title)
    return by_title


def resolve_many(needles: dict[str, tuple[str, str, str]], db_path: str) -> dict[str, dict]:
    """批量按规范化歌名+完整歌手集合匹配可播本地文件；返回 {key: match}。

    曲库按规范化歌名建成内存索引（库指纹变化才重建），请求期零 SQLite 查询，
    保证列表「本地已有」提示与本地优先播放命中同一条本地文件。
    """
    if not needles:
        return {}
    by_title = _title_index(db_path)
    if not by_title:
        return {}
    # 复用 _select_candidate：其仅依赖 Python 侧规范化与文件可读性
    out: dict[str, dict] = {}
    for key, values in needles.items():
        if not values or len(values) < 2:
            continue
        needle_title = title_key(str(values[0] or ""))
        needle_artists = split_artist_set(str(values[1] or ""))
        if not needle_title or not needle_artists:
            continue
        match = _select_candidate(by_title.get(needle_title, []), needle_title,
                                  needle_artists, str(values[2] or "") if len(values) > 2 else "")
        if match is not None:
            out[key] = match
    return out


def dup_report(charts: list, db_path: str) -> dict:
    """榜单 vs 本地曲库查重报告（与本地优先播放同一匹配算法）。

    charts: [{"id": str, "name": str, "tracks": [{"rank", "guid", "title",
             "artist", "album"}]}]。按规范化歌名 + 完整歌手集合求交，
    专辑仅作同分优选，文件须在盘可读；展示前缀由调用方剥净。
    榜单缓存条目不一定带 guid，匹配键用 (chart_index, item_index) 合成。
    """
    needles: dict[str, tuple[str, str, str]] = {}
    indexed: list[tuple[dict, list[tuple[str, dict]]]] = []
    for ci, chart in enumerate(charts or []):
        if not isinstance(chart, dict):
            continue
        entries: list[tuple[str, dict]] = []
        for ii, item in enumerate(chart.get("tracks") or []):
            if not isinstance(item, dict):
                continue
            key = f"{ci}:{ii}"
            entries.append((key, item))
            title = str(item.get("title") or "")
            for tag in ("[本地已有] ", "[VIP] "):
                if title.startswith(tag):
                    title = title[len(tag):]
            hint = re.match(r"^\[[a-z0-9]+ \d+kbps\] ", title)
            if hint:
                title = title[hint.end():]
            artist = str(item.get("artist") or "")
            if not artist and isinstance(item.get("artists"), list):
                artist = "\x1f".join(str(x.get("name") or "") for x in item["artists"]
                                     if isinstance(x, dict) and x.get("name"))
            album = str(item.get("album") or "")
            if not album and isinstance(item.get("albumName"), str):
                album = item["albumName"]
            needles[key] = (title, artist, album)
        indexed.append((chart, entries))
    matches = resolve_many(needles, db_path)
    out_charts = []
    total = hit_total = 0
    for chart, entries in indexed:
        items = []
        for key, item in entries:
            match = matches.get(key)
            if match is None:
                continue
            guid = str(item.get("guid") or "")
            items.append({
                "rank": item.get("rank"),
                "guid": guid,
                "title": str(item.get("title") or ""),
                "artist": str(item.get("artist") or ""),
                "album": str(item.get("album") or ""),
                "local_path": str(match.get("path") or ""),
                "local_title": str(item.get("title") or ""),
                "local_artist": str(item.get("artist") or ""),
                "local_album": str(match.get("album") or ""),
                "local_format": str(match.get("ext") or ""),
                "local_size": int(match.get("size") or 0),
                "local_duration_ms": round(float(match.get("duration_s") or 0) * 1000),
            })
        n = len(entries)
        total += n
        hit_total += len(items)
        out_charts.append({
            "id": chart.get("id") or "",
            "name": chart.get("name") or "",
            "ts": chart.get("ts"),
            "total": n,
            "matched": len(items),
            "items": items,
        })
    return {"total_tracks": total, "matched_count": hit_total, "charts": out_charts}


def invalidate(guid: str) -> None:
    """登记新元数据时失效该 guid 的匹配缓存（新入库歌曲立即可见）。"""
    with _LOCK:
        _HITS.pop(guid, None)
        _MISSES.pop(guid, None)


def fault_active(guid: str, match: dict) -> bool:
    """该 guid 当前匹配文件是否处于故障跳过窗口（指纹变化即放行重试）。"""
    entry = _FAULTS.get(guid)
    if entry is None:
        return False
    path, size, mtime, until = entry
    now = time.monotonic()
    if now >= until:
        _FAULTS.pop(guid, None)
        return False
    if (path, size, mtime) != (match.get("path"), match.get("size"), match.get("mtime")):
        return False
    return True


def record_fault(guid: str, match: dict, reason: str = "") -> None:
    """记录故障文件指纹（路径+大小+mtime），5 分钟内跳过本地直连。"""
    with _LOCK:
        if len(_FAULTS) > _ENTRY_CAP:
            _FAULTS.clear()
        _FAULTS[guid] = (str(match.get("path") or ""), int(match.get("size") or 0),
                         float(match.get("mtime") or 0.0), time.monotonic() + FAULT_TTL_S)
    if reason:
        logger.info("local-first fault recorded for %s: %s", guid, reason)


def mark_served(guid: str, match: dict) -> None:
    """记录已向客户端供出本地字节（判定续拉 Range 是否来自本地布局）。"""
    with _LOCK:
        if len(_SERVED) > _ENTRY_CAP:
            _SERVED.clear()
        _SERVED[guid] = (str(match.get("path") or ""), int(match.get("size") or 0),
                         float(match.get("mtime") or 0.0),
                         time.monotonic() + SERVED_TTL_S)


def clear_served(guid: str) -> None:
    """Online/cached bytes now own the offsets after a local-to-online restart."""
    with _LOCK:
        _SERVED.pop(guid, None)


def range_from_local_layout(guid: str) -> bool:
    """Called only after local resolution failed, including soft deletion/DB errors.

    A recent served layout remains relevant even without a filesystem fault.
    Keep it through HEAD/failed opens; clear only when new online bytes are served.
    """
    with _LOCK:
        mark = _SERVED.get(guid)
    return bool(mark and time.monotonic() < mark[3])


def probe_audio(match: dict) -> "dict | None":
    """起播前校验：文件可开、可读首块且含可解析音轨；成功结果按指纹缓存。

    返回实测时长及 audio_spec；失败不缓存，由调用方记录故障指纹。
    """
    path = str(match.get("path") or "")
    size = int(match.get("size") or 0)
    mtime = float(match.get("mtime") or 0.0)
    key = (path, size, mtime)
    cached = _PROBE_OK.get(key)
    if cached is not None:
        return dict(cached)
    try:
        with open(path, "rb") as fp:
            if not fp.read(64 * 1024):
                return None
        from mutagen import File as MutagenFile

        media = MutagenFile(path)
        if media is None or media.info is None:
            return None
        length = getattr(media.info, "length", 0) or 0
        spec = {}
        for field, attr in (("channel", "channels"), ("sampleRate", "sample_rate"),
                            ("bitDepth", "bits_per_sample"), ("bitrate", "bitrate")):
            value = getattr(media.info, attr, None)
            if value:
                spec[field] = int(value)
    except Exception as e:  # noqa: BLE001 — 探测失败视同文件不可播
        logger.debug("local probe failed: %s", type(e).__name__)
        return None
    result = {"duration_s": float(length) if length > 0 else float(match.get("duration_s") or 0),
              "audio_spec": spec}
    if len(_PROBE_OK) > _ENTRY_CAP:
        _PROBE_OK.clear()
    _PROBE_OK[key] = dict(result)
    return result


async def probe_audio_async(match: dict, *, timeout: float | None = None,
                            strict: bool = False) -> "dict | None":
    """带上限的异步探测（默认 2 秒，超时按失败处理，线程自然结束不强杀）。

    strict=True 时把超时抛给调用方，便于把瞬时 I/O 抖动与损坏文件区分开。
    """
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(probe_audio, match),
            timeout=PROBE_TIMEOUT_S if timeout is None else timeout)
    except asyncio.TimeoutError:
        if strict:
            raise
        return None
    except Exception:  # noqa: BLE001 — 线程异常均按探测失败处理
        return None


def reset_caches() -> None:
    """测试辅助：清空全部进程内缓存/注册表。"""
    with _LOCK:
        _HITS.clear()
        _MISSES.clear()
        _FAULTS.clear()
        _SERVED.clear()
        _DB_STAMP.clear()
    _PROBE_OK.clear()

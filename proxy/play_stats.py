"""播放记录与周/月/年播放总结：追加式事件日志 + 内存快照。

界面读取路径只读内存快照（毫秒级）；播放上报追加一行事件日志并增量更新快照，
本地曲库 play_history 的 play_count 增量由后台线程折算成事件，绝不阻塞请求。
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta

try:
    from . import recommend as dailyrec
except ImportError:  # uvicorn --app-dir proxy
    import recommend as dailyrec  # type: ignore

GUID_PREFIX = "fnplay:"
CARD_IDS = ("play-history", "play-week", "play-month", "play-year")
CARD_LABELS = {
    "play-history": "播放记录",
    "play-week": "本周播放",
    "play-month": "本月播放",
    "play-year": "本年播放",
}
CARD_PERIODS = {"play-week": "week", "play-month": "month", "play-year": "year"}
RECENT_LIMIT = 500
TOP_TRACKS_LIMIT = 100
MAX_LOG_EVENTS = 20000
SNAPSHOT_TTL = 60.0
LOCAL_POLL_INTERVAL = 60.0

_LOCK = threading.RLock()
_LOG_LOCK = threading.Lock()
_SNAPSHOTS: dict[str, dict] = {}
_REFRESHING: set[str] = set()
# user_guid -> {track_id: (play_count, updated_at)}；仅后台线程访问
_LOCAL_CURSORS: dict[str, dict[int, tuple[int, str]]] = {}


def play_log_dir() -> str:
    return os.environ.get("FNMUSIC_PLAY_LOG_DIR") or os.path.join(dailyrec.home_dir(), "play_log")


def play_log_path(user_guid: str) -> str:
    return os.path.join(play_log_dir(), f"{dailyrec._safe_user_name(user_guid)}.jsonl")


def enabled(conf: dict | None = None) -> bool:
    if conf is None:
        return os.environ.get("FNMUSIC_PLAY_STATS_ENABLED", "true").lower() in ("true", "1", "yes")
    return bool(conf.get("play_stats_enabled", True))


def period_bounds(now_ts: float | None = None) -> dict[str, tuple[float, float]]:
    """返回 week / month / year 的 (起始时间戳, 结束时间戳)，按本机本地时区。"""
    now = now_ts if now_ts is not None else time.time()
    today = datetime.fromtimestamp(now).date()
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    year_start = today.replace(month=1, day=1)
    end = now + 1.0
    return {
        "week": (datetime.combine(week_start, datetime.min.time()).timestamp(), end),
        "month": (datetime.combine(month_start, datetime.min.time()).timestamp(), end),
        "year": (datetime.combine(year_start, datetime.min.time()).timestamp(), end),
    }


def _empty_period() -> dict:
    return {
        "plays": 0,
        "duration_s": 0,
        "tracks": {},
        "artists": {},
        "daily": {},
    }


def _empty_snapshot() -> dict:
    return {
        "recent": [],
        "periods": {p: _empty_period() for p in ("week", "month", "year")},
        "generated_at": 0.0,
    }


def _track_key(ev: dict) -> str:
    return str(ev.get("guid") or "") or f"{ev.get('title', '')}|{ev.get('artist', '')}"


def _apply_period_event(period: dict, ev: dict, day: str) -> None:
    period["plays"] += 1
    period["duration_s"] += max(0, int(ev.get("duration_s") or 0))
    key = _track_key(ev)
    tr = period["tracks"].get(key)
    if tr is None:
        tr = {
            "guid": ev.get("guid") or "",
            "title": ev.get("title") or "",
            "artist": ev.get("artist") or "",
            "album": ev.get("album") or "",
            "duration_s": int(ev.get("duration_s") or 0),
            "source": ev.get("source") or "",
            "origin": ev.get("origin") or "online",
            "plays": 0,
            "last_played": 0,
            "local_row": ev.get("local_row"),
        }
        period["tracks"][key] = tr
    tr["plays"] += 1
    tr["last_played"] = max(tr["last_played"], int(ev.get("ts") or 0))
    # 后到的元数据更完整时补齐（早期事件可能只有标题）
    if not tr["title"] and ev.get("title"):
        tr["title"] = ev["title"]
    if not tr["artist"] and ev.get("artist"):
        tr["artist"] = ev["artist"]
    artist = str(ev.get("artist") or "").strip()
    if artist:
        period["artists"][artist] = period["artists"].get(artist, 0) + 1
    d = period["daily"].setdefault(day, {"plays": 0, "duration_s": 0})
    d["plays"] += 1
    d["duration_s"] += max(0, int(ev.get("duration_s") or 0))


def _apply_event(snap: dict, ev: dict, bounds: dict[str, tuple[float, float]]) -> None:
    ts = float(ev.get("ts") or 0)
    if ts <= 0:
        return
    recent = snap["recent"]
    # 同一秒重复上报不产生重复条目（避免双击/重试刷屏）
    if any(all(it.get(k) == ev.get(k) for k in ("ts", "guid", "origin", "title"))
           for it in recent[:8]):
        return
    recent.insert(0, ev)
    if len(recent) > RECENT_LIMIT:
        del recent[RECENT_LIMIT:]
    day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    for period_name, (start, end) in bounds.items():
        if start <= ts <= end:
            _apply_period_event(snap["periods"][period_name], ev, day)


def _read_events(path: str) -> list[dict]:
    out: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("guid"):
                    out.append(ev)
    except FileNotFoundError:
        return []
    except OSError as e:
        dailyrec.logger.warning("play stats read failed %s: %s", path, e)
        return []
    return out[-MAX_LOG_EVENTS:]


def _write_events(path: str, events: list[dict]) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            for ev in events:
                fh.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n")
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError as e:
        dailyrec.logger.warning("play stats rewrite failed %s: %s", path, e)
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _append_event_line(path: str, ev: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n")
    except OSError as e:
        dailyrec.logger.warning("play stats append failed %s: %s", path, e)


def _build_event(
    guid: str,
    track: dict | None = None,
    origin: str = "online",
    ts: float | None = None,
) -> dict:
    tr = track or {}
    ev = {
        "ts": int(ts if ts is not None else time.time()),
        "guid": guid,
        "title": str(tr.get("title") or tr.get("name") or ""),
        "artist": str(tr.get("artist") or ""),
        "album": str(tr.get("album") or ""),
        "duration_s": int(tr.get("duration_s") or (tr.get("duration_ms") or 0) / 1000 or 0),
        "source": str(tr.get("source") or ""),
        "origin": origin,
    }
    if origin == "local" and isinstance(tr.get("local_row"), dict):
        ev["local_row"] = tr["local_row"]
    return ev


def _parse_updated_at(raw: str) -> float | None:
    """解析官方 music.db 的 updated_at（ISO 或 'YYYY-MM-DD HH:MM:SS+08:00'）。"""
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.timestamp()
        return dt.timestamp()
    except ValueError:
        return None


def _local_rows(db_path: str, user_guid: str) -> list[tuple[int, int, str, dict]]:
    """后台线程读取官方库 play_history 增量；返回 (track_id, play_count, updated_at, row)。"""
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
               t.id AS track_id, ph.play_count, ph.updated_at
          FROM play_history ph
          JOIN track t ON t.id = ph.track_id
          JOIN audio_file af ON af.id = t.audio_file_id
          LEFT JOIN album al ON al.id = t.album_id
         WHERE ph.user_id = ? AND t.is_audio_file_deleted = 0
           AND t.is_admin_deleted = 0 AND af.is_physical_file_deleted = 0
    """
    cols = ["guid", "title", "year", "disc_no", "track_no", "isrc", "duration_ms",
            "is_cue", "cover_guid", "path", "suffix", "size", "bitrate", "sample_rate",
            "bit_depth", "channel", "container", "codec", "artists", "artist_guids",
            "album_guid", "album", "release_date", "track_id", "play_count", "updated_at"]
    try:
        with dailyrec._music_db(db_path) as con:
            rows = con.execute(sql, (uid,)).fetchall()
    except Exception as e:
        dailyrec.logger.warning("play stats local poll failed: %s", e)
        return []
    out = []
    for row in rows:
        d = dict(zip(cols, row))
        out.append((int(d["track_id"]), int(d.get("play_count") or 0), str(d.get("updated_at") or ""), d))
    return out


def _poll_local_once(user_guid: str, db_path: str, bounds: dict[str, tuple[float, float]]) -> list[dict]:
    """对比 play_count 基线，把新增播放折算成事件；首次只建基线并补最近 30 天各 1 条。"""
    rows = _local_rows(db_path, user_guid)
    if not rows:
        return []
    now = time.time()
    first = user_guid not in _LOCAL_CURSORS
    cursor = _LOCAL_CURSORS.setdefault(user_guid, {})
    events: list[dict] = []
    for track_id, play_count, updated_at, row in rows:
        prev = cursor.get(track_id)
        if prev is None:
            cursor[track_id] = (play_count, updated_at)
            if first:
                ts = _parse_updated_at(updated_at)
                if ts and now - ts <= 30 * 86400:
                    events.append(_build_event(
                        str(row.get("guid") or ""),
                        {"title": row.get("title"), "artist": row.get("artists"),
                         "album": row.get("album"), "duration_ms": row.get("duration_ms"),
                         "local_row": row},
                        origin="local", ts=ts,
                    ))
            continue
        old_count, old_updated = prev
        cursor[track_id] = (play_count, updated_at)
        delta = play_count - old_count
        if delta <= 0:
            continue
        delta = min(delta, 100)
        for i in range(delta):
            ts = int(now) - (delta - 1 - i)
            events.append(_build_event(
                str(row.get("guid") or ""),
                {"title": row.get("title"), "artist": row.get("artists"),
                 "album": row.get("album"), "duration_ms": row.get("duration_ms"),
                 "local_row": row},
                origin="local", ts=ts,
            ))
    return events


def refresh(user_guid: str, db_path: str = "") -> dict:
    """后台重建用户快照。返回内存快照；重复调用合并去重。"""
    if not user_guid:
        return _empty_snapshot()
    with _LOCK:
        if user_guid in _REFRESHING:
            return _SNAPSHOTS.get(user_guid, _empty_snapshot())
        _REFRESHING.add(user_guid)
    try:
        path = play_log_path(user_guid)
        events = _read_events(path)
        db = db_path or str(dailyrec.music_db_path())
        bounds = period_bounds()
        local_events = _poll_local_once(user_guid, db, bounds)
        all_events = events + local_events
        all_events.sort(key=lambda e: int(e.get("ts") or 0))
        snap = _empty_snapshot()
        for ev in all_events:
            _apply_event(snap, ev, bounds)
        snap["generated_at"] = time.time()
        with _LOCK:
            _SNAPSHOTS[user_guid] = snap
        if local_events:
            with _LOG_LOCK:
                for ev in local_events:
                    _append_event_line(path, ev)
        if len(events) > MAX_LOG_EVENTS:
            with _LOG_LOCK:
                _write_events(path, events[-MAX_LOG_EVENTS:])
        return snap
    except Exception as e:
        dailyrec.logger.warning("play stats refresh failed for %s: %s", user_guid, e)
        return _SNAPSHOTS.get(user_guid, _empty_snapshot())
    finally:
        with _LOCK:
            _REFRESHING.discard(user_guid)


def get_snapshot(user_guid: str, db_path: str = "") -> dict:
    """只读内存快照；过期时后台刷新，先返回现有数据，绝不阻塞界面。"""
    if not user_guid:
        return _empty_snapshot()
    with _LOCK:
        snap = _SNAPSHOTS.get(user_guid)
    stale = snap is None or (time.time() - float(snap.get("generated_at") or 0)) > SNAPSHOT_TTL
    if stale and user_guid not in _REFRESHING:
        threading.Thread(target=refresh, args=(user_guid, db_path), daemon=True,
                         name=f"play-stats-refresh-{dailyrec._safe_user_name(user_guid)}").start()
    return snap if snap is not None else _empty_snapshot()


def record_play(user_guid: str, guid: str, track: dict | None = None, origin: str = "online") -> None:
    """播放上报入口：追加一行事件日志并即时更新内存快照。"""
    if not user_guid or not guid:
        return
    ev = _build_event(guid, track, origin=origin)
    path = play_log_path(user_guid)
    with _LOG_LOCK:
        _append_event_line(path, ev)
    with _LOCK:
        snap = _SNAPSHOTS.get(user_guid)
        if snap is not None:
            _apply_event(snap, ev, period_bounds(ev["ts"]))
        else:
            # 快照尚未构建：先建空快照承载本次事件，后台刷新会合并磁盘日志
            snap = _empty_snapshot()
            _apply_event(snap, ev, period_bounds(ev["ts"]))
            _SNAPSHOTS[user_guid] = snap
            threading.Thread(target=refresh, args=(user_guid,), daemon=True,
                             name="play-stats-refresh-initial").start()


def _duration_label(duration_s: int) -> str:
    if duration_s < 3600:
        return f"{max(1, round(duration_s / 60))} 分钟" if duration_s else "0 分钟"
    return f"{duration_s / 3600:.1f} 小时"


def period_summary(snap: dict, period: str) -> dict:
    p = snap["periods"][period]
    tracks = sorted(p["tracks"].values(), key=lambda t: (-t["plays"], -t["last_played"]))[:TOP_TRACKS_LIMIT]
    artists = sorted(p["artists"].items(), key=lambda kv: (-kv[1], kv[0]))[:20]
    daily = [{"date": k, "plays": v["plays"], "duration_s": v["duration_s"]}
             for k, v in sorted(p["daily"].items())]
    return {
        "plays": p["plays"],
        "duration_s": p["duration_s"],
        "unique_tracks": len(p["tracks"]),
        "top_tracks": tracks,
        "top_artists": [{"name": k, "plays": v} for k, v in artists],
        "daily": daily,
    }


def summary(user_guid: str, db_path: str = "") -> dict:
    """周/月/年总结与播放记录概览（只读内存快照）。"""
    snap = get_snapshot(user_guid, db_path=db_path)
    return {
        "generated_at": snap["generated_at"],
        "recent_count": len(snap["recent"]),
        "recent": snap["recent"][:50],
        "week": period_summary(snap, "week"),
        "month": period_summary(snap, "month"),
        "year": period_summary(snap, "year"),
    }


def card_name(card_id: str, snap: dict) -> str:
    label = CARD_LABELS[card_id]
    period = CARD_PERIODS.get(card_id)
    if not period:
        return f"{label} · {len(snap['recent'])} 次" if snap["recent"] else label
    p = snap["periods"][period]
    if not p["plays"]:
        return label
    return f"{label} · {p['plays']} 次 / {_duration_label(p['duration_s'])}"


def entry_from_guid(guid: str) -> dict | None:
    s = str(guid or "")
    if not s.startswith(GUID_PREFIX):
        return None
    cid = s[len(GUID_PREFIX):]
    if cid not in CARD_LABELS:
        return None
    return {"id": cid, "name": CARD_LABELS[cid]}


def tracks_for(card_id: str, user_guid: str, db_path: str = "") -> tuple[list[dict], str]:
    """返回 (曲目事件列表, 歌单名)；列表只读内存快照。"""
    snap = get_snapshot(user_guid, db_path=db_path)
    if card_id == "play-history":
        return list(snap["recent"]), card_name(card_id, snap)
    period = CARD_PERIODS.get(card_id)
    if not period:
        return [], CARD_LABELS.get(card_id, "")
    tracks = sorted(snap["periods"][period]["tracks"].values(),
                    key=lambda t: (-t["plays"], -t["last_played"]))[:TOP_TRACKS_LIMIT]
    return tracks, card_name(card_id, snap)


def cards(user_guid: str, fake_guid_fn, enabled_ids: tuple[str, ...] | None = None) -> list[dict]:
    """注入首页的播放记录与周/月/年总结卡片。"""
    snap = get_snapshot(user_guid)
    out = []
    ts = int(time.time())
    for cid in (enabled_ids or CARD_IDS):
        if cid not in CARD_LABELS:
            continue
        tracks, name = tracks_for(cid, user_guid)
        if not tracks:
            continue
        cover = ""
        if tracks:
            first = tracks[0]
            cover = str(first.get("guid") or "")
            if cover.startswith("online:"):
                cover = fake_guid_fn(cover)
            elif first.get("origin") == "local" and isinstance(first.get("local_row"), dict):
                cover = str(first["local_row"].get("cover_guid") or cover)
        out.append({
            "guid": fake_guid_fn(GUID_PREFIX + cid),
            "name": name,
            "coverId": cover,
            "createdAt": ts,
            "updatedAt": ts,
            "trackCount": len(tracks),
            "isDaily": False,
        })
    return out


def start_background(db_path_fn=None) -> None:
    """启动时/周期性刷新已知用户的快照与本地播放增量。"""
    def _loop():
        while True:
            try:
                db = str(db_path_fn() or "") if db_path_fn else ""
                known = set(_SNAPSHOTS)
                try:
                    for name in os.listdir(play_log_dir()):
                        if name.endswith(".jsonl"):
                            known.add(name[:-6])
                except OSError:
                    pass
                for user in known:
                    refresh(user, db)
            except Exception as e:
                dailyrec.logger.debug("play stats background loop: %s", e)
            time.sleep(LOCAL_POLL_INTERVAL)
    threading.Thread(target=_loop, daemon=True, name="play-stats-poll").start()

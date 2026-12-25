"""Music 项目在线音源适配层（从 D:/projects/music/uui_app/src/music_source.cpp 忠实移植）。

只做轻量搜索（一次平台请求拿列表），直链在播放时按需 resolve，
与 Music 桌面端行为一致，避免 musicdl 搜索阶段逐条解析造成的 20~33 秒耗时。
"""

from __future__ import annotations

import json
import html
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlencode

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")
MIGU_KEY = "Jk8qzuePiJ1qE3mDYhLQ3T73DtDoAhLP"
TIMEOUT = 8.0

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA})
_TLS = threading.local()


def _session() -> requests.Session:
    """每线程独立 Session：requests.Session 非线程安全，并发搜索会互相污染。"""
    s = getattr(_TLS, "s", None)
    if s is None:
        s = requests.Session()
        s.headers.update({"User-Agent": UA})
        _TLS.s = s
    return s


class SourceException(Exception):
    pass


def _get(url: str, *, headers: dict | None = None, referer: str = "", timeout: float = TIMEOUT) -> bytes:
    h = {"User-Agent": UA}
    if referer:
        h["Referer"] = referer
    if headers:
        h.update(headers)
    r = _session().get(url, headers=h, timeout=timeout)
    r.raise_for_status()
    return r.content


def _json(url: str, **kw) -> dict:
    raw = _get(url, **kw)
    if not raw:
        raise SourceException("空响应")
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except Exception as exc:
        raise SourceException(f"响应解析失败: {exc}") from exc


def _ext_of(url: str, fallback: str = "mp3") -> str:
    clean = url.split("?", 1)[0].split("#", 1)[0]
    dot = clean.rfind(".")
    if dot < 0 or dot == len(clean) - 1:
        return fallback
    ext = clean[dot + 1:].lower()
    return ext if len(ext) <= 5 else fallback


def _is_kuwo_preview(url: str) -> bool:
    return "/lx/resource/" in url.lower()


def _refusal(body: dict) -> str:
    msg = body.get("msg") or body.get("message")
    if isinstance(msg, str) and msg:
        return msg
    if "code" in body:
        return f"code={body['code']}"
    return "无可用直链"


def _int(v, default: int = 0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _migu_headers(extra: dict | None = None) -> dict:
    h = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://h5.nf.migu.cn",
        "ua": "Android_migu",
        "version": "6.8.8",
        "channel": "014021I",
        "subchannel": "014021I",
    }
    if extra:
        h.update(extra)
    return h


def _migu_decrypt(raw: bytes) -> dict:
    if len(raw) <= 4 or raw[:3] != b"\xab\xcd\x01":
        raise SourceException("咪咕响应不是加密格式")
    seed = raw[3]
    key = MIGU_KEY.encode("ascii")
    out = bytes((raw[4 + i] + seed - key[i % len(key)]) & 0xFF for i in range(len(raw) - 4))
    try:
        return json.loads(out.decode("utf-8", errors="replace"))
    except Exception as exc:
        raise SourceException(f"咪咕解密后解析失败: {exc}") from exc


def _migu_get(url: str, *, extra: dict | None = None, force_signature: bool = False) -> dict:
    raw = _get(url, headers=_migu_headers(extra), referer="https://h5.nf.migu.cn/")
    magic = len(raw) > 3 and raw[:3] == b"\xab\xcd\x01"
    stripped = raw.lstrip()
    looks_json = stripped[:1] in (b"{", b"[")
    do_decrypt = (magic or (force_signature and not looks_json)) and len(raw) > 4
    if do_decrypt:
        try:
            return _migu_decrypt(raw)
        except SourceException:
            pass
    return json.loads(raw.decode("utf-8", errors="replace"))


# ---------------------------------------------------------------------------
# 搜索（对应 kuwoSearch / miguSearch / searchOnline）
# ---------------------------------------------------------------------------

def kuwo_search(keyword: str, page: int = 0, limit: int = 20) -> list[dict]:
    qs = urlencode({
        "vipver": "1", "client": "kt", "ft": "music", "cluster": "0",
        "strategy": "2012", "encoding": "utf8", "rformat": "json", "mobi": "1",
        "issubtitle": "1", "show_copyright_off": "1",
        "pn": str(page), "rn": str(limit), "all": keyword,
    })
    data = _json("http://www.kuwo.cn/search/searchMusicBykeyWord?" + qs,
                 referer="http://www.kuwo.cn/")
    out: list[dict] = []
    for r in data.get("abslist") or []:
        rid = str(r.get("MUSICRID") or "")
        if rid.startswith("MUSIC_"):
            rid = rid[6:]
        name = str(r.get("SONGNAME") or "")
        if not rid or not name:
            continue
        short = str(r.get("web_albumpic_short") or "")
        # web_albumpic_short 形如 "120/s3s94/93/211513640.jpg"，换 300 尺寸需去掉前缀尺寸段
        pic_path = short.split("/", 1)[1] if "/" in short else short
        cover = ("https://img2.kuwo.cn/star/albumcover/300/" + pic_path) if pic_path else str(r.get("hts_MVPIC") or "")
        out.append({
            "id": f"kuwo:{rid}",
            "source": "kuwo",
            "title": name,
            "artist": str(r.get("ARTIST") or ""),
            "album": str(r.get("ALBUM") or ""),
            "duration_s": _int(r.get("DURATION")),
            "ext": "flac",
            "cover_url": cover,
            "quality": "unknown",
            "protocol": "http",
            "delivery": "direct",
            "unsupported_reason": None,
            "bitrate": 0,
            "samplerate": 0,
            "codec": "",
            "channels": 0,
            "file_size": None,
            "albummid": "",
            "_rid": rid,
        })
    return out


def migu_search(keyword: str, page: int = 1, limit: int = 20) -> list[dict]:
    qs = urlencode({
        "text": keyword, "pageNo": str(page), "pageSize": str(limit),
        "isCopyright": "1", "sort": "1",
        "searchSwitch": '{"song":1,"album":0,"singer":0,"tagSong":1,"mvSong":0,"bestShow":1}',
    })
    data = _migu_get("https://c.musicapp.migu.cn/v1.0/content/search_all.do?" + qs)
    srd = data.get("songResultData")
    items = srd.get("result") if isinstance(srd, dict) else srd
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for m in items:
        if not isinstance(m, dict):
            continue
        rid = str(m.get("contentId") or "")
        name = str(m.get("name") or m.get("songName") or "")
        if not rid or not name:
            continue
        singers = m.get("singers") or m.get("singerList") or []
        artist = "、".join(str(s.get("name") or "") for s in singers
                          if isinstance(s, dict) and s.get("name"))
        alb = m.get("album")
        if isinstance(alb, dict):
            album = str(alb.get("name") or "")
            cover = str(alb.get("picUrl") or alb.get("cover") or "")
        else:
            album = str(alb or "")
            cover = ""
        out.append({
            "id": f"migu:{rid}",
            "source": "migu",
            "title": name,
            "artist": artist,
            "album": album,
            "duration_s": _int(m.get("duration")),
            "ext": "mp3",
            "cover_url": cover,
            "quality": "unknown",
            "protocol": "http",
            "delivery": "direct",
            "unsupported_reason": None,
            "bitrate": 0,
            "samplerate": 0,
            "codec": "",
            "channels": 0,
            "file_size": None,
            "albummid": "",
            "_rid": rid,
            "_copyright_id": str(m.get("copyrightId") or ""),
        })
    return out


def search_online(keyword: str, limit: int = 20) -> list[dict]:
    """酷我优先，必要时咪咕补足；搜索阶段不做逐条直链解析。"""
    out: list[dict] = []
    errors: list[str] = []
    try:
        out.extend(kuwo_search(keyword, 0, limit))
    except Exception as exc:
        errors.append(f"酷我：{exc}")
    if len(out) < limit:
        try:
            out.extend(migu_search(keyword, 1, limit - len(out)))
        except Exception as exc:
            errors.append(f"咪咕：{exc}")
    seen: set[str] = set()
    dedup: list[dict] = []
    for item in out:
        key = f"{item['title']}|{item['artist']}".lower()
        if key not in seen:
            seen.add(key)
            dedup.append(item)
    if not dedup and errors:
        raise SourceException("在线搜索失败：" + "；".join(errors))
    return dedup[:limit]


# ---------------------------------------------------------------------------
# 直链解析（对应 kuwoResolveUrl / miguResolveUrl / resolveUrl）
# ---------------------------------------------------------------------------

def kuwo_resolve_url(rid: str, quality: str = "lossless",
                     exclude: set[str] | list[str] | None = None) -> tuple[str, str, str]:
    """三源并发探测，先到且非试听片段的直链胜出（与 Music 的三源兜底链一致）。"""
    errors: list[str] = []

    def haitangw() -> tuple[str, str, str]:
        url = "https://musicapi.haitangw.net/music/kw.php?" + urlencode({
            "id": rid, "level": quality, "type": "json"})
        body = _json(url, timeout=1.2)
        u = str((body.get("data") or {}).get("url") or "")
        if not u.startswith("http"):
            raise SourceException(_refusal(body))
        if _is_kuwo_preview(u):
            raise SourceException("仅返回试听片段，已拒绝")
        return u, "haitangw", _ext_of(u, "flac")

    def lxmusic() -> tuple[str, str, str]:
        lxq = "flac" if quality == "lossless" else ("320" if quality == "exhigh" else "128")
        url = f"https://lxmusicapi.onrender.com/url/kw/{rid}/{lxq}"
        body = _json(url, headers={
            "X-Request-Key": "share-v3",
            "Content-Type": "application/json",
            "User-Agent": "lx-music-request/2.6.0",
        }, timeout=1.2)
        u = str(body.get("url") or "")
        if not u.startswith("http"):
            raise SourceException(_refusal(body))
        if _is_kuwo_preview(u):
            raise SourceException("仅返回试听片段，已拒绝")
        return u, "lxmusic", _ext_of(u, "flac")

    def nxinxz() -> tuple[str, str, str]:
        url = "http://music.nxinxz.com/kw.php?" + urlencode({
            "id": rid, "level": quality, "type": "json"})
        last_err = "无 url"
        for attempt in range(1):
            try:
                body = _json(url, timeout=1.8)
                u = str((body.get("data") or {}).get("url") or "")
                if u.startswith("http"):
                    if _is_kuwo_preview(u):
                        last_err = "仅返回试听片段，已拒绝"
                        continue
                    return u, "nxinxz", _ext_of(u, "flac")
                last_err = "无 url"
            except Exception as exc:
                last_err = str(exc)
        raise SourceException(last_err)

    skip = set(exclude or ())
    tasks = {name: fn for name, fn in (("haitangw", haitangw), ("lxmusic", lxmusic), ("nxinxz", nxinxz))
             if name not in skip}
    if not tasks:
        tasks = {"haitangw": haitangw, "lxmusic": lxmusic, "nxinxz": nxinxz}
    # 直链源偶发 429/连接超时，先重试一轮瞬时失败再退到 QQ 有损回退，
    # 避免把本来可得的 flac 误降成 mp3。
    for attempt in range(2):
        if attempt:
            errors.clear()
            time.sleep(0.35)
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            futures = {
                pool.submit(fn): name for name, fn in tasks.items()
            }
            for fut in as_completed(futures):
                name = futures[fut]
                try:
                    return fut.result()
                except Exception as exc:
                    errors.append(f"{name}: {exc}")
    raise SourceException("所有直链源均失败或只返回试听片段：" + "；".join(errors))


def migu_resolve_url(content_id: str, copyright_id: str = "", tone_flag: str = "SQ") -> tuple[str, str, str]:
    qs = urlencode({
        "contentId": content_id, "copyrightId": copyright_id,
        "resourceType": "2", "netType": "01", "toneFlag": tone_flag,
        "scene": "", "lowerQualityContentId": content_id,
    })
    listen_url = ""
    try:
        data = _migu_get("https://c.musicapp.migu.cn/strategy/listen-url/h5/v2.4?" + qs,
                         extra={"Content-Type": "application/json;charset=UTF-8",
                                "birth": "h5page", "signature": "1"},
                         force_signature=True)
        inner = data.get("data")
        if isinstance(inner, dict):
            listen_url = str(inner.get("url") or "").replace("MP3_128_16_Stero", "MP3_320_16_Stero")
    except Exception:
        pass
    if listen_url.startswith("http"):
        return listen_url, "migu", _ext_of(listen_url, "mp3")
    fallback = ("https://app.pd.nf.migu.cn/MIGUM3.0/v1.0/content/sub/listenSong.do?"
                + urlencode({
                    "channel": "mx", "copyrightId": copyright_id, "contentId": content_id,
                    "toneFlag": tone_flag, "resourceType": "2",
                    "userId": "15548614588710179085069", "netType": "00",
                }))
    return fallback, "migu-fallback", _ext_of(fallback, "mp3")


def _qq_post_json(url: str, payload: dict, *, referer: str = "https://y.qq.com/",
                  timeout: float = 4.0) -> dict:
    headers = {
        "User-Agent": UA,
        "Referer": referer,
        "Content-Type": "application/json;charset=UTF-8",
        "Accept": "application/json, text/plain, */*",
    }
    try:
        resp = _session().post(url, json=payload, headers=headers, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        raise SourceException(f"请求失败: {exc}") from exc
    if not isinstance(data, dict):
        raise SourceException("响应格式异常")
    return data


def _qq_search_song(title: str, artist: str, duration: int = 0) -> dict | None:
    """在 QQ 音乐搜索同曲，标题/歌手必须匹配，避免回退到翻唱或同名曲。"""
    title = str(title or "").strip()
    artist = str(artist or "").strip()
    if not title:
        return None
    search = _json(
        "https://c.y.qq.com/soso/fcgi-bin/client_search_cp?"
        + urlencode({"w": f"{title} {artist}".strip(), "format": "json", "p": 1, "n": 8}),
        referer="https://y.qq.com/", timeout=3.0,
    )
    songs = (((search.get("data") or {}).get("song") or {}).get("list") or [])
    want_title = _match_key(title)
    want_base = _match_key(_base_title(title))
    want_artist = _match_key(artist)
    best, best_score = None, 0.0
    for idx, song in enumerate(songs):
        if not isinstance(song, dict) or not song.get("songmid"):
            continue
        cand_title = str(song.get("songname") or song.get("title") or "")
        cand_key = _match_key(cand_title)
        cand_base = _match_key(_base_title(cand_title))
        if want_title and want_title == cand_key:
            score = 3.0
        elif want_base and want_base == cand_base:
            score = 2.2
        elif want_title and (want_title in cand_key or cand_key in want_title):
            score = 1.6
        else:
            continue
        if want_artist:
            singers = song.get("singer") or []
            cand_artist = _match_key(" ".join(
                str(s.get("name") or "") for s in singers if isinstance(s, dict)
            ))
            if not cand_artist or not (want_artist in cand_artist or cand_artist in want_artist):
                continue
            score += 1.5
        cand_duration = _int(song.get("interval"), 0)
        if duration and cand_duration and abs(cand_duration - duration) > 20:
            continue
        score -= idx * 0.01
        if score > best_score:
            best, best_score = song, score
    if best and best_score >= 1.6:
        return best
    return None


def _qq_play_url(songmid: str, quality: str = "lossless") -> tuple[str, str]:
    """取 QQ 音乐 vkey 直链；无损档先试 F000 flac，再逐档降级到 320k/128k mp3/m4a。"""
    if quality in ("128", "mp3", "standard"):
        prefixes = [("M500", "mp3"), ("C400", "m4a"), ("M800", "mp3")]
    else:
        prefixes = [("F000", "flac"), ("M800", "mp3"), ("M500", "mp3"), ("C400", "m4a")]
    last_err = ""
    for prefix, ext in prefixes:
        filename = f"{prefix}{songmid}{songmid}.{ext}"
        payload = {
            "req_1": {
                "module": "vkey.GetVkeyServer",
                "method": "CgiGetVkey",
                "param": {
                    "filename": [filename],
                    "guid": "10000",
                    "songmid": [songmid],
                    "songtype": [0],
                    "uin": "0",
                    "loginflag": 1,
                    "platform": "20",
                },
            },
            "loginUin": "0",
            "comm": {"uin": "0", "format": "json", "ct": 24, "cv": 0},
        }
        data = _qq_post_json("https://u.y.qq.com/cgi-bin/musicu.fcg", payload)
        req = data.get("req_1") if isinstance(data.get("req_1"), dict) else {}
        inner = req.get("data") if isinstance(req.get("data"), dict) else {}
        infos = inner.get("midurlinfo") or []
        info = infos[0] if infos and isinstance(infos[0], dict) else {}
        purl = str(info.get("purl") or "")
        sip = inner.get("sip") or []
        if purl:
            if purl.startswith("http"):
                return purl, ext
            if sip and str(sip[0]):
                return str(sip[0]).rstrip("/") + "/" + purl.lstrip("/"), ext
        last_err = str(info.get("errtype") or req.get("msg") or data.get("msg") or "")
    raise SourceException(f"QQ 音乐无可用直链（{last_err or '可能需要登录或版权受限'}）")


def _qq_play_for_item(item: dict, quality: str = "lossless") -> tuple[str, str, str]:
    """酷我直链仅剩试听/失败时，按 标题+歌手 找 QQ 音乐同曲并取可播放直链。"""
    title = str(item.get("title") or "").strip()
    artist = str(item.get("artist") or "").strip()
    if not title or not artist:
        try:
            detail = detail_for(item)
        except Exception:
            detail = {}
        if isinstance(detail, dict):
            title = title or str(detail.get("title") or "").strip()
            artist = artist or str(detail.get("artist") or "").strip()
            if title and not item.get("title"):
                item["title"] = title
            if artist and not item.get("artist"):
                item["artist"] = artist
    if not title:
        raise SourceException("缺少曲名，无法匹配 QQ 音乐")
    song = _qq_search_song(title, artist, _int(item.get("duration_s"), 0))
    if not song:
        who = f" - {artist}" if artist else ""
        raise SourceException(f"QQ 音乐未找到同曲「{title}{who}」")
    songmid = str(song.get("songmid") or "")
    url, ext = _qq_play_url(songmid, quality)
    return url, ext, songmid


def resolve_url(item: dict, quality: str = "lossless",
                exclude: set[str] | list[str] | None = None,
                refresh_qq: bool = False) -> tuple[str, str, str]:
    src = item.get("source")
    rid = item.get("_rid") or str(item.get("id") or "").split(":", 1)[-1]
    if src == "kuwo":
        try:
            if refresh_qq:
                url, ext, _ = _qq_play_for_item(item, quality)
                return url, "qq", ext
            return kuwo_resolve_url(rid, quality, exclude=exclude)
        except SourceException as exc:
            if refresh_qq or "qq" in set(exclude or ()):
                raise
            try:
                url, ext, _ = _qq_play_for_item(item, quality)
            except Exception as qq_exc:
                raise SourceException(f"{exc}；QQ 音乐回退失败：{qq_exc}") from qq_exc
            return url, "qq", ext
    if src == "migu":
        return migu_resolve_url(rid, item.get("_copyright_id", ""), "SQ")
    raise SourceException(f"未知音源「{src}」")


# ---------------------------------------------------------------------------
# 歌词（按平台补 LRC，取不到返回空串，不影响播放）
# ---------------------------------------------------------------------------

def _kuwo_detail(rid: str) -> dict:
    """酷我曲目详情：m 站优先（www 站常被限流返回 status=301）。"""
    qs = urlencode({"musicId": rid})
    for host in ("https://m.kuwo.cn", "http://www.kuwo.cn"):
        try:
            data = _json(f"{host}/newh5/singles/songinfoandlrc?" + qs,
                         referer="http://www.kuwo.cn/", timeout=3.0)
            d = data.get("data")
            if isinstance(d, dict) and d:
                return d
        except Exception:
            pass
    return {}


_LRC_BARE_TIME_RE = re.compile(r"\[(\d+(?:\.\d+)?)\]")
_QQ_LYRIC_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_QQ_LYRIC_LOCK = threading.Lock()
_QQ_LYRIC_TTL = 3600.0
_QQ_LYRIC_EMPTY_TTL = 300.0


def normalize_lrc_timestamps(text: str) -> str:
    """酷我 lrclist 的 time 是裸秒数（[12.96]），转成标准 LRC [mm:ss.xx]。

    否则客户端 LRC 解析器不认裸秒标签，整首歌词会被当成纯文本、无法滚动。
    """
    def _to_lrc(match: re.Match) -> str:
        try:
            total_cs = int(round(float(match.group(1)) * 100))
        except (ValueError, OverflowError):
            return match.group(0)
        minutes, rest = divmod(total_cs, 6000)
        return f"[{minutes:02d}:{rest // 100:02d}.{rest % 100:02d}]"

    return _LRC_BARE_TIME_RE.sub(_to_lrc, text or "")


def _match_key(text: str) -> str:
    return re.sub(r"[\s\-_/、,，.。!！?？'\"“”‘’()（）\[\]【】&＆]+", "", str(text or "").lower())


def _base_title(text: str) -> str:
    return re.sub(r"[\(（\[【].*?[\)）\]】]", "", str(text or "")).strip()


def _qq_lyric_for(title: str, artist: str) -> str:
    """酷我/咪咕缺歌词时，用 QQ 音乐搜索同曲并取标准 LRC 作为回退。"""
    title = str(title or "").strip()
    artist = str(artist or "").strip()
    if not title:
        return ""
    key = (title, artist)
    now = time.time()
    with _QQ_LYRIC_LOCK:
        cached = _QQ_LYRIC_CACHE.get(key)
        if cached and now - cached[0] < (_QQ_LYRIC_TTL if cached[1] else _QQ_LYRIC_EMPTY_TTL):
            return cached[1]
    lyric = ""
    try:
        search = _json(
            "https://c.y.qq.com/soso/fcgi-bin/client_search_cp?"
            + urlencode({"w": f"{title} {artist}".strip(), "format": "json", "p": 1, "n": 5}),
            referer="https://y.qq.com/", timeout=3.0,
        )
        songs = (((search.get("data") or {}).get("song") or {}).get("list") or [])
        want_title = _match_key(title)
        want_base = _match_key(_base_title(title))
        want_artist = _match_key(artist)
        best, best_score = None, 0.0
        for idx, song in enumerate(songs):
            if not isinstance(song, dict) or not song.get("songmid"):
                continue
            cand_title = str(song.get("songname") or song.get("title") or "")
            cand_key = _match_key(cand_title)
            cand_base = _match_key(_base_title(cand_title))
            if want_title and want_title == cand_key:
                score = 3.0
            elif want_base and want_base == cand_base:
                score = 2.2
            elif want_title and (want_title in cand_key or cand_key in want_title):
                score = 1.6
            else:
                continue
            singers = song.get("singer") or []
            cand_artist = _match_key(" ".join(
                str(s.get("name") or "") for s in singers if isinstance(s, dict)
            ))
            if want_artist and cand_artist and (want_artist in cand_artist or cand_artist in want_artist):
                score += 1.5
            score -= idx * 0.01
            if score > best_score:
                best, best_score = song, score
        if best and best_score >= 1.6:
            data = _json(
                "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg?"
                + urlencode({"songmid": best["songmid"], "format": "json", "nobase64": 1, "g_tk": 5381}),
                referer="https://y.qq.com/", timeout=3.0,
            )
            raw = data.get("lyric") or data.get("lrc") or ""
            if isinstance(raw, str) and raw.strip():
                lyric = normalize_lrc_timestamps(html.unescape(raw)).strip()
    except Exception:
        lyric = ""
    with _QQ_LYRIC_LOCK:
        if len(_QQ_LYRIC_CACHE) >= 2048:
            _QQ_LYRIC_CACHE.pop(next(iter(_QQ_LYRIC_CACHE)), None)
        _QQ_LYRIC_CACHE[key] = (time.time(), lyric)
    return lyric


def lyric_for(item: dict) -> str:
    src = item.get("source")
    rid = item.get("_rid") or str(item.get("id") or "").split(":", 1)[-1]
    text = ""
    try:
        if src == "kuwo":
            rows = _kuwo_detail(rid).get("lrclist") or []
            text = "\n".join(f"[{float(r.get('time', 0)):.2f}]{r.get('lineLyric', '')}" for r in rows)
            text = normalize_lrc_timestamps(text)
        elif src == "migu":
            data = _migu_get("https://c.musicapp.migu.cn/MIGUM2.0/v1.0/content/sub/getlyric?"
                             + urlencode({"contentId": rid, "copyrightId": item.get("_copyright_id", "")}),
                             timeout=5.0)
            for key in ("lyric", "lrc"):
                val = data.get(key)
                if isinstance(val, str) and val:
                    text = normalize_lrc_timestamps(val)
                    break
            inner = data.get("data")
            if not text and isinstance(inner, dict):
                for key in ("lyric", "lrc"):
                    val = inner.get(key)
                    if isinstance(val, str) and val:
                        text = normalize_lrc_timestamps(val)
                        break
    except Exception:
        pass
    if not text.strip():
        try:
            text = _qq_lyric_for(item.get("title", ""), item.get("artist", ""))
        except Exception:
            text = ""
    return text


def cover_for(item: dict) -> str:
    """搜索结果缺失封面时，从曲目详情接口补取。"""
    if item.get("source") == "kuwo":
        rid = item.get("_rid") or str(item.get("id") or "").split(":", 1)[-1]
        return str(_kuwo_detail(rid).get("pic") or "")
    return ""


def detail_for(item: dict) -> dict:
    """冷启动/榜单点播时从平台详情补全缺失的标题、歌手、专辑、封面和时长。"""
    if str(item.get("source") or "") == "kuwo":
        rid = item.get("_rid") or str(item.get("id") or "").split(":", 1)[-1]
        info = _kuwo_detail(rid).get("songinfo") or {}
        if not isinstance(info, dict):
            return {}
        duration = _int(info.get("duration"), 0)
        return {
            "title": str(info.get("songName") or "").strip(),
            "artist": str(info.get("artist") or "").strip(),
            "album": str(info.get("album") or "").strip(),
            "cover_url": str(info.get("pic") or "").strip(),
            "duration_s": float(duration) if duration else None,
        }
    return {}

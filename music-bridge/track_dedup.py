"""多阶段音乐曲目去重与本地/在线合并。

参考 MusicBrainz / Last.fm 的 track matching 思路，分五层：
  L0 元数据规范化（NFKC、大小写、标点、常见修饰词、繁简、歌手拆分）
  L1 强键精确命中（O(1)）
  L2 CJK 2-gram / 拉丁词倒排召回候选（避免 O(n²)）
  L3 Jaro-Winkler + Levenshtein + 时长 + 专辑 + 版本标签加权打分
  L4 并查集聚类，簇内按「本地 > 可播 > 音质 > 低延迟来源」选代表
  L5 本地锚点优先：在线条目与本地同簇则隐藏，避免重复下载/展示

纯标准库实现，无第三方依赖；1000 条输入通常 < 100ms。
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict
from functools import lru_cache

# ---------------------------------------------------------------------------
# L0 规范化
# ---------------------------------------------------------------------------

# 常见繁体→简体映射（覆盖流行歌名/歌手高频字，避免引入 opencc 依赖）
_T2S = str.maketrans({
    "與": "与", "聽": "听", "愛": "爱", "熱": "热", "國": "国", "樂": "乐",
    "靜": "静", "無": "无", "風": "风", "雲": "云", "夢": "梦", "淚": "泪",
    "說": "说", "話": "话", "語": "语", "詩": "诗", "詞": "词", "響": "响",
    "遠": "远", "離": "离", "別": "别", "歎": "叹", "嘆": "叹", "傷": "伤",
    "戀": "恋", "檢": "检", "驗": "验", "過": "过", "來": "来", "時": "时",
    "間": "间", "燈": "灯", "開": "开", "關": "关", "門": "门", "問": "问",
    "題": "题", "學": "学", "習": "习", "電": "电", "腦": "脑", "車": "车",
    "馬": "马", "鳥": "鸟", "魚": "鱼", "龍": "龙", "飛": "飞", "樹": "树",
    "葉": "叶", "紅": "红", "藍": "蓝", "綠": "绿", "黃": "黄", "舊": "旧",
    "書": "书", "畫": "画", "寫": "写", "讀": "读", "聲": "声", "調": "调",
    "節": "节", "搖": "摇", "滾": "滚", "彈": "弹", "牆": "墙", "橋": "桥",
    "樓": "楼", "簾": "帘", "執": "执", "著": "着", "溫": "温", "涼": "凉",
    "凍": "冻", "陽": "阳", "陰": "阴", "霧": "雾", "樣": "样", "謝": "谢",
    "請": "请", "讓": "让", "給": "给", "帶": "带", "進": "进", "轉": "转",
    "變": "变", "發": "发", "現": "现", "實": "实", "對": "对", "錯": "错",
    "輕": "轻", "長": "长", "記": "记", "憶": "忆", "濃": "浓", "獨": "独",
    "悲": "悲", "永": "永", "曾": "曾", "經": "经", "未": "未", "們": "们",
    "誰": "谁", "麼": "么", "這": "这", "個": "个", "點": "点", "種": "种",
    "條": "条", "隻": "只", "雙": "双", "張": "张", "聖": "圣", "誕": "诞",
    "見": "见", "覺": "觉", "學": "学", "寶": "宝", "貝": "贝", "車": "车",
    "倫": "伦", "侖": "仑", "邊": "边", "裡": "里", "褲": "裤", "銀": "银",
})

# 版本/修饰标签：用于识别「不能合并的版本差异」与「可剥离的发行后缀」
_VERSION_TAG_RE = re.compile(
    r"(?i)(?:[（(\[【]\s*"
    r"(live|现场|演唱會|演唱会|remix|混音|伴奏|instrumental|acoustic|不插电|"
    r"karaoke|ktv|清唱|翻唱|cover|dj|extended|radio\s*edit|slowed|sped\s*up|"
    r"demo|unplugged|studio|vip|mv|官方版|完整版|片段|纯音乐|純音樂)"
    r"\s*[)）\]】])"
)

# 发行噪声后缀（不区分版本，纯包装信息）
_NOISE_RE = re.compile(
    r"(?i)\s*(?:[（(\[【]\s*(?:explicit|deluxe|bonus\s*track|feat\.[^）)\]】]*|"
    r"ft\.[^）)\]】]*)\s*[)）\]】]|[-–—]\s*(?:official\s*(?:audio|video|mv)|"
    r"高清|高音质|无损|無損)\s*$)"
)

_FEAT_RE = re.compile(r"(?i)\s*\b(?:feat\.?|ft\.?|featuring)\b.*$")
_ARTIST_SPLIT_RE = re.compile(r"\s*(?:/|、|,|，|;|；|&|\band\b|vs\.?|feat\.?|ft\.?|\+)\s*", re.I)
_NON_ALNUM_RE = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)


@lru_cache(maxsize=8192)
def _fold(text: str) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).translate(_T2S).casefold()
    return s


@lru_cache(maxsize=8192)
def version_tags(text: str) -> frozenset[str]:
    """提取版本标签（live / remix / 伴奏 ...），用于版本冲突判定。"""
    s = _fold(text)
    tags = set()
    for m in _VERSION_TAG_RE.finditer(s):
        t = re.sub(r"\s+", "", m.group(1))
        # 同义归一
        if t in ("现场", "演唱會", "演唱会"):
            t = "live"
        elif t in ("混音",):
            t = "remix"
        elif t in ("不插电", "unplugged"):
            t = "acoustic"
        elif t in ("純音樂", "纯音乐"):
            t = "instrumental"
        elif t in ("高清", "高音质", "无损", "無損", "官方版", "完整版"):
            continue
        tags.add(t)
    return frozenset(tags)


@lru_cache(maxsize=8192)
def normalize_title(text: str) -> str:
    s = _fold(text)
    s = _NOISE_RE.sub(" ", s)
    s = _VERSION_TAG_RE.sub(" ", s)
    s = _FEAT_RE.sub(" ", s)
    s = _NON_ALNUM_RE.sub("", s)
    return s


def normalize_artists(text) -> tuple[str, ...]:
    """拆分为规范歌手集合（首位为主歌手）。"""
    raw = text if isinstance(text, (list, tuple)) else [str(text or "")]
    out: list[str] = []
    for part in raw:
        for seg in _ARTIST_SPLIT_RE.split(str(part or "")):
            seg = _NON_ALNUM_RE.sub("", _fold(seg))
            if seg and seg not in out:
                out.append(seg)
    return tuple(out)


@lru_cache(maxsize=8192)
def normalize_album(text: str) -> str:
    s = _fold(text)
    s = _VERSION_TAG_RE.sub(" ", s)
    return _NON_ALNUM_RE.sub("", s)


def _duration(item: dict) -> float:
    for k in ("duration_s", "duration", "dt"):
        v = item.get(k)
        if v is None:
            continue
        try:
            f = float(v)
            if f > 1000:  # 毫秒
                f /= 1000.0
            if math.isfinite(f) and f > 0:
                return f
        except (TypeError, ValueError):
            continue
    return 0.0


def _title_of(item: dict) -> str:
    return str(item.get("title") or item.get("name") or item.get("song_name") or "")


def _artist_of(item: dict) -> str:
    v = item.get("artist") or item.get("artists") or item.get("singer") or ""
    if isinstance(v, (list, tuple)):
        return " / ".join(str(x) for x in v)
    return str(v)


def _album_of(item: dict) -> str:
    return str(item.get("album") or item.get("album_name") or "")


# ---------------------------------------------------------------------------
# 字符串相似度：Jaro-Winkler + Levenshtein
# ---------------------------------------------------------------------------

def jaro_winkler(a: str, b: str) -> float:
    if a == b:
        return 1.0
    la, lb = len(a), len(b)
    if not la or not lb:
        return 0.0
    match_dist = max(la, lb) // 2 - 1
    if match_dist < 0:
        match_dist = 0
    a_match = [False] * la
    b_match = [False] * lb
    matches = 0
    for i, ca in enumerate(a):
        lo = max(0, i - match_dist)
        hi = min(lb, i + match_dist + 1)
        for j in range(lo, hi):
            if not b_match[j] and ca == b[j]:
                a_match[i] = b_match[j] = True
                matches += 1
                break
    if not matches:
        return 0.0
    t = 0
    k = 0
    for i in range(la):
        if a_match[i]:
            while not b_match[k]:
                k += 1
            if a[i] != b[k]:
                t += 1
            k += 1
    jaro = (matches / la + matches / lb + (matches - t / 2) / matches) / 3.0
    prefix = 0
    for ca, cb in zip(a[:4], b[:4]):
        if ca == cb:
            prefix += 1
        else:
            break
    return min(1.0, jaro + prefix * 0.1 * (1.0 - jaro))


def levenshtein_similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    la, lb = len(a), len(b)
    if not la or not lb:
        return 0.0
    if abs(la - lb) > max(la, lb):
        return 0.0
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * lb
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
        prev = cur
    return max(0.0, 1.0 - prev[lb] / max(la, lb))


def string_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return max(jaro_winkler(a, b), levenshtein_similarity(a, b))


# ---------------------------------------------------------------------------
# L2 倒排召回
# ---------------------------------------------------------------------------

@lru_cache(maxsize=8192)
def _title_tokens(norm: str) -> frozenset[str]:
    if not norm:
        return set()
    toks: set[str] = set()
    # CJK 2-gram
    cjk = re.findall(r"[\u4e00-\u9fff]+", norm)
    for seg in cjk:
        if len(seg) == 1:
            toks.add(seg)
        else:
            for i in range(len(seg) - 1):
                toks.add(seg[i:i + 2])
    # 拉丁/数字词
    for seg in re.findall(r"[a-z0-9]+", norm):
        toks.add(seg)
        if len(seg) >= 4:
            toks.add(seg[:3])
    return frozenset(toks)


class _UnionFind:
    def __init__(self, n: int):
        self.p = list(range(n))

    def find(self, x: int) -> int:
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


# ---------------------------------------------------------------------------
# L3 打分
# ---------------------------------------------------------------------------

def pair_score(a: dict, b: dict) -> float:
    """返回 [0,1]，或 0 表示明确不是同一首。"""
    ta, tb = a["_title"], b["_title"]
    aa, ab = a["_artists"], b["_artists"]
    if not ta or not tb:
        return 0.0

    da, db = a["_duration"], b["_duration"]
    if da and db and abs(da - db) > 8.0:
        return 0.0  # 时长差过大：同名的不同录音/翻唱

    va, vb = a["_tags"], b["_tags"]
    if va != vb and (va or vb):
        # 版本标签冲突（Live vs 录音室、Remix vs 原版）不允许合并
        return 0.0

    # 完全一致的热路径：跳过正则与编辑距离计算
    if (ta == tb and aa == ab and va == vb and a["_album"] == b["_album"]
            and (not da or not db or abs(da - db) <= 1.0)):
        return 1.0

    # 末尾编号/序号不同（"歌曲001" vs "歌曲002"、"Part 1" vs "Part 2"）视为不同曲目
    tail_a = re.search(r"(\d+)$", ta)
    tail_b = re.search(r"(\d+)$", tb)
    if tail_a and tail_b and tail_a.group(1) != tail_b.group(1) and ta[:-len(tail_a.group(1))] == tb[:-len(tail_b.group(1))]:
        return 0.0

    title_sim = string_similarity(ta, tb)
    if title_sim < 0.72:
        return 0.0

    # 歌手：主歌手必须相似；集合之间有交集则加成
    main_a = aa[0] if aa else ""
    main_b = ab[0] if ab else ""
    if main_a and main_b:
        artist_sim = string_similarity(main_a, main_b)
        if artist_sim < 0.55 and main_a not in main_b and main_b not in main_a:
            return 0.0
    else:
        artist_sim = 0.5 if (main_a or main_b) else 0.8

    overlap = len(set(aa) & set(ab))
    if overlap:
        artist_sim = min(1.0, artist_sim + 0.15 * overlap)

    dur_sim = 1.0
    if da and db:
        diff = abs(da - db)
        dur_sim = 1.0 if diff <= 1.0 else max(0.0, 1.0 - (diff - 1.0) / 7.0)

    al_a, al_b = a["_album"], b["_album"]
    album_sim = string_similarity(al_a, al_b) if (al_a and al_b) else 0.5

    score = 0.55 * title_sim + 0.30 * artist_sim + 0.10 * dur_sim + 0.05 * album_sim
    # 短标题（≤3 字）误合风险高，收紧阈值
    if min(len(ta), len(tb)) <= 3:
        score -= 0.05
    return score


def _accept(score: float, a: dict, b: dict) -> bool:
    da, db = a["_duration"], b["_duration"]
    # 时长差 >3s 时要求极高文本相似度，避免同系列/同名不同录音误合
    if da and db and abs(da - db) > 3.0 and score < 0.94:
        return False
    if score >= 0.86:
        return True
    close_dur = bool(da and db and abs(da - db) <= 2.5)
    same_album = a["_album"] and b["_album"] and a["_album"] == b["_album"]
    return score >= 0.78 and close_dur and bool(same_album)


# ---------------------------------------------------------------------------
# L4 代表选择
# ---------------------------------------------------------------------------

_QUALITY_RANK = {
    "lossless": 4, "flac": 4, "hires": 5, "hi-res": 5, "sq": 3,
    "high": 3, "exhigh": 3, "320": 3, "standard": 2, "mp3": 2, "128": 1,
}
_SOURCE_RANK = {"kuwo": 3, "migu": 2, "netease": 1, "local": 5}


def _playable(item: dict) -> bool:
    if not item.get("id"):
        return False
    if item.get("unavailable") is True or item.get("playable") is False:
        return False
    if item.get("protocol") or item.get("delivery") or item.get("url"):
        return True
    return True  # 未知时保守认为可播，由运行时失败回退处理


def represent_priority(item: dict, is_local: bool = False) -> tuple:
    q = str(item.get("quality") or item.get("ext") or "").lower()
    src = str(item.get("source") or "").lower()
    title = _title_of(item)
    return (
        1 if is_local else 0,
        1 if _playable(item) else 0,
        _QUALITY_RANK.get(q, 2),
        _SOURCE_RANK.get(src, 1),
        -len(title),  # 标题更干净（无冗余包装）优先
    )


def _prepare(item: dict) -> dict:
    raw_title = _title_of(item)
    norm = normalize_title(raw_title)
    return {
        "item": item,
        "_title": norm,
        "_artists": normalize_artists(_artist_of(item)),
        "_album": normalize_album(_album_of(item)),
        "_duration": _duration(item),
        "_tags": version_tags(raw_title),
        "_tokens": _title_tokens(norm),
    }


def _cluster(items: list[dict], local_flags: list[bool]) -> list[list[int]]:
    prepared = [_prepare(it) for it in items]
    n = len(prepared)
    if n <= 1:
        return [[0]] if n == 1 else []

    # 贪心代表聚类（centroid）：每个成员都必须与簇代表通过 pair_score，
    # 避免 A~B、B~C 但 A≁C 的链式传递膨胀。
    clusters: list[list[int]] = []
    reps: list[dict] = []
    rep_of: list[int] = []
    exact: dict[tuple, int] = {}
    inv: dict[str, list[int]] = defaultdict(list)
    for idx, p in enumerate(prepared):
        for tok in p["_tokens"]:
            inv[tok].append(idx)

    def dur_bucket(d: float) -> int:
        return int(round(d / 5.0)) if d else -1

    for idx, p in enumerate(prepared):
        key = (p["_title"], p["_artists"][0] if p["_artists"] else "", p["_tags"], dur_bucket(p["_duration"]))
        target = exact.get(key)
        best_score, best_cluster = 0.0, -1
        if target is not None and _accept(pair_score(p, reps[target]), p, reps[target]):
            best_score, best_cluster = 1.0, target
        else:
            cand: dict[int, int] = defaultdict(int)
            for tok in p["_tokens"]:
                for j in inv.get(tok, ()):
                    if j < idx:
                        cand[j] += 1
            # 共享 token 多的优先；上限 40 个防止热门词退化
            ordered = sorted(cand, key=lambda j: (-cand[j], j))[:40]
            for j in ordered:
                s = pair_score(p, reps[rep_of[j]])
                if s > best_score and _accept(s, p, reps[rep_of[j]]):
                    best_score, best_cluster = s, rep_of[j]
        if best_cluster >= 0:
            clusters[best_cluster].append(idx)
            rep_of.append(best_cluster)
            # 本地条目优先当代表
            if local_flags[idx] and not local_flags[clusters[best_cluster][0]]:
                reps[best_cluster] = p
                exact[key] = best_cluster
        else:
            exact[key] = len(clusters)
            clusters.append([idx])
            reps.append(p)
            rep_of.append(len(clusters) - 1)
    return clusters


def dedup_merge(local_items: list[dict], online_items: list[dict]) -> tuple[list[dict], dict]:
    """合并本地与在线曲目。

    返回 (结果列表, 统计字典)。本地条目在前；与本地同簇的在线条目被隐藏，
    在线内部重复合并为 representative + `_alternatives`（供播放失败切换）。
    """
    items = [dict(x) for x in local_items] + [dict(x) for x in online_items]
    local_flags = [True] * len(local_items) + [False] * len(online_items)
    clusters = _cluster(items, local_flags)

    result: list[dict] = []
    local_keys: list[dict] = []
    stats = {"local_in": len(local_items), "online_in": len(online_items),
             "local_merged": 0, "online_merged": 0, "hidden_by_local": 0,
             "hidden_duplicates": 0}

    for group in clusters:
        has_local = any(local_flags[i] for i in group)
        rep_idx = max(group, key=lambda i: represent_priority(items[i], local_flags[i]))
        rep = items[rep_idx]
        alts = [items[i] for i in group if i != rep_idx]
        if has_local:
            local_reps = [i for i in group if local_flags[i]]
            local_rep = max(local_reps, key=lambda i: represent_priority(items[i], True))
            if local_rep != rep_idx:
                rep = items[local_rep]
                alts = [items[i] for i in group if i != local_rep]
            stats["local_merged"] += sum(1 for i in group if local_flags[i]) - 1
            stats["hidden_by_local"] += sum(1 for i in group if not local_flags[i])
            local_keys.append(_prepare(rep))
            rep["_hidden_online_duplicates"] = sum(1 for i in group if not local_flags[i])
            result.append(rep)
        else:
            # 二次校验：与已选本地锚点同簇则整簇隐藏
            rep_prep = _prepare(rep)
            hidden = False
            for lk in local_keys:
                s = pair_score(lk, rep_prep)
                if _accept(s, lk, rep_prep):
                    hidden = True
                    break
            if hidden:
                stats["hidden_by_local"] += len(group)
                continue
            if len(group) > 1:
                stats["online_merged"] += len(group) - 1
                clean_alts = []
                seen_ids = {str(rep.get("id") or "")}
                for alt in alts:
                    aid = str(alt.get("id") or "")
                    if aid and aid in seen_ids:
                        continue
                    seen_ids.add(aid)
                    clean_alts.append({k: v for k, v in alt.items() if k != "_alternatives"})
                if clean_alts:
                    rep["_alternatives"] = clean_alts
            result.append(rep)
    return result, stats


def dedup_online_only(items: list[dict]) -> tuple[list[dict], dict]:
    return dedup_merge([], items)

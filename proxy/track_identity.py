"""Curated metadata identity for records merged across local and online sources.

The matcher is deliberately conservative: a wrong merge hides a real song and is
worse than leaving one duplicate visible.  It therefore requires compatible
artist sets, version signatures and known durations close to each other before
allowing a one-character (or, for long titles, two-character) title difference.
"""
from __future__ import annotations

import math
import re
import unicodedata
from functools import lru_cache
from typing import NamedTuple, Sequence


# High-frequency traditional characters in song titles and artist names.  This
# is intentionally small (stdlib only); it covers common metadata variants
# without pulling a large conversion dependency into the proxy image.
_T2S = str.maketrans(dict(pair for pair in """
與与 聽听 愛爱 熱热 國国 樂乐 靜静 無无 風风 雲云 夢梦 淚泪 說说 話话 語语
詩诗 詞词 響响 遠远 離离 別别 歎叹 嘆叹 傷伤 戀恋 檢检 驗验 過过 來来 時时
間间 燈灯 開开 關关 門门 問问 題题 學学 習习 電电 腦脑 車车 馬马 鳥鸟 魚鱼
龍龙 飛飞 樹树 葉叶 紅红 藍蓝 綠绿 黃黄 舊旧 書书 畫画 寫写 讀读 聲声 調调
節节 搖摇 滾滚 彈弹 牆墙 橋桥 樓楼 簾帘 執执 著着 溫温 涼凉 凍冻 陽阳 陰阴
霧雾 樣样 謝谢 請请 讓让 給给 帶带 進进 轉转 變变 發发 現现 實实 對对 錯错
輕轻 長长 記记 憶忆 濃浓 獨独 經经 們们 誰谁 麼么 這这 個个 點点 種种 條条
隻只 雙双 張张 聖圣 誕诞 見见 覺觉 寶宝 貝贝 倫伦 邊边 裡里 褲裤 銀银 臺台
灣湾 戲戏 粵粤 後后 髮发 歸归 還还 於于 會会 內内 網网 劇剧 動动 遊游 隊队
專专 輯辑 錄录 製制 優优 選选 單单 週周 歲岁 紀纪 億亿 萬万 場场 滅灭
純纯 題题 標标 準准 損损 綜综 藝艺
劉刘 華华 陳陈 鄧邓 許许 吳吴 楊杨 鄭郑 趙赵 羅罗 孫孙 韓韩 馮冯 蕭萧
蔣蒋 蘇苏 呂吕 盧卢 鍾钟 譚谭 陸陆 賈贾 韋韦 鄒邹 閻阎 閔闵 龔龚 龐庞
賀贺 賴赖 視视 廣广 東东 媽妈 嗎吗 為为 從从 沒没 將将 氣气 壞坏 醜丑
鹹咸 講讲 願愿 貓猫 雞鸡 鴨鸭 豬猪 蟲虫 鈴铃 說说 還还 這这 麼么 們们
愛爱 夢梦 聲声 樂乐 風风 雲云 淚泪 戀恋 歲岁 願愿 飛飞 開开 謝谢 樹树
葉叶 間间 邊边 裡里 長长 舊旧 對对 錯错 記记 憶忆 聽听 見见 問问 題题
純纯 現现 場场 會会 國国 與与 為为 時时 來来 過过 後后 歸归 親亲 愛爱
電电 視视 劇剧 動动 網网 戲戏 遊游 節节 調调 變变 轉转 換换 錄录 製制
優优 選选 單单 專专 輯辑 線线 纜缆 鐘钟 鍾钟 時时 針针 錢钱 銀银 鐵铁
鋼钢 塵尘 愛爱 憐怜 緣缘 夢梦 鄉乡 異异 離离 亂乱 靜静 煩烦 惱恼 傷伤
猶犹 顧顾 慮虑 獨独 雙双 隻只 對对 稱称 親亲 熱热 鬧闹 關关
歎叹 歡欢 樂乐 興兴 奮奋 鬥斗 驕骄 謙谦 虛虚 偽伪 誠诚 實实
""".split() if len(pair) == 2))

_DURATION_TOLERANCE_S = 2.0
_MAX_TITLE_EDITS = 2

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_BRACKET_RE = re.compile(r"[\(（\[【〈<]\s*([^\(\)（）\[\]【】〈〉<>]*?)\s*[\)）\]】〉>]")
_DASH_RE = re.compile(r"[-–—]")
# feat./ft. is also a version separator: a feature credit can identify a
# different recording even when the main artist and duration happen to match.
_VERSION_HINT_RE = re.compile(
    r"live|现场|演唱會|演唱会|巡演|音乐会|remix|混音|dj|伴奏|纯音乐|純音樂|"
    r"instrumental|karaoke|卡拉\s*ok|ktv|acoustic|不插电|清唱|翻唱|cover|"
    r"demo|slowed|sped\s*up|加速|降速|变速|remaster|重制|純享|纯享|片段|"
    r"铃声|鈴聲|ringtone|"
    r"剪辑|钢琴|吉他|八音盒|女声|男声|童声|戏腔|粤语|国语|英语|藏语|"
    r"民谣|慢摇|电音|舞曲|disco|feat\.?|ft\.?|featuring|with|版",
    re.IGNORECASE,
)
_CONTEXT_ANNOTATION_RE = re.compile(
    r"电影|電視|电视|网剧|動畫|动画|动漫|游戏|遊戲|主题曲|主題曲|片头|片尾|"
    r"插曲|推广曲|宣傳曲|宣传曲|原声|原聲|ost|纪录片|紀錄片|综艺|綜藝|晚会|"
    r"舞台|春晚|致敬|配乐|配樂",
    re.IGNORECASE,
)
_ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:/|／|,|，|、|;|；|&|＆|\||\+|×|\s+x\s+|\s+and\s+|"
    r"\s+(?:feat\.?|ft\.?|featuring|with)\s+)\s*",
    re.IGNORECASE,
)
_NEUTRAL_VERSION_TOKENS = frozenset({
    "", "0", "none", "null", "original", "原版", "原曲", "studio",
    "录音室版", "錄音室版", "标准版", "標準版", "官方版", "完整版",
    "高清", "高音质", "无损", "無損",
})
_VERSION_SYNONYMS = {
    "live": "live", "live版": "live", "现场": "live", "现场版": "live",
    "演唱会": "live", "演唱会版": "live", "現場": "live", "現場版": "live",
    "演唱會": "live", "演唱會版": "live",
    "remix": "remix", "remix版": "remix", "混音": "remix", "混音版": "remix",
    "instrumental": "instrumental", "instrumental版": "instrumental",
    "伴奏": "instrumental", "伴奏版": "instrumental",
    "纯音乐": "instrumental", "纯音乐版": "instrumental",
    "純音樂": "instrumental", "純音樂版": "instrumental",
    "acoustic": "acoustic", "acoustic版": "acoustic",
    "unplugged": "acoustic", "不插电": "acoustic", "不插电版": "acoustic",
    "cover": "cover", "cover版": "cover", "翻唱": "cover", "翻唱版": "cover",
}


class TrackIdentity(NamedTuple):
    title: str
    artists: frozenset[str]
    versions: frozenset[str]
    album: str
    duration_s: float


def _fold(value: object) -> str:
    s = unicodedata.normalize("NFKC", str(value or "")).translate(_T2S).casefold()
    return _ZERO_WIDTH_RE.sub("", s)


@lru_cache(maxsize=16384)
def _compact(value: object) -> str:
    """Drop punctuation/whitespace and unify width, case and common Traditional glyphs."""
    return re.sub(r"[\W_]+", "", _fold(value), flags=re.UNICODE)


def _title_text(item: dict) -> str:
    for key in ("title", "name", "song_name"):
        value = item.get(key)
        if value:
            return str(value)
    return ""


def _artist_texts(item: dict) -> list[str]:
    values: list[str] = []
    for key in ("artist", "singer", "singers", "artists"):
        value = item.get(key)
        if isinstance(value, dict):
            value = [value]
        if isinstance(value, (list, tuple)):
            for entry in value:
                if isinstance(entry, dict):
                    name = entry.get("name")
                else:
                    name = entry
                if name:
                    values.append(str(name))
        elif value:
            values.append(str(value))
    return values


def _strip_artist_alias(text: str) -> str:
    """Remove alias brackets but keep a featured artist written as ``(feat. B)``."""
    def repl(match: re.Match) -> str:
        content = match.group(1)
        if re.search(r"(?:feat\.?|ft\.?|featuring|with)\b", _fold(content), re.IGNORECASE):
            return " " + content + " "
        return " "

    return _BRACKET_RE.sub(repl, text)


def _artist_keys(item: dict) -> frozenset[str]:
    keys: set[str] = set()
    for text in _artist_texts(item):
        cleaned = _strip_artist_alias(_fold(text))
        # A semicolon/comma joined list can arrive inside one artist string.
        for part in _ARTIST_SPLIT_RE.split(cleaned):
            key = _compact(part)
            if key:
                keys.add(key)
    return frozenset(keys)


def _release_year_title_artist(title_raw: str, artists: frozenset[str]) -> str:
    """Strip a leading ``Artist - Title`` prefix when it names this item's artist."""
    if not artists:
        return title_raw
    for match in _DASH_RE.finditer(title_raw):
        left = _compact(title_raw[:match.start()])
        right = title_raw[match.end():].strip()
        if not left or not right:
            continue
        if left in artists or (len(artists) > 1 and left == "".join(sorted(artists))):
            return right
        break
    return title_raw


def _marker_token(content: str) -> str | None:
    token = _compact(content)
    if not token or token in _NEUTRAL_VERSION_TOKENS:
        return None
    if _VERSION_HINT_RE.search(token):
        return _VERSION_SYNONYMS.get(token, token)
    if _CONTEXT_ANNOTATION_RE.search(token):
        # "(电影《…》主题曲)" is a release note, not a different recording.
        return None
    # Unknown bracket annotations are kept distinct instead of guessed away.
    return token


def _extract_markers(text: str) -> tuple[str, list[str]]:
    tokens: list[str] = []

    def repl(match: re.Match) -> str:
        token = _marker_token(match.group(1))
        if token:
            tokens.append(token)
        return " "

    return _BRACKET_RE.sub(repl, text), tokens


def _explicit_version(item: dict) -> list[str]:
    token = _compact(item.get("version"))
    if token in _NEUTRAL_VERSION_TOKENS:
        return []
    return [_VERSION_SYNONYMS.get(token, token)]


def _duration_seconds(item: dict) -> float:
    """Return duration in seconds.  Official entries use ms in ``duration``.

    Prefer explicitly named unit fields.  A bare ``duration`` is treated as
    milliseconds when > 1000, matching the proxy's official upstream and the
    bridge's own identity normalization.
    """
    def number(value: object) -> float:
        try:
            result = float(value)
            return result if math.isfinite(result) and result > 0 else 0.0
        except (TypeError, ValueError):
            return 0.0

    for key in ("duration_s", "duration_sec", "durationSec", "durationSeconds"):
        value = number(item.get(key))
        if value:
            return value
    for key in ("duration_ms", "durationMs", "durationMS"):
        value = number(item.get(key))
        if value:
            return value / 1000.0
    for key in ("duration", "dt", "interval"):
        value = number(item.get(key))
        if value:
            return value / 1000.0 if value > 1000.0 else value
    return 0.0


def _album_text(item: dict) -> str:
    value = item.get("album")
    if not value:
        value = item.get("albumName") or item.get("album_name") or ""
    if isinstance(value, dict):
        value = value.get("name") or ""
    return _compact(value)


def track_identity(item: dict) -> TrackIdentity:
    artists = _artist_keys(item)
    title_raw = _fold(_title_text(item)).strip()
    title_raw = _release_year_title_artist(title_raw, artists)
    tokens = _explicit_version(item)

    # Version suffix outside brackets: "Song - Live", "Song - DJ版".
    for match in _DASH_RE.finditer(title_raw):
        left = title_raw[:match.start()].strip()
        right = title_raw[match.end():].strip()
        if not left or not right:
            continue
        right_rest, right_tokens = _extract_markers(right)
        right_main = _compact(right_rest)
        if not right_tokens and not _VERSION_HINT_RE.search(right_main):
            continue
        title_raw = left
        tokens.extend(right_tokens)
        if right_main and right_main not in _NEUTRAL_VERSION_TOKENS:
            tokens.append(_VERSION_SYNONYMS.get(right_main, right_main))
        break

    rest, bracket_tokens = _extract_markers(title_raw)
    tokens.extend(bracket_tokens)
    base = _compact(rest)
    if not base:
        base = _compact(title_raw)

    return TrackIdentity(
        title=base,
        artists=artists,
        versions=frozenset(tokens),
        album=_album_text(item),
        duration_s=_duration_seconds(item),
    )


def _bounded_levenshtein(a: str, b: str, limit: int) -> int:
    """Levenshtein distance, returning limit+1 once the bound is exceeded."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > limit:
        return limit + 1
    # Make sure the row uses the shorter string.
    if la > lb:
        a, b = b, a
        la, lb = lb, la
    prev = list(range(la + 1))
    for i, cb in enumerate(b, 1):
        cur = [i] + [0] * la
        row_min = i
        for j, ca in enumerate(a, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            if cur[j] < row_min:
                row_min = cur[j]
        if row_min > limit:
            return limit + 1
        prev = cur
    return prev[la]


def _fuzzy_titles_match(a: str, b: str) -> bool:
    if not a or not b or a == b:
        return False
    max_len = max(len(a), len(b))
    if min(len(a), len(b)) < 4 or max_len < 5:
        return False
    # Different catalogue numbers / sequel numbers are different recordings.
    if re.findall(r"\d+", a) != re.findall(r"\d+", b):
        return False
    allowed = 1 if max_len < 16 else _MAX_TITLE_EDITS
    distance = _bounded_levenshtein(a, b, allowed)
    if distance > allowed:
        return False
    return 1.0 - distance / max_len >= 0.86


def identities_match(left: TrackIdentity, right: TrackIdentity, *,
                     duration_required: bool = True) -> bool:
    if not left.title or not right.title:
        return False
    if not left.artists or not right.artists or left.artists != right.artists:
        return False
    if left.versions != right.versions:
        return False
    both_durations = bool(left.duration_s and right.duration_s)
    if both_durations:
        if abs(left.duration_s - right.duration_s) > _DURATION_TOLERANCE_S:
            return False
    elif duration_required:
        return False
    if left.title == right.title:
        return True
    # A fuzzy title match needs duration evidence on both sides.  Exact title,
    # artist and version still dedupe older local payloads that omit duration.
    return both_durations and _fuzzy_titles_match(left.title, right.title)


def same_track(left: dict, right: dict) -> bool:
    return identities_match(track_identity(left), track_identity(right))


def matches_any_identity(item: dict, identities: Sequence[TrackIdentity], *,
                         duration_required: bool = True) -> bool:
    candidate = track_identity(item)
    return any(identities_match(candidate, known, duration_required=duration_required)
               for known in identities)

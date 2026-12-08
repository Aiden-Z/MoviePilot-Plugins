"""QQ、网易云歌单完整读取、简繁/双语归一化与按专辑聚合同步账本；不依赖 MP 运行环境。"""

import hashlib
import html
import re
import unicodedata
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit, urlunsplit

try:
    from app.foundation.text import convert as _zhconv_convert  # type: ignore
except Exception:  # pragma: no cover - outside MoviePilot runtime
    try:
        from zhconv import convert as _zhconv_convert  # type: ignore
    except Exception:  # pragma: no cover - optional in bare unit-test venv
        _zhconv_convert = None


class PlaylistError(ValueError):
    """歌单不可读或分页不完整，不能把部分结果当作完整快照。"""


MUSIC_SOURCES = ("qqmusic", "netease")
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".flac", ".wav", ".aac", ".ape", ".dsf", ".aiff", ".aif", ".ogg", ".opus", ".wma"}

# Native MoviePilot per-subscription custom_words for common PT music naming styles
# (bracketed Chinese PT tags, Scene FLAC releases, and no-space hyphen releases).
MUSIC_CUSTOM_WORDS = (
    "@global",
    r"^\[([^\[\]]+)\]\[([^\[\]]+)\](?:\[[^\[\]]+\])*?\[((?:19|20)\d{2})\]\[([^\[\]]+)\].*$ => \2 - \1 \3 - \4",
    r"^([^-]+)-([^-]+)-(?:(?:PROPER|REPACK|REMASTERED|LIMITED|DELUXE|WEB|CD|VINYL|2CD|3CD|EP|SINGLE|LP)-)*(FLAC|ALAC|MP3|WAV|APE|DSD)-((?:19|20)\d{2})-[A-Za-z0-9_]+$ => \1 - \2 \4 - \3",
    r"^([^-\s][^-\n]*?)-([^-\s][^-\n]*?)\s+((?:19|20)\d{2})\s+(FLAC|ALAC|MP3|WAV|APE|DSD)\b.*$ => \1 - \2 \3 - \4",
)

# Offline Traditional -> Simplified fallback table when zhconv is unavailable.
_TRAD_TO_SIMP = str.maketrans({
    "倫": "伦", "蕭": "萧", "傑": "杰", "陳": "陈", "張": "张", "劉": "刘", "黃": "黄", "許": "许",
    "鄧": "邓", "華": "华", "愛": "爱", "夢": "梦", "風": "风", "聲": "声", "國": "国", "樂": "乐",
    "臺": "台", "檯": "台", "葉": "叶", "雙": "双", "驚": "惊", "歎": "叹", "嘆": "叹", "號": "号",
    "頭": "头", "裡": "里", "裏": "里", "這": "这", "時": "时", "過": "过", "說": "说", "聽": "听",
    "讓": "让", "飛": "飞", "雲": "云", "後": "后", "歸": "归", "為": "为", "爲": "为", "無": "无",
    "與": "与", "來": "来", "開": "开", "關": "关", "門": "门", "問": "问", "間": "间", "點": "点",
    "邊": "边", "靜": "静", "離": "离", "別": "别", "誰": "谁", "還": "还", "當": "当", "總": "总",
    "會": "会", "對": "对", "樣": "样", "實": "实", "學": "学", "書": "书", "寫": "写", "畫": "画",
    "電": "电", "車": "车", "長": "长", "見": "见", "親": "亲", "覺": "觉", "記": "记", "話": "话",
    "語": "语", "請": "请", "謝": "谢", "錯": "错", "鐵": "铁", "銀": "银", "鐘": "钟", "陰": "阴",
    "陽": "阳", "難": "难", "鳥": "鸟", "魚": "鱼", "鳳": "凤", "鴿": "鸽", "橋": "桥", "淚": "泪",
    "尋": "寻", "馬": "马", "體": "体", "髮": "发", "發": "发", "麼": "么", "嗎": "吗", "妳": "你",
    "願": "愿", "戀": "恋", "憶": "忆", "傷": "伤", "歡": "欢", "歲": "岁", "溫": "温", "滅": "灭",
    "滿": "满", "漢": "汉", "灣": "湾", "燈": "灯", "燒": "烧", "熱": "热", "獨": "独", "現": "现",
    "環": "环", "瘋": "疯", "盡": "尽", "眾": "众", "衆": "众", "禮": "礼", "種": "种", "節": "节",
    "簡": "简", "紅": "红", "約": "约", "純": "纯", "紙": "纸", "細": "细", "組": "组", "終": "终",
    "經": "经", "結": "结", "給": "给", "絕": "绝", "線": "线", "綫": "线", "綠": "绿", "網": "网",
    "羅": "罗", "聖": "圣", "聯": "联", "聰": "聪", "臉": "脸", "舊": "旧", "萬": "万", "藍": "蓝",
    "藥": "药", "蘇": "苏", "處": "处", "裝": "装", "補": "补", "製": "制", "複": "复", "觀": "观",
    "視": "视", "計": "计", "試": "试", "詩": "诗", "該": "该", "詳": "详", "誤": "误", "調": "调",
    "談": "谈", "論": "论", "證": "证", "識": "识", "譯": "译", "議": "议", "護": "护", "讀": "读",
    "變": "变", "貝": "贝", "財": "财", "貴": "贵", "買": "买", "賣": "卖", "費": "费", "資": "资",
    "賞": "赏", "贊": "赞", "贏": "赢", "趕": "赶", "趙": "赵", "跡": "迹", "輪": "轮", "輕": "轻",
    "載": "载", "較": "较", "輩": "辈", "輝": "辉", "輸": "输", "轉": "转", "辭": "辞", "辦": "办",
    "達": "达", "違": "违", "連": "连", "進": "进", "遊": "游", "運": "运", "遠": "远", "適": "适",
    "選": "选", "遺": "遗", "邁": "迈", "鄭": "郑", "鄰": "邻", "醫": "医", "釋": "释", "針": "针",
    "釣": "钓", "鈴": "铃", "銅": "铜", "鎖": "锁", "錦": "锦", "鍵": "键", "鎮": "镇", "鏡": "镜",
    "鑑": "鉴", "閃": "闪", "閉": "闭", "閒": "闲", "悶": "闷", "聞": "闻", "閣": "阁", "閱": "阅",
    "闊": "阔", "闖": "闯", "陸": "陆", "階": "阶", "際": "际", "隨": "随", "險": "险", "隱": "隐",
    "隻": "只", "雜": "杂", "雞": "鸡", "靈": "灵", "韻": "韵", "響": "响", "頁": "页", "頂": "顶",
    "項": "项", "順": "顺", "須": "须", "預": "预", "頑": "顽", "領": "领", "頻": "频", "顆": "颗",
    "題": "题", "額": "额", "顏": "颜", "類": "类", "顧": "顾", "顯": "显", "飄": "飘", "飯": "饭",
    "飲": "饮", "飽": "饱", "飾": "饰", "養": "养", "餘": "余", "館": "馆", "駐": "驻", "駕": "驾",
    "駛": "驶", "驕": "骄", "驗": "验", "驟": "骤", "鬆": "松", "鬧": "闹", "鬱": "郁", "魯": "鲁",
    "鮮": "鲜", "鯨": "鲸", "鳴": "鸣", "鴨": "鸭", "鴻": "鸿", "鵝": "鹅", "鶴": "鹤", "鷹": "鹰",
    "麗": "丽", "麥": "麦", "麵": "面", "齊": "齐", "齒": "齿", "齡": "龄", "龍": "龙", "龐": "庞",
    "龔": "龚", "龜": "龟", "專": "专", "輯": "辑", "啟": "启", "迴": "回", "煙": "烟", "腳": "脚",
    "豔": "艳", "衛": "卫", "衝": "冲", "觸": "触", "謎": "谜", "豐": "丰", "躍": "跃", "軀": "躯",
    "軌": "轨", "軒": "轩", "釀": "酿", "韓": "韩", "牀": "床", "峯": "峰", "巖": "岩",
    "師": "师", "島": "岛", "櫻": "樱", "濱": "滨", "澤": "泽", "僕": "仆", "藝": "艺",
})

_PAREN_SEGMENT_RE = re.compile(r"[\(\[（【]([^()\[\]（）【】]+)[\)\]）】]")
_ARTIST_SPLIT_RE = re.compile(r"\s*(?:/|、|&|,|，|;|；|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bwith\b|×)\s*", re.IGNORECASE)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_ALBUM_PACKAGING_RE = re.compile(
    r"\s*[\[(（【]\s*(?:"
    r"(?:(?:super|standard|special|limited|expanded|collector(?:'s)?|anniversary|bonus\s+track|target|international|japanese|clean|explicit|\d{4}|\d+(?:st|nd|rd|th))\s+)*"
    r"(?:deluxe|explicit|clean|expanded|special|limited|anniversary|standard|remaster(?:ed)?|bonus\s+tracks?)"
    r"(?:\s+(?:edition|version|ver\.?|reissue|release|album|cut|mix))*"
    r"|(?:豪华版|典藏版|纪念版|重制版|周年版|庆功版|数字专辑|珍藏版|特别版|限定版|精装版)"
    r")\s*[\])）】]",
    re.IGNORECASE,
)


def clean_album_title(value: str) -> str:
    """剥离仅表示装帧/发行的后缀（如 Deluxe/Explicit/Remastered/豪华版），保留 Live/Remix 等录音版本边界。"""
    raw = html.unescape(str(value or "")).strip()
    if not raw:
        return ""
    cleaned = raw
    while True:
        updated = _ALBUM_PACKAGING_RE.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or raw


def to_simplified(value: str) -> str:
    """将繁体中文转为简体中文（优先使用 zhconv，离线环境回退内置映射表）。"""
    text = str(value or "")
    if not text:
        return ""
    if _zhconv_convert is not None:
        try:
            text = _zhconv_convert(text, "zh-hans")
        except Exception:
            pass
    return text.translate(_TRAD_TO_SIMP)


def text_key(value: str) -> str:
    """简繁统一 + NFKC 归一化 + 仅保留字母数字用于稳定匹配。"""
    normalized = to_simplified(unicodedata.normalize("NFKC", html.unescape(str(value or "")))).casefold()
    return "".join(c for c in normalized if c.isalnum())


def artist_keys(raw) -> set[str]:
    """提取歌手的所有归一化匹配键：支持简繁统一、括号双语别名、组合拆分与艺名中文段。"""
    if raw is None:
        return set()
    items = raw if isinstance(raw, (list, tuple, set)) else [raw]
    keys: set[str] = set()
    for entry in items:
        name = entry.get("name") if isinstance(entry, dict) else entry
        name_str = html.unescape(str(name or "")).strip()
        if not name_str:
            continue
        full = text_key(name_str)
        if full:
            keys.add(full)
        # Extract parenthetical aliases (e.g. "周杰倫 (Jay Chou)" -> "周杰伦" + "jaychou")
        for inner in _PAREN_SEGMENT_RE.findall(name_str):
            inner_key = text_key(inner)
            if inner_key:
                keys.add(inner_key)
        stripped = _PAREN_SEGMENT_RE.sub(" ", name_str).strip()
        if stripped and stripped != name_str:
            stripped_key = text_key(stripped)
            if stripped_key:
                keys.add(stripped_key)
        # Split multi-artist / band credits (e.g. "伍佰 & China Blue" -> "伍佰", "chinablue")
        for base in (name_str, stripped):
            for part in _ARTIST_SPLIT_RE.split(base):
                part_key = text_key(part)
                if part_key:
                    keys.add(part_key)
                # Handle prefix stage names like "G.E.M.邓紫棋" -> "邓紫棋"
                for cjk in _CJK_RUN_RE.findall(to_simplified(part)):
                    cjk_key = text_key(cjk)
                    if cjk_key:
                        keys.add(cjk_key)
    return keys


def playlist_cover_url(value, source):
    """Accept public music-platform image hosts and serve covers over HTTPS."""
    value = html.unescape(str(value or "")).strip()
    if value.startswith("//"):
        value = "https:" + value
    domains = {"qqmusic": ("y.gtimg.cn", "qpic.y.qq.com", "p.qpic.cn"),
               "netease": ("music.126.net", "music.127.net", "music.163.com")}.get(source, ())
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if (url.scheme not in ("http", "https") or url.username or url.password
                or url.port not in (None, 80, 443)
                or not any(host == domain or host.endswith("." + domain) for domain in domains)):
            return ""
        return urlunsplit(("https", host, url.path, url.query, ""))
    except ValueError:
        return ""


def media_key(source, media_id):
    source = str(source or "qqmusic")
    return str(media_id) if source == "qqmusic" else f"{source}:{media_id}"


def track_key(state, source, media_id):
    key = media_key(source, media_id)
    return state.get("identity_aliases", {}).get(key, key)


def netease_playlist_id(value):
    value = str(value or "").strip()
    if value.isdigit() and 1 <= len(value) <= 20 and int(value) > 0:
        return value
    url = urlsplit(value)
    if url.scheme not in ("https", "http") or url.hostname not in ("music.163.com", "y.music.163.com"):
        raise PlaylistError("请填写网易云音乐歌单链接或数字歌单 ID")
    route = urlsplit(url.fragment) if url.fragment else url
    if not re.search(r"(?:^|/)playlist(?:/|$)", route.path):
        raise PlaylistError("请填写网易云歌单链接，不能使用单曲或专辑链接")
    candidate = (parse_qs(route.query).get("id") or [""])[0]
    if not candidate:
        match = re.search(r"/playlist/(\d+)", route.path)
        candidate = match.group(1) if match else ""
    if not candidate.isdigit() or len(candidate) > 20 or int(candidate) == 0:
        raise PlaylistError("链接中没有可识别的网易云歌单 ID")
    return candidate


def normalize_netease_song(raw, privilege=None):
    sid = str(raw.get("id") or "")
    title = html.unescape(str(raw.get("name") or "")).strip()
    artists = list(dict.fromkeys(html.unescape(str(artist.get("name") or "")).strip()
                                for artist in raw.get("ar", raw.get("artists", [])) or []))
    artists = [artist for artist in artists if artist]
    if not sid.isdigit() or sid == "0" or not title or not artists:
        raise PlaylistError("网易云未提供完整的歌曲 ID、歌名或歌手")
    album = raw.get("al", raw.get("album", {})) or {}
    published = album.get("publishTime") or raw.get("publishTime") or 0
    date = datetime.fromtimestamp(published / 1000, timezone.utc).strftime("%Y-%m-%d") if published > 0 else ""
    cover = str(album.get("picUrl") or "")
    cover_url = urlsplit(cover)
    if cover_url.scheme not in ("https", "http") or not (cover_url.hostname or "").endswith((".music.126.net", ".music.127.net", ".music.163.com")):
        cover = ""
    elif cover_url.scheme == "http":
        cover = "https:" + cover[5:]
    priv = privilege if privilege is not None else raw.get("privilege")
    st_val = 0
    if isinstance(priv, dict) and priv.get("st") is not None:
        try:
            st_val = int(priv.get("st", 0))
        except (TypeError, ValueError):
            st_val = 0
    copyright_unavailable = bool(raw.get("noCopyrightRcmd") or st_val < 0)
    return {"mid": media_key("netease", sid), "id": int(sid), "source": "netease", "source_id": sid,
            "title": title, "artists": artists, "album": html.unescape(str(album.get("name") or "")),
            "album_mid": media_key("netease", album["id"]) if album.get("id") else "",
            "duration": int(raw.get("dt", raw.get("duration", 0)) or 0) // 1000,
            "year": int(date[:4]) if date else None, "release_date": date,
            "track_number": int(raw.get("no") or raw.get("position") or 0) or None, "cover_url": cover,
            "copyright_unavailable": copyright_unavailable}


def fetch_netease_playlist(request, pid, batch_size=200):
    """Validate complete membership first, then fill omitted metadata in bounded batches."""
    response = request("/playlist/detail", {"id": str(pid)})
    if response.get("code") != 200:
        raise PlaylistError("网易云歌单不可访问，可能需要登录或已设为私密；保留上次完整结果")
    playlist = response.get("playlist") or response.get("result")
    if not isinstance(playlist, dict) or "trackCount" not in playlist:
        raise PlaylistError("网易云歌单缺少完整曲目数")
    expected = int(playlist["trackCount"])
    if not 0 <= expected <= 10000:
        raise PlaylistError("网易云歌单大小超出支持范围")
    raw_tracks = playlist.get("tracks") or []
    ids = [str(item.get("id") or "") for item in (playlist.get("trackIds") or raw_tracks)]
    if len(ids) != expected or len(set(ids)) != len(ids) or any(not sid.isdigit() or sid == "0" for sid in ids):
        raise PlaylistError(f"网易云歌单清单不完整：读取 {len(ids)}/{expected} 首，保留上次完整快照")
    privileges_by_id = {}

    def record_privileges(rows):
        for entry in rows or []:
            if isinstance(entry, dict) and entry.get("id") is not None:
                privileges_by_id[str(entry["id"])] = entry

    record_privileges(response.get("privileges"))
    record_privileges(playlist.get("privileges"))
    wanted_ids = set(ids)
    by_id = {str(song.get("id")): song for song in raw_tracks if str(song.get("id")) in wanted_ids}
    missing = [sid for sid in ids if sid not in by_id]
    for start in range(0, len(missing), batch_size):
        batch = missing[start:start + batch_size]
        detail = request("/song/detail", {"ids": ",".join(batch)})
        if detail.get("code") != 200 or not isinstance(detail.get("songs"), list):
            raise PlaylistError("网易云歌曲详情未完整返回，保留上次完整快照")
        by_id.update({str(song.get("id")): song for song in detail["songs"] if str(song.get("id")) in batch})
        record_privileges(detail.get("privileges"))
    songs, unavailable = [], []
    for sid in ids:
        try:
            songs.append(normalize_netease_song(by_id.get(sid, {}), privilege=privileges_by_id.get(sid)))
        except (PlaylistError, TypeError, ValueError, OverflowError):
            unavailable.append({"songid": sid, "reason": "网易云暂未提供可用歌曲信息"})
    return {"id": media_key("netease", pid), "title": html.unescape(str(playlist.get("name") or "网易云歌单")),
            "cover_url": playlist_cover_url(playlist.get("coverImgUrl"), "netease"),
            "source": "netease", "total": expected, "songs": songs, "unavailable": unavailable,
            "member_ids": [media_key("netease", sid) for sid in ids]}


def playlist_id(value: str) -> str:
    value = str(value or "").strip()
    if value.isdigit() and 1 <= len(value) <= 20:
        return value
    url = urlsplit(value)
    if url.scheme not in ("https", "http") or not (
        url.hostname == "qq.com" or (url.hostname or "").endswith(".qq.com")
    ):
        raise PlaylistError("请填写 QQ 音乐歌单链接或数字歌单 ID")
    query = parse_qs(url.query)
    candidate = (query.get("id") or query.get("disstid") or [""])[0]
    if not candidate:
        match = re.search(r"/playlist/(\d+)", url.path)
        candidate = match.group(1) if match else ""
    if not candidate.isdigit() or len(candidate) > 20:
        raise PlaylistError("链接中没有可识别的歌单 ID")
    return candidate


def playlist_ids(values, resolve=playlist_id) -> list[str]:
    """配置一行一个链接或 ID，按真实歌单身份去重。"""
    lines = values.splitlines() if isinstance(values, str) else list(values or [])
    result = []
    for number, line in enumerate(lines, 1):
        line = str(line).strip()
        if not line:
            continue
        try:
            pid = resolve(line)
        except PlaylistError as error:
            raise PlaylistError(f"第 {number} 行：{error}") from error
        if pid not in result:
            result.append(pid)
    if not result:
        raise PlaylistError("请至少填写一个歌单链接或 ID")
    return result


def normalize_song(raw: dict) -> dict:
    mid = str(raw.get("mid") or raw.get("songmid") or "")
    title = html.unescape(str(raw.get("name") or raw.get("title") or raw.get("songname") or "")).strip()
    singers = raw.get("singer") or []
    artists = [html.unescape(str(s.get("name") or "")).strip() for s in singers]
    artists = list(dict.fromkeys(a for a in artists if a))
    if not re.fullmatch(r"[A-Za-z0-9]{5,40}", mid) or not title or not artists:
        raise PlaylistError("QQ 返回了缺少歌曲 ID、标题或歌手的条目")
    album = raw.get("album") or {}
    date = str(raw.get("time_public") or "")
    return {
        "mid": mid,
        "id": raw.get("id") or raw.get("songid"),
        "title": title,
        "artists": artists,
        "album": html.unescape(str(album.get("name") or album.get("title") or raw.get("albumname") or "")),
        "album_mid": str(album.get("mid") or raw.get("albummid") or ""),
        "duration": int(raw.get("interval") or 0),
        "year": int(date[:4]) if date[:4].isdigit() else None,
        "release_date": date,
        "track_number": int(raw.get("index_album") or 0) or None,
        "copyright_unavailable": bool(raw.get("copyright_unavailable")),
    }


def fetch_playlist(request_page, pid: str, page_size: int = 1000, fetch_filtered=None) -> dict:
    """按总数与 hasmore 双重校验分页，拒绝截断、重复页和错误响应。"""
    songs = []
    title, cover_url = "", ""
    expected = None
    signatures = set()
    unavailable = {}
    offset = 0
    while offset < 10000:
        envelope = request_page(pid, offset, page_size)
        response = envelope.get("req_0") or {}
        if envelope.get("code") != 0 or response.get("code") != 0:
            raise PlaylistError("QQ 歌单接口请求失败，请稍后重试")
        data = response.get("data")
        if not isinstance(data, dict) or "total_song_num" not in data:
            raise PlaylistError("QQ 歌单接口缺少总曲目数")
        total = int(data["total_song_num"])
        if not 0 <= total <= 10000:
            raise PlaylistError("歌单大小超出支持范围")
        if expected is not None and total != expected:
            raise PlaylistError("读取过程中歌单发生变化，下次重新获取完整快照")
        expected = total
        for item in data.get("filtered_song") or []:
            unavailable[str(item.get("songid"))] = item
        info = data.get("dirinfo") or {}
        title = html.unescape(str(info.get("title") or title))
        cover_url = (playlist_cover_url(info.get("picurl"), "qqmusic")
                     or playlist_cover_url(info.get("picurl2"), "qqmusic") or cover_url)
        raw_songs = data.get("songlist")
        if not isinstance(raw_songs, list):
            raise PlaylistError("QQ 歌单曲目列表格式异常")
        page = [normalize_song(s) for s in raw_songs]
        signature = tuple(s["mid"] for s in page)
        if page and signature in signatures:
            raise PlaylistError("QQ 接口重复返回同一页，已保留上一次完整快照")
        signatures.add(signature)
        songs.extend(page)
        offset += len(page)
        if offset >= total and not data.get("hasmore"):
            break
        if not page or not data.get("hasmore"):
            raise PlaylistError(f"歌单分页不完整：只读到 {offset}/{total} 首")
    else:
        raise PlaylistError("歌单分页超过上限")
    if len(songs) != expected:
        raise PlaylistError("歌单曲目数与接口声明不一致")
    unique = {song["mid"]: song for song in songs}
    if unavailable and fetch_filtered:
        for raw in fetch_filtered(list(unavailable.values())):
            try:
                song = normalize_song(raw)
            except PlaylistError:
                continue
            if str(song["id"]) in unavailable:
                song["copyright_unavailable"] = True
                unique[song["mid"]] = song
                unavailable.pop(str(song["id"]))
    return {"id": pid, "title": title, "cover_url": cover_url, "total": len(unique), "songs": list(unique.values()),
            "unavailable": list(unavailable.values())}


def merge_snapshot(previous: dict | None, snapshot: dict, now: float) -> dict:
    """兼容旧单歌单调用，账本自动迁移且保留成功记录。"""
    pid = snapshot["id"]
    return merge_playlists(previous, {pid: snapshot}, {}, [pid], now)


def merge_playlists(previous, snapshots, errors, configured, now):
    """各歌单独立快照，合并成员关系；失败保留该歌单上次完整结果，保护已入库/下架记录。"""
    state = previous or {"version": 2, "tracks": {}}
    tracks = state.setdefault("tracks", {})
    aliases = state.setdefault("identity_aliases", {})

    def fingerprint(song):
        if not song.get("album") or not song.get("duration"):
            return None
        return (text_key(song["title"]), tuple(sorted(text_key(artist) for artist in song["artists"])), text_key(song["album"]))

    recordings = {}
    for mid, item in tracks.items():
        fp = fingerprint(item["song"])
        if fp:
            recordings.setdefault(fp, []).append(mid)
    if "playlists" not in state:
        old = state.get("playlist", {})
        state["playlists"] = {}
        if old.get("id"):
            state["playlists"][old["id"]] = {
                **old, "mids": [mid for mid, item in tracks.items() if item.get("present")],
                "last_fetch": state.get("last_fetch"), "last_error": "",
            }
    playlists = state["playlists"]
    for pid, entry in playlists.items():
        entry["enabled"] = pid in configured
        if entry["enabled"]:
            entry.pop("disabled_since", None)
        else:
            entry.setdefault("disabled_since", now)
    for pid in configured:
        platform = "netease" if pid.startswith("netease:") else "qqmusic"
        entry = playlists.setdefault(pid, {"id": pid, "title": f"{'网易云' if platform == 'netease' else 'QQ'} 歌单 {pid.split(':')[-1]}", "total": 0, "mids": []})
        entry["source"] = platform
        entry.update(enabled=True, last_attempt=now)
        entry.pop("disabled_since", None)
        if pid in snapshots:
            snapshot = snapshots[pid]
            for song in snapshot["songs"]:
                raw_mid = song["mid"]
                mid = aliases.get(raw_mid, raw_mid)
                fp = fingerprint(song)
                if mid not in tracks and fp:
                    candidates = [key for key in recordings.get(fp, [])
                                  if tracks[key]["song"].get("source", "qqmusic") != song.get("source", "qqmusic")
                                  and fingerprint(tracks[key]["song"]) == fp
                                  and abs(tracks[key]["song"]["duration"] - song["duration"]) <= 2
                                  and (not tracks[key]["song"].get("year") or not song.get("year")
                                       or tracks[key]["song"]["year"] == song["year"])]
                    if len(candidates) == 1:
                        mid = candidates[0]
                        aliases[raw_mid] = mid
                item = tracks.setdefault(mid, {"status": "pending", "attempts": 0, "first_seen": now})
                if raw_mid == mid:
                    item["song"] = song
                item["last_seen"] = now
                item["ever_in_playlist"] = True
                if fp and mid not in recordings.setdefault(fp, []):
                    recordings[fp].append(mid)
            entry.update({k: snapshot[k] for k in ("id", "title", "total")})
            if "cover_url" in snapshot:
                entry["cover_url"] = playlist_cover_url(snapshot["cover_url"], platform)
            members = snapshot.get("member_ids", [song["mid"] for song in snapshot["songs"]])
            entry.update(mids=list(dict.fromkeys(aliases.get(mid, mid) for mid in members if aliases.get(mid, mid) in tracks)),
                         unavailable=snapshot.get("unavailable", []), last_fetch=now, last_error="")
        elif pid in errors:
            entry["last_error"] = errors[pid]
    for item in tracks.values():
        item["playlist_ids"] = []
        item.setdefault("ever_in_playlist", True)
    for pid in configured:
        for mid in playlists[pid]["mids"]:
            if mid in tracks:
                tracks[mid]["playlist_ids"].append(pid)
    for item in tracks.values():
        item["present"] = bool(item["playlist_ids"])
        if item["present"]:
            item.pop("inactive_since", None)
        else:
            item.setdefault("inactive_since", now)
    unavailable = [item for pid in configured for item in playlists[pid].get("unavailable", [])]
    state["playlist"] = {
        "id": configured[0] if len(configured) == 1 else "",
        "title": playlists[configured[0]]["title"] if len(configured) == 1 else f"{len(configured)} 个歌单",
        "total": sum(item["present"] for item in tracks.values()), "unavailable": unavailable,
    }
    if snapshots:
        state["last_fetch"] = now
    state["last_error"] = "；".join(f"{pid}：{error}" for pid, error in errors.items())
    state["version"] = 3
    return state


def canonical_album_key(song: dict) -> str:
    """按简繁归一化的 (主歌手, 专辑名) 生成跨平台稳定专辑键；无专辑名时回退歌名。"""
    artists = song.get("artists") or []
    primary_artist = str(artists[0] if artists else "").strip()
    album_name = str(song.get("album") or "").strip() or str(song.get("title") or "").strip()
    return f"{text_key(primary_artist)}::{text_key(album_name)}"


def _album_media_identity(song: dict, group_key: str) -> tuple[str, str]:
    source = str(song.get("source") or ("netease" if str(song.get("mid") or "").startswith("netease:") else "qqmusic"))
    raw_album_mid = str(song.get("album_mid") or "").strip()
    if raw_album_mid.startswith(f"{source}:"):
        raw_album_mid = raw_album_mid.split(":", 1)[1]
    elif ":" in raw_album_mid:
        raw_album_mid = raw_album_mid.split(":", 1)[1]
    if raw_album_mid:
        return source, f"album:{raw_album_mid}"
    digest = hashlib.sha1(group_key.encode("utf-8")).hexdigest()[:16]
    return source, f"album:k_{digest}"


def aggregate_albums(state: dict, now: float) -> dict:
    """将当前歌单中的曲目按 (主歌手, 专辑) 聚合为原生整专订阅目标，并同步专辑/曲目状态。"""
    tracks = state.get("tracks") or {}
    albums = state.setdefault("albums", {})
    groups: dict[str, list[tuple[str, dict]]] = {}

    for mid, item in tracks.items():
        if not isinstance(item, dict) or not item.get("present"):
            continue
        song = item.get("song") or {}
        if not song.get("title"):
            continue
        gkey = canonical_album_key(song)
        groups.setdefault(gkey, []).append((mid, item))

    for gkey, members in groups.items():
        existing = albums.get(gkey)
        # Prefer a member with album_mid and year for best metadata.
        best_mid, best_item = max(
            members,
            key=lambda pair: (
                bool((pair[1].get("song") or {}).get("album")),
                bool((pair[1].get("song") or {}).get("album_mid")),
                bool((pair[1].get("song") or {}).get("year")),
                float(pair[1].get("first_seen") or 0),
            ),
        )
        song = best_item["song"]
        album_title = str(song.get("album") or "").strip() or str(song.get("title") or "").strip()
        artists_list: list[str] = []
        for _, m_item in members:
            for a in (m_item.get("song") or {}).get("artists") or []:
                if a and a not in artists_list:
                    artists_list.append(a)
        primary_artist = str(((song.get("artists") or [""])[0]) or (artists_list[0] if artists_list else "")).strip()
        year = next((m_item["song"].get("year") for _, m_item in members if (m_item.get("song") or {}).get("year")), None)
        cover_url = next((m_item["song"].get("cover_url") for _, m_item in members if (m_item.get("song") or {}).get("cover_url")), "")
        track_mids = [m for m, _ in members]
        first_seen = max(float(m_item.get("first_seen") or now) for _, m_item in members)

        if existing is None:
            source, media_id = _album_media_identity(song, gkey)
            existing = {
                "key": gkey,
                "media_source": source,
                "media_id": media_id,
                "album": album_title,
                "artist": primary_artist,
                "artists": artists_list or ([primary_artist] if primary_artist else []),
                "year": year,
                "cover_url": cover_url,
                "track_mids": track_mids,
                "present": True,
                "first_seen": first_seen,
                "status": "pending",
                "attempts": 0,
                "subscription_id": None,
                "error": "",
            }
            albums[gkey] = existing
        else:
            existing["album"] = album_title
            existing["artist"] = primary_artist
            existing["artists"] = artists_list or existing.get("artists") or []
            if year and not existing.get("year"):
                existing["year"] = year
            if cover_url and not existing.get("cover_url"):
                existing["cover_url"] = cover_url
            existing["track_mids"] = track_mids
            existing["present"] = True
            existing["first_seen"] = first_seen

        # All playlist tracks in this album are already in Feiniu Music / library -> album complete!
        # If an active MP subscription_id is still attached, leave status='subscribed' so Stage 3
        # (retire_unfound_albums) deletes the native MP subscription and marks it completed cleanly.
        missing_mids = [m for m in track_mids if tracks[m].get("status") != "library"]
        if not missing_mids:
            if not (existing.get("status") == "subscribed" and existing.get("subscription_id")):
                existing["status"] = "library"
                existing["error"] = ""
                existing["search_pending"] = False
        elif existing.get("status") == "library":
            # A new playlist track from this album was added later and is not in library yet.
            existing["status"] = "pending"
            existing["subscription_id"] = None

        # Mirror album status onto non-library playlist tracks for unified UI projection.
        alb_status = existing.get("status") or "pending"
        alb_sid = existing.get("subscription_id")
        for m in track_mids:
            t_item = tracks[m]
            t_item["album_key"] = gkey
            if t_item.get("status") == "library":
                continue
            if alb_status in ("pending", "subscribed", "not_found", "failed"):
                t_item["status"] = alb_status
                t_item["subscription_id"] = alb_sid if alb_status == "subscribed" else None
                if alb_status == "not_found" and existing.get("not_found_at"):
                    t_item["not_found_at"] = existing["not_found_at"]
                if alb_status == "failed":
                    t_item["error"] = existing.get("error", "")
                elif alb_status in ("pending", "subscribed", "not_found"):
                    t_item["error"] = ""

    for gkey, alb in albums.items():
        if gkey not in groups:
            alb["present"] = False

    return albums


def process_pending_albums(
    state: dict,
    *,
    now: float,
    limit: int,
    existing_albums: dict,
    subscribe_album,
    save,
    stopped=lambda: False,
    workers: int = 1,
) -> int:
    """按「缺失歌单曲目最多优先」创建原生 MoviePilot 整专订阅，受 limit 预算控制。"""
    tracks = state.get("tracks") or {}
    albums = state.get("albums") or {}
    created = 0
    attempted = 0

    def missing_count(alb):
        return sum(1 for m in alb.get("track_mids", []) if m in tracks and tracks[m].get("present") and tracks[m].get("status") != "library")

    ordered = sorted(
        albums.items(),
        key=lambda pair: (missing_count(pair[1]), float(pair[1].get("first_seen") or 0)),
        reverse=True,
    )

    def _sync_track_status(alb):
        st = alb.get("status") or "pending"
        sid = alb.get("subscription_id")
        for m in alb.get("track_mids", []):
            t_item = tracks.get(m)
            if not t_item or not t_item.get("present") or t_item.get("status") == "library":
                continue
            t_item["status"] = st
            t_item["subscription_id"] = sid if st == "subscribed" else None
            t_item["error"] = alb.get("error", "") if st == "failed" else ""

    def candidates():
        nonlocal attempted
        for gkey, alb in ordered:
            if stopped() or (limit and attempted >= limit):
                break
            if not alb.get("present") or alb.get("status") in ("library", "subscribed", "not_found"):
                continue
            if float(alb.get("retry_at") or 0) > now:
                continue
            if missing_count(alb) <= 0:
                alb["status"] = "library"
                alb["error"] = ""
                save(state)
                continue
            ident = media_key(alb.get("media_source"), alb.get("media_id"))
            if ident in existing_albums:
                alb.update(
                    status="subscribed",
                    subscription_id=existing_albums[ident],
                    error="",
                    search_pending=True,
                )
                alb.setdefault("synced_at", now)
                _sync_track_status(alb)
                save(state)
                continue
            attempted += 1
            alb["attempts"] = int(alb.get("attempts") or 0) + 1
            yield gkey, alb

    def commit(gkey, alb, result):
        nonlocal created
        try:
            sid, error = result
            if not sid:
                raise RuntimeError(error or "MP 没有返回专辑订阅 ID")
            alb.update(
                status="subscribed",
                subscription_id=sid,
                error="",
                synced_at=now,
                search_pending=True,
            )
            existing_albums[media_key(alb.get("media_source"), alb.get("media_id"))] = sid
            _sync_track_status(alb)
            created += 1
        except Exception as error:
            alb.update(status="failed", error=str(error)[:250], retry_at=now + 3600)
            _sync_track_status(alb)
        save(state)

    def call(alb):
        try:
            return subscribe_album(alb)
        except Exception as error:
            return None, str(error)[:250]

    if workers <= 1:
        for gkey, alb in candidates():
            commit(gkey, alb, call(alb))
    else:
        iterator = iter(candidates())
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fnm-album-sub") as executor:
            pending = {}
            exhausted = False
            while pending or not exhausted:
                while len(pending) < workers and not exhausted:
                    candidate = next(iterator, None)
                    if candidate is None:
                        exhausted = True
                        break
                    gkey, alb = candidate
                    pending[executor.submit(call, alb)] = (gkey, alb)
                if pending:
                    done, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        gkey, alb = pending.pop(future)
                        commit(gkey, alb, future.result())

    state["last_sync"] = now
    save(state)
    return created


def summary(state: dict) -> dict:
    counts = {k: 0 for k in ("pending", "subscribed", "library", "failed", "not_found")}
    fnmusic_synced = 0
    for item in state.get("tracks", {}).values():
        if item.get("present"):
            status = item.get("status") or "pending"
            counts[status] = counts.get(status, 0) + 1
            if item.get("fnmusic_synced"):
                fnmusic_synced += 1
    album_counts = {k: 0 for k in ("total", "pending", "subscribed", "library", "failed", "not_found")}
    for alb in (state.get("albums") or {}).values():
        if alb.get("present"):
            album_counts["total"] += 1
            astatus = alb.get("status") or "pending"
            album_counts[astatus] = album_counts.get(astatus, 0) + 1
    return {
        "playlist": state.get("playlist", {}),
        "playlists": [{k: v for k, v in entry.items() if k != "mids"}
                      for entry in state.get("playlists", {}).values() if entry.get("enabled")],
        "tracked": sum(counts.values()),
        **counts,
        "albums": album_counts,
        "fnmusic_synced": fnmusic_synced,
        "last_fetch": state.get("last_fetch"),
        "last_sync": state.get("last_sync"),
        "last_error": state.get("last_error", ""),
    }

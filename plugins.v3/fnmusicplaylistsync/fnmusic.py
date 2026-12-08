"""飞牛音乐（trim.music /music/api/v1）客户端与只增不减歌单同步；不依赖 MP 运行环境。"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import random
import re
import ssl
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import PurePosixPath
from typing import Any, Callable, Optional
from urllib.parse import urlencode, urlsplit

try:
    from .core import artist_keys, text_key
except ImportError:  # pragma: no cover - standalone module loading fallback
    from core import artist_keys, text_key  # type: ignore


AUTHX_SALT = "NDzZTVxnRKP8Z0jXg1VAMonaG8akvh"
AUTHX_API_KEY = "6D5602D4-A342-4799-A0F0-BB795E7167D0"
API_PREFIX = "/music/api/v1"
DEFAULT_DEVICE_ID = "moviepilot-fnmusicplaylistsync"
DEFAULT_PAGE_SIZE = 200
MAX_ADD_BATCH_SIZE = 50
DEFAULT_SCAN_COOLDOWN_SECONDS = 60.0

_BRACKET_RE = re.compile(r"\s*[\(\（\[\【][^\)\）\]\】]*[\)\）\]\】]")
_ARTIST_SPLIT_RE = re.compile(r"\s*(?:/|／|,|，|、|;|&|\bfeat\.?\b|\bft\.?\b)\s*", re.IGNORECASE)
_SECRET_KV_RE = re.compile(
    r"""(music-token\s*=\s*[^;\s,'"]+|"(?:userToken|password)"\s*:\s*"[^"]*"|password\s*=\s*[^\s,;]+)""",
    re.IGNORECASE,
)


class FnMusicError(RuntimeError):
    """Feiniu Music API, authentication, or transport error with redacted details."""


def normalize_base_url(host: str) -> str:
    """Normalize host into `{origin}/music/api/v1` without duplicating `/music` or `/api/v1`."""
    raw = str(host or "").strip().rstrip("/")
    if not raw:
        raise FnMusicError("Feiniu Music host is required")
    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise FnMusicError("Invalid Feiniu Music host URL")
    path = (parsed.path or "").rstrip("/")
    for suffix in ("/music/api/v1", "/music", "/api/v1"):
        if path.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    return f"{parsed.scheme}://{parsed.netloc}{path}{API_PREFIX}"


def build_authx_header(
    pathname: str,
    *,
    query_items: Optional[list[tuple[str, str]]] = None,
    body_str: str = "",
    method: str = "GET",
    nonce: Optional[str] = None,
    timestamp: Optional[str] = None,
) -> str:
    """Build trim.music v1.1.19 `authx` MD5 request signature header."""
    if method.upper() == "GET":
        sorted_items = sorted((str(k), str(v)) for k, v in (query_items or []))
        data_str = "&".join(f"{k}={v}" for k, v in sorted_items)
    else:
        data_str = body_str
    data_md5 = hashlib.md5(data_str.encode("utf-8")).hexdigest()
    nonce_val = str(nonce if nonce is not None else random.randint(100000, 999999))
    ts_val = str(timestamp if timestamp is not None else int(time.time() * 1000))
    raw = "_".join([AUTHX_SALT, pathname, nonce_val, ts_val, data_md5, AUTHX_API_KEY])
    sign = hashlib.md5(raw.encode("utf-8")).hexdigest()
    return f"nonce={nonce_val}&timestamp={ts_val}&sign={sign}"


def redact_secrets(text: Any, secrets: Optional[list[str]] = None) -> str:
    """Strip any password, SHA-256 hash, or token values from diagnostic strings."""
    rendered = str(text or "")
    for secret in secrets or ():
        if secret:
            rendered = rendered.replace(str(secret), "[REDACTED]")
    rendered = _SECRET_KV_RE.sub("[REDACTED]", rendered)
    return rendered


def _is_private_or_local_host(url: str) -> bool:
    """Return True for bare IP literals (including custom Docker bridge subnets) or local NAS hosts."""
    host = (urlsplit(url).hostname or "").strip().lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(".local"):
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


class _PreserveMethodRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Preserve HTTP method, headers, and body across same-host HTTP->HTTPS redirects (e.g. fnOS 5666->5667)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code in (301, 302, 303, 307, 308):
            orig = urlsplit(req.full_url)
            dest = urlsplit(newurl)
            if code in (307, 308) or (
                orig.scheme == "http"
                and dest.scheme == "https"
                and (orig.hostname or "").lower() == (dest.hostname or "").lower()
            ):
                new_headers = {k: v for k, v in req.header_items() if k.lower() != "host"}
                return urllib.request.Request(
                    newurl,
                    data=req.data,
                    headers=new_headers,
                    method=req.get_method(),
                )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: Optional[bytes],
    timeout: int,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    handlers: list[urllib.request.BaseHandler] = [_PreserveMethodRedirectHandler()]
    if _is_private_or_local_host(url):
        handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(resp.status), dict(resp.headers or {}), resp.read()
    except urllib.error.HTTPError as exc:
        resp_body = b""
        try:
            resp_body = exc.read()
        except OSError:
            resp_body = b""
        return int(exc.code), dict(exc.headers or {}), resp_body


def _unwrap_list_payload(data: Any) -> tuple[list[dict], Optional[int]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)], len(data)
    if isinstance(data, dict):
        rows = data.get("list")
        if rows is None:
            rows = data.get("items")
        if isinstance(rows, list):
            total = data.get("total")
            try:
                total_int = int(total) if total is not None else None
            except (TypeError, ValueError):
                total_int = None
            return [item for item in rows if isinstance(item, dict)], total_int
    return [], None


class FnMusicClient:
    """HTTP client for Feiniu Music (`trim.music` v1.1.19 `/music/api/v1`)."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        *,
        timeout: int = 15,
        transport: Optional[Callable[..., Any]] = None,
        device_id: str = DEFAULT_DEVICE_ID,
        scan_cooldown_seconds: float = DEFAULT_SCAN_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.base_url = normalize_base_url(host)
        self.username = str(username or "").strip()
        self.password = str(password or "")
        self.timeout = int(timeout or 15)
        self.transport = transport or _default_transport
        self.device_id = str(device_id or DEFAULT_DEVICE_ID)
        self.scan_cooldown_seconds = max(0.0, float(scan_cooldown_seconds or 0.0))
        self._clock = clock
        self._password_hash = hashlib.sha256(self.password.encode("utf-8")).hexdigest() if self.password else ""
        self._token: Optional[str] = None
        self._known_tokens: list[str] = []
        self._last_scan_at: Optional[float] = None

    def _redact(self, message: Any) -> str:
        secrets = [self.password, self._password_hash]
        if self._token:
            secrets.append(self._token)
        secrets.extend(self._known_tokens)
        return redact_secrets(message, secrets)

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        data: Any = None,
        with_token: bool = True,
    ) -> tuple[int, dict[str, str], Any]:
        clean_path = "/" + str(path or "").lstrip("/")
        sorted_items = sorted((str(k), str(v)) for k, v in (params or {}).items() if v is not None)
        url = f"{self.base_url}{clean_path}"
        if sorted_items:
            url = f"{url}?{urlencode(sorted_items)}"

        pathname = urlsplit(url).path
        body_str = ""
        body_bytes: Optional[bytes] = None
        if method.upper() != "GET" and data is not None:
            body_str = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
            body_bytes = body_str.encode("utf-8")

        headers: dict[str, str] = {
            "Accept": "application/json",
            "authx": build_authx_header(
                pathname,
                query_items=sorted_items,
                body_str=body_str,
                method=method,
            ),
        }
        if body_bytes is not None:
            headers["Content-Type"] = "application/json"
        if with_token and self._token:
            headers["Cookie"] = f"music-token={self._token}"

        try:
            raw_resp = self.transport(method, url, headers, body_bytes, self.timeout)
        except FnMusicError:
            raise
        except Exception as exc:
            raise FnMusicError(self._redact(f"Feiniu Music request failed ({clean_path}): {exc}")) from exc

        if isinstance(raw_resp, tuple) and len(raw_resp) == 3:
            status, resp_headers, resp_body = raw_resp
        elif isinstance(raw_resp, tuple) and len(raw_resp) == 2:
            status, resp_body = raw_resp
            resp_headers = {}
        elif isinstance(raw_resp, dict):
            status, resp_headers, resp_body = 200, {}, raw_resp
        else:
            raise FnMusicError(f"Invalid transport response for {clean_path}")

        payload: Any = {}
        if isinstance(resp_body, (dict, list)):
            payload = resp_body
        else:
            text_body = resp_body.decode("utf-8", errors="replace") if isinstance(resp_body, (bytes, bytearray)) else str(resp_body or "")
            if text_body.strip():
                try:
                    payload = json.loads(text_body)
                except ValueError as exc:
                    if int(status) >= 400:
                        payload = {"_raw": text_body}
                    else:
                        raise FnMusicError(self._redact(f"Feiniu Music invalid JSON from {clean_path}")) from exc

        return int(status), dict(resp_headers or {}), payload

    def login(self) -> str:
        """Authenticate via `/user/password-login` using SHA-256 of password and cache `userToken`."""
        if not self.username or not self.password:
            raise FnMusicError("Feiniu Music username and password are required")
        status, _, payload = self._send(
            "POST",
            "/user/password-login",
            data={
                "username": self.username,
                "password": self._password_hash,
                "deviceId": self.device_id,
            },
            with_token=False,
        )
        if status >= 400:
            raise FnMusicError(self._redact(f"Feiniu Music login failed with HTTP {status}"))
        if not isinstance(payload, dict):
            raise FnMusicError("Feiniu Music login returned invalid response")
        code = payload.get("code")
        if code is not None and code not in (0, 200):
            msg = payload.get("msg") or payload.get("message") or ""
            raise FnMusicError(self._redact(f"Feiniu Music login failed (code={code}): {msg}"))
        inner = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        token = str((inner or {}).get("userToken") or payload.get("userToken") or "").strip()
        if not token:
            raise FnMusicError("Feiniu Music login did not return userToken")
        self._token = token
        if token not in self._known_tokens:
            self._known_tokens.append(token)
        return token

    def _request(self, method: str, path: str, *, params: Optional[dict[str, Any]] = None, data: Any = None) -> Any:
        if not self._token:
            self.login()

        for attempt in range(2):
            status, _, payload = self._send(method, path, params=params, data=data, with_token=True)
            code = payload.get("code") if isinstance(payload, dict) else None
            token_expired = status == 401 or code in (401, 40100, 40101)
            if token_expired:
                self._token = None
                if attempt == 0:
                    self.login()
                    continue
            if status >= 400:
                msg = payload.get("msg") or payload.get("message") or "" if isinstance(payload, dict) else ""
                detail = f": {msg}" if msg else ""
                raise FnMusicError(self._redact(f"Feiniu Music HTTP {status} on {path}{detail}"))
            if isinstance(payload, dict) and "code" in payload and code not in (0, 200, None):
                msg = payload.get("msg") or payload.get("message") or ""
                raise FnMusicError(self._redact(f"Feiniu Music API error on {path} (code={code}): {msg}"))
            if isinstance(payload, dict) and "data" in payload and "code" in payload:
                return payload["data"]
            return payload

        raise FnMusicError(f"Feiniu Music authentication failed on {path}")

    def scan_all(self, *, force: bool = False) -> bool:
        """Trigger `/shared-library/scan-all` unless debounced within `scan_cooldown_seconds`."""
        now = self._clock()
        if (
            not force
            and self.scan_cooldown_seconds > 0
            and self._last_scan_at is not None
            and (now - self._last_scan_at) < self.scan_cooldown_seconds
        ):
            return False
        self._request("POST", "/shared-library/scan-all", data={})
        self._last_scan_at = now
        return True

    def list_playlists(self) -> list[dict]:
        """List all Feiniu Music playlists."""
        data = self._request("GET", "/playlist/list")
        rows, _ = _unwrap_list_payload(data)
        return rows

    def create_playlist(self, title: str) -> dict:
        """Create a Feiniu Music playlist using `{\"name\": title}`."""
        name = str(title or "").strip()
        if not name:
            raise FnMusicError("Playlist name is required")
        data = self._request("POST", "/playlist/create", data={"name": name})
        if isinstance(data, dict) and data.get("guid"):
            return data
        if isinstance(data, str) and data.strip():
            return {"guid": data.strip(), "name": name}
        raise FnMusicError("Feiniu Music create_playlist did not return playlist guid")

    def _paginate_tracks(self, path: str, *, extra_params: Optional[dict[str, Any]] = None, page_size: int = DEFAULT_PAGE_SIZE) -> list[dict]:
        size = max(1, int(page_size or DEFAULT_PAGE_SIZE))
        collected: list[dict] = []
        seen_guids: set[str] = set()
        page = 1
        while True:
            params = dict(extra_params or {})
            params["page"] = page
            params["size"] = size
            data = self._request("GET", path, params=params)
            rows, total = _unwrap_list_payload(data)
            if not rows:
                break
            new_rows = 0
            for row in rows:
                guid = str(row.get("guid") or "")
                if guid:
                    if guid in seen_guids:
                        continue
                    seen_guids.add(guid)
                collected.append(row)
                new_rows += 1
            if total is not None and len(collected) >= total:
                break
            if (total is None and len(rows) < size) or new_rows == 0:
                break
            page += 1
        return collected

    def list_playlist_tracks(self, playlist_guid: str, *, page_size: int = DEFAULT_PAGE_SIZE) -> list[dict]:
        """List all tracks inside a Feiniu Music playlist (paginated)."""
        guid = str(playlist_guid or "").strip()
        if not guid:
            raise FnMusicError("playlist_guid is required")
        return self._paginate_tracks("/track/playlist-detail/list", extra_params={"playlistGUID": guid}, page_size=page_size)

    def add_tracks_to_playlist(self, playlist_guid: str, track_guids: list[str], *, batch_size: int = MAX_ADD_BATCH_SIZE) -> bool:
        """Add track GUIDs to a playlist in chunks of at most 50 per request."""
        guid = str(playlist_guid or "").strip()
        if not guid:
            raise FnMusicError("playlist_guid is required")
        unique_guids = list(dict.fromkeys(str(g).strip() for g in (track_guids or []) if str(g).strip()))
        if not unique_guids:
            return True
        chunk_size = min(max(1, int(batch_size or MAX_ADD_BATCH_SIZE)), MAX_ADD_BATCH_SIZE)
        for start in range(0, len(unique_guids), chunk_size):
            batch = unique_guids[start : start + chunk_size]
            self._request("POST", "/playlist/add-track", data={"guid": guid, "trackGUIDs": batch})
        return True

    def list_all_tracks(self, *, page_size: int = DEFAULT_PAGE_SIZE) -> list[dict]:
        """List all tracks in the Feiniu Music library (paginated)."""
        return self._paginate_tracks("/track/list", page_size=page_size)

    def search_tracks(self, keyword: str) -> list[dict]:
        """Search Feiniu Music tracks by keyword."""
        query = str(keyword or "").strip()
        if not query:
            return []
        data = self._request("GET", "/search/track", params={"q": query})
        rows, _ = _unwrap_list_payload(data)
        return rows


def _norm_path_parts(path_value: Any) -> list[str]:
    raw = str(path_value or "").strip().replace("\\", "/")
    if not raw:
        return []
    normalized = unicodedata.normalize("NFKC", raw).casefold()
    return [part for part in PurePosixPath(normalized).parts if part not in ("", "/")]


def _track_path(track: dict) -> str:
    spec = track.get("audioSpec")
    if isinstance(spec, dict) and spec.get("path"):
        return str(spec["path"])
    return str(track.get("path") or "")


def _artist_keys(raw_artists: Any) -> set[str]:
    return artist_keys(raw_artists)


def _song_artist_keys(obj: dict) -> set[str]:
    return _artist_keys(obj.get("artists")) or _artist_keys(obj.get("artist"))


_DASH_SUBTITLE_RE = re.compile(
    r"\s+[-–—]\s+(?:"
    r"(?:电影|電影|电视剧|電視劇|无线电视剧|無線電視劇|网剧|網劇|动画|動畫|游戏|遊戲|影视|影視|主题曲|主題曲|插曲|片尾曲|片头曲|片頭曲|原声|原聲)"
    r"|(?:from\s+the\s+first\s+take|remaster(?:ed)?|digital\s*master|\d{4}\s*(?:digital\s*)?remaster(?:ed)?|mono|stereo|single\s+version|album\s+version|radio\s+edit|bonus\s+track|explicit|clean)"
    r").*$",
    re.IGNORECASE,
)


def _title_alias_key(title: str) -> str:
    stripped = _DASH_SUBTITLE_RE.sub("", str(title or "")).strip()
    return text_key(_BRACKET_RE.sub("", stripped))


def _title_alias_keys(title: str, track_artists: set[str]) -> set[str]:
    keys: set[str] = set()
    raw = str(title or "").strip()
    if not raw:
        return keys
    no_dash = _DASH_SUBTITLE_RE.sub("", raw).strip()
    no_bracket = _BRACKET_RE.sub("", no_dash).strip()
    for candidate in (no_dash, no_bracket, _BRACKET_RE.sub("", raw).strip()):
        key = text_key(candidate)
        if key:
            keys.add(key)
    # Handle files tagged as "Artist-Title" or "Artist - Title" when left side matches a known artist
    if "-" in raw and track_artists:
        left, right = raw.split("-", 1)
        left_key = text_key(left)
        if left_key and left_key in track_artists:
            right_clean = _BRACKET_RE.sub("", _DASH_SUBTITLE_RE.sub("", right).strip()).strip()
            for candidate in (right, right_clean):
                rkey = text_key(candidate)
                if rkey:
                    keys.add(rkey)
    return keys


class FeiniuTrackIndex:
    """O(N+M) pre-indexed view of Feiniu Music tracks for fast matching across 10,000+ songs."""

    def __init__(self, tracks: list[dict]) -> None:
        self.by_guid: dict[str, dict] = {}
        self.by_path3: dict[tuple[str, ...], str] = {}
        self.by_path2: dict[tuple[str, ...], str] = {}
        self.by_exact_title: dict[str, list[tuple[str, set[str]]]] = {}
        self.by_alias_title: dict[str, list[tuple[str, set[str]]]] = {}
        self.by_stem: dict[str, list[tuple[str, set[str]]]] = {}

        for track in tracks or []:
            if not isinstance(track, dict) or not track.get("guid"):
                continue
            guid = str(track["guid"])
            self.by_guid[guid] = track
            trk_artists = _song_artist_keys(track)
            raw_path = _track_path(track)
            parts = _norm_path_parts(raw_path)
            if len(parts) >= 3:
                self.by_path3.setdefault(tuple(parts[-3:]), guid)
            if len(parts) >= 2:
                self.by_path2.setdefault(tuple(parts[-2:]), guid)
            if parts:
                stem_key = text_key(PurePosixPath(parts[-1]).stem)
                if stem_key:
                    self.by_stem.setdefault(stem_key, []).append((guid, trk_artists))
            raw_title = str(track.get("title") or "")
            exact_key = text_key(raw_title)
            if exact_key:
                self.by_exact_title.setdefault(exact_key, []).append((guid, trk_artists))
            for alias_key in _title_alias_keys(raw_title, trk_artists):
                self.by_alias_title.setdefault(alias_key, []).append((guid, trk_artists))

    def track_path(self, guid: str) -> str:
        track = self.by_guid.get(guid)
        return _track_path(track) if track else ""

    @staticmethod
    def _pick_best_artist(entries: list[tuple[str, set[str]]], song_artists: set[str]) -> Optional[str]:
        best_guid: Optional[str] = None
        best_score = -1
        for guid, trk_artists in entries:
            if song_artists and trk_artists:
                if not (song_artists & trk_artists):
                    continue
                score = 2 if song_artists == trk_artists else 1
            elif not song_artists and not trk_artists:
                score = 1
            else:
                continue
            if score > best_score:
                best_score = score
                best_guid = guid
                if score == 2:
                    break
        return best_guid

    def match(self, song: dict, library_path: str = "") -> Optional[str]:
        if not self.by_guid:
            return None

        lib_parts = _norm_path_parts(library_path)
        if lib_parts:
            if len(lib_parts) >= 3:
                hit = self.by_path3.get(tuple(lib_parts[-3:]))
                if hit:
                    return hit
            if len(lib_parts) >= 2:
                hit = self.by_path2.get(tuple(lib_parts[-2:]))
                if hit:
                    return hit

        song_obj = song or {}
        song_artists = _song_artist_keys(song_obj)
        song_title = str(song_obj.get("title") or "").strip()
        exact_key = text_key(song_title)
        if exact_key:
            entries = self.by_exact_title.get(exact_key)
            if entries:
                hit = self._pick_best_artist(entries, song_artists)
                if hit:
                    return hit
            for alias_key in _title_alias_keys(song_title, song_artists):
                alias_entries = self.by_alias_title.get(alias_key)
                if alias_entries:
                    hit = self._pick_best_artist(alias_entries, song_artists)
                    if hit:
                        return hit

        if lib_parts:
            lib_stem_key = text_key(PurePosixPath(lib_parts[-1]).stem)
            if lib_stem_key:
                stem_entries = self.by_stem.get(lib_stem_key) or []
                if stem_entries:
                    if song_artists:
                        hit = self._pick_best_artist(stem_entries, song_artists)
                        if hit:
                            return hit
                    elif len(stem_entries) == 1:
                        return stem_entries[0][0]
        return None


def match_fnmusic_track(song: dict, library_path: str, tracks: list[dict] | FeiniuTrackIndex) -> Optional[str]:
    """Match a song to a Feiniu Music track GUID using path suffix, simplified title+artist, or stem."""
    index = tracks if isinstance(tracks, FeiniuTrackIndex) else FeiniuTrackIndex(tracks)
    return index.match(song, library_path)


def _legacy_pushed_guids(state: dict, playlist_guid: str) -> set[str]:
    legacy = state.get("fnmusic_pushed_guids")
    if isinstance(legacy, list):
        return {str(g) for g in legacy if g}
    if isinstance(legacy, dict):
        rows = legacy.get(playlist_guid)
        if isinstance(rows, list):
            return {str(g) for g in rows if g}
    return set()


def _redact_client_error(client: Any, exc: Exception) -> str:
    if hasattr(client, "_redact") and callable(client._redact):
        return str(client._redact(exc))
    secrets: list[str] = []
    pw = getattr(client, "password", "")
    if pw:
        secrets.append(str(pw))
        secrets.append(hashlib.sha256(str(pw).encode("utf-8")).hexdigest())
    tok = getattr(client, "_token", "")
    if tok:
        secrets.append(str(tok))
    return redact_secrets(exc, secrets)


def sync_fnmusic_playlist(
    state: dict,
    client: FnMusicClient,
    *,
    playlist_name: str = "FN",
    auto_scan: bool = True,
    remove_missing: bool = False,
    now: Optional[float] = None,
    scan_cooldown_seconds: float = DEFAULT_SCAN_COOLDOWN_SECONDS,
    direct_reconcile: bool = True,
) -> dict:
    """Reconcile QQ & NetEase desired tracks directly against Feiniu Music's library into one playlist.

    In v2.0.0 (`direct_reconcile=True`), ANY track present in Feiniu Music's library is matched
    directly (regardless of whether MoviePilot or manual scraping imported it), marked `library`
    in the ledger, and added add-only to `playlist_name` while respecting `pushed_guids` manual removals.
    """
    sync_now = float(now if now is not None else time.time())
    target_name = str(playlist_name or "FN").strip() or "FN"
    state.setdefault("tracks", {})
    fn_state = state.setdefault("fnmusic", {})
    pushed_map = fn_state.setdefault("pushed_guids", {})

    try:
        scan_triggered = False
        if auto_scan:
            last_scan = fn_state.get("last_scan_at")
            cooldown = max(0.0, float(scan_cooldown_seconds or 0.0))
            if last_scan is None or (sync_now - float(last_scan)) >= cooldown:
                if isinstance(client, FnMusicClient):
                    client.scan_all(force=True)
                else:
                    client.scan_all()
                fn_state["last_scan_at"] = sync_now
                scan_triggered = True

        playlists = client.list_playlists()
        matched_pl = next(
            (
                pl
                for pl in playlists
                if str(pl.get("name") or pl.get("title") or "").strip() == target_name and pl.get("guid")
            ),
            None,
        )
        if matched_pl is None:
            matched_pl = client.create_playlist(target_name)
        playlist_guid = str(matched_pl["guid"])
        fn_state["playlist_guid"] = playlist_guid
        fn_state["playlist_name"] = target_name

        remote_tracks = client.list_playlist_tracks(playlist_guid)
        remote_guids = {str(t["guid"]) for t in remote_tracks if isinstance(t, dict) and t.get("guid")}
        all_tracks = client.list_all_tracks()
        track_index = FeiniuTrackIndex(all_tracks)

        pushed_list = pushed_map.setdefault(playlist_guid, [])
        already_pushed = {str(g) for g in pushed_list if g} | _legacy_pushed_guids(state, playlist_guid)

        matched = 0
        unmatched = 0
        discovered = 0
        skipped = 0
        to_add: list[str] = []
        pending_marks: list[tuple[dict, str]] = []

        for item in (state.get("tracks") or {}).values():
            if not isinstance(item, dict):
                continue
            is_library = item.get("status") == "library"
            is_present = bool(item.get("present"))
            if not direct_reconcile and not is_library:
                continue
            if direct_reconcile and not (is_present or is_library):
                continue

            guid = track_index.match(item.get("song") or {}, str(item.get("library_path") or ""))
            if not guid:
                if is_library:
                    unmatched += 1
                continue

            matched += 1
            if not is_library:
                item["status"] = "library"
                item["error"] = ""
                item["subscription_id"] = None
                discovered += 1
            if not item.get("library_path"):
                fn_path = track_index.track_path(guid)
                if fn_path:
                    item["library_path"] = fn_path

            if guid in remote_guids:
                item["fnmusic_synced"] = True
                item["fnmusic_track_guid"] = guid
                item.setdefault("fnmusic_synced_at", sync_now)
                if guid not in already_pushed:
                    pushed_list.append(guid)
                    already_pushed.add(guid)
                skipped += 1
            elif guid in already_pushed:
                # Respect manual removal in Feiniu Music App: never re-add once pushed.
                skipped += 1
            else:
                if guid not in to_add:
                    to_add.append(guid)
                pending_marks.append((item, guid))

        added = 0
        if to_add:
            client.add_tracks_to_playlist(playlist_guid, to_add)
            for item, guid in pending_marks:
                item["fnmusic_synced"] = True
                item["fnmusic_track_guid"] = guid
                item["fnmusic_synced_at"] = sync_now
            for guid in to_add:
                if guid not in already_pushed:
                    pushed_list.append(guid)
                    already_pushed.add(guid)
            added = len(to_add)

        # Add-only by design: never remove copyright-vanished or manually removed tracks.
        _ = remove_missing
        fn_state["last_sync_at"] = sync_now
        fn_state["last_error"] = ""
        fn_state["total_library_tracks"] = len(all_tracks)
        return {
            "success": True,
            "playlist_guid": playlist_guid,
            "playlist_name": target_name,
            "added": added,
            "removed": 0,
            "matched": matched,
            "discovered": discovered,
            "unmatched": unmatched,
            "skipped": skipped,
            "scan_triggered": scan_triggered,
            "total_fnmusic_tracks": len(all_tracks),
            "error": "",
        }
    except Exception as exc:
        redacted_msg = _redact_client_error(client, exc)[:500]
        fn_state["last_error"] = redacted_msg
        return {
            "success": False,
            "error": redacted_msg,
            "added": 0,
            "removed": 0,
            "matched": 0,
            "discovered": 0,
            "unmatched": 0,
            "scan_triggered": False,
        }

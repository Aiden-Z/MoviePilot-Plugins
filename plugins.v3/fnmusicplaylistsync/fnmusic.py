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
    from .core import text_key
except ImportError:  # pragma: no cover - standalone module loading fallback
    from core import text_key  # type: ignore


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
    if raw_artists is None:
        return set()
    items = raw_artists if isinstance(raw_artists, (list, tuple)) else [raw_artists]
    keys: set[str] = set()
    for entry in items:
        name = entry.get("name") if isinstance(entry, dict) else entry
        name_str = str(name or "").strip()
        if not name_str:
            continue
        full_key = text_key(name_str)
        if full_key:
            keys.add(full_key)
        for part in _ARTIST_SPLIT_RE.split(name_str):
            part_key = text_key(part)
            if part_key:
                keys.add(part_key)
    return keys


def _song_artist_keys(obj: dict) -> set[str]:
    return _artist_keys(obj.get("artists")) or _artist_keys(obj.get("artist"))


def match_fnmusic_track(song: dict, library_path: str, tracks: list[dict]) -> Optional[str]:
    """Match a local library song to a Feiniu Music track GUID.

    Priority:
    1. Normalized path suffix (last 3 segments `artist/album/file`, then 2 segments `album/file`)
       to handle cross-mount path prefixes.
    2. Normalized `(title, artist)` metadata matching using `core.text_key` (exact title first,
       then bracket-stripped alias fallback).
    3. Normalized filename stem fallback (requires artist agreement when song artists are known).
    """
    candidates = [t for t in (tracks or []) if isinstance(t, dict) and t.get("guid")]
    if not candidates:
        return None

    lib_parts = _norm_path_parts(library_path)
    if lib_parts:
        for depth in (3, 2):
            if len(lib_parts) >= depth:
                target_suffix = lib_parts[-depth:]
                for track in candidates:
                    trk_parts = _norm_path_parts(_track_path(track))
                    if len(trk_parts) >= depth and trk_parts[-depth:] == target_suffix:
                        return str(track["guid"])

    song_obj = song or {}
    song_artists = _song_artist_keys(song_obj)
    song_title = str(song_obj.get("title") or "").strip()
    song_title_key = text_key(song_title)

    def _find_meta_match(title_fn: Callable[[str], str]) -> Optional[str]:
        target_title = title_fn(song_title)
        if not target_title:
            return None
        best_guid: Optional[str] = None
        best_score = -1
        for track in candidates:
            trk_title_key = title_fn(str(track.get("title") or ""))
            if trk_title_key != target_title:
                continue
            trk_artists = _song_artist_keys(track)
            if song_artists and trk_artists:
                overlap = len(song_artists & trk_artists)
                if overlap == 0:
                    continue
                score = 2 if song_artists == trk_artists else 1
            elif not song_artists and not trk_artists:
                score = 1
            else:
                continue
            if score > best_score:
                best_score = score
                best_guid = str(track["guid"])
                if score == 2:
                    break
        return best_guid

    if song_title_key:
        exact_match = _find_meta_match(text_key)
        if exact_match:
            return exact_match

        alias_match = _find_meta_match(lambda s: text_key(_BRACKET_RE.sub("", str(s or ""))))
        if alias_match:
            return alias_match

    if lib_parts:
        lib_stem_key = text_key(PurePosixPath(lib_parts[-1]).stem)
        if lib_stem_key:
            stem_matches = []
            for track in candidates:
                trk_parts = _norm_path_parts(_track_path(track))
                if trk_parts and text_key(PurePosixPath(trk_parts[-1]).stem) == lib_stem_key:
                    stem_matches.append(track)
            if stem_matches:
                if song_artists:
                    best_guid: Optional[str] = None
                    best_score = 0
                    for track in stem_matches:
                        trk_artists = _song_artist_keys(track)
                        if not trk_artists or not (song_artists & trk_artists):
                            continue
                        score = 2 if song_artists == trk_artists else 1
                        if score > best_score:
                            best_score = score
                            best_guid = str(track["guid"])
                            if score == 2:
                                break
                    if best_guid:
                        return best_guid
                elif len(stem_matches) == 1:
                    return str(stem_matches[0]["guid"])

    return None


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
) -> dict:
    """Sync local `library` tracks from QQ & NetEase into a single Feiniu Music playlist.

    Defaults to add-only (`remove_missing=False`) and records `pushed_guids` so both
    upstream copyright vanishings (`present=False`) and manual removals inside Feiniu Music
    are never undone.
    """
    sync_now = float(now if now is not None else time.time())
    target_name = str(playlist_name or "FN").strip() or "FN"
    state.setdefault("tracks", {})
    fn_state = state.setdefault("fnmusic", {})
    pushed_map = fn_state.setdefault("pushed_guids", {})

    try:
        if auto_scan:
            last_scan = fn_state.get("last_scan_at")
            cooldown = max(0.0, float(scan_cooldown_seconds or 0.0))
            if last_scan is None or (sync_now - float(last_scan)) >= cooldown:
                if isinstance(client, FnMusicClient):
                    client.scan_all(force=True)
                else:
                    client.scan_all()
                fn_state["last_scan_at"] = sync_now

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

        pushed_list = pushed_map.setdefault(playlist_guid, [])
        already_pushed = {str(g) for g in pushed_list if g} | _legacy_pushed_guids(state, playlist_guid)

        matched = 0
        unmatched = 0
        skipped = 0
        to_add: list[str] = []
        pending_marks: list[tuple[dict, str]] = []

        for item in (state.get("tracks") or {}).values():
            if not isinstance(item, dict) or item.get("status") != "library":
                continue
            guid = match_fnmusic_track(item.get("song") or {}, str(item.get("library_path") or ""), all_tracks)
            if not guid:
                unmatched += 1
                continue
            matched += 1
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

        # Add-only by design: even if remove_missing is checked, never remove copyright-vanished tracks.
        _ = remove_missing
        fn_state["last_sync_at"] = sync_now
        fn_state["last_error"] = ""
        return {
            "success": True,
            "playlist_guid": playlist_guid,
            "playlist_name": target_name,
            "added": added,
            "removed": 0,
            "matched": matched,
            "unmatched": unmatched,
            "skipped": skipped,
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
            "unmatched": 0,
        }

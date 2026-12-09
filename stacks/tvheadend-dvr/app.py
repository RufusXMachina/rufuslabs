import base64
import glob
import hashlib
import hmac
import http.cookies
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_TITLE = os.environ.get("APP_TITLE", "Tvheadend DVR").strip() or "Tvheadend DVR"
RAW_BASE_PATH = os.environ.get("BASE_PATH", "").strip()
BASE_PATH = ("/" + RAW_BASE_PATH.strip("/")) if RAW_BASE_PATH.strip("/") else ""
TIME_FORMAT = "24h" if os.environ.get("TIME_FORMAT", "12h").strip().lower() == "24h" else "12h"
try:
    PRIME_TIME_HOUR = max(0, min(23, int(os.environ.get("PRIME_TIME_HOUR", "19"))))
except ValueError:
    PRIME_TIME_HOUR = 19

TVH_URL = os.environ.get("TVH_URL", "http://127.0.0.1:9981").rstrip("/")
TVH_USER = os.environ.get("TVH_USER", "")
TVH_PASS = os.environ.get("TVH_PASS", "")
PORT = int(os.environ.get("PORT", "9985"))
DVR_USER = os.environ.get("DVR_USER", "admin")
DVR_PASS = os.environ.get("DVR_PASS", "")
DISABLE_AUTH = os.environ.get("DISABLE_AUTH", "").strip().lower() in ("1", "true", "yes")
AUTH_HEADER = os.environ.get("AUTH_HEADER", "").strip()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
PREFS_FILE = os.path.join(DATA_DIR, "prefs.json")
SECRET_FILE = os.path.join(DATA_DIR, ".secret")
PASSWD_GLOB = os.environ.get("TVH_PASSWD_GLOB", "/tvh-passwd/*")
POSTPROC_LOG = os.environ.get("POSTPROC_LOG", "/tvh-config/postproc.log")
MEDIA_DIR = os.environ.get("MEDIA_DIR", "")

PLEX_DB_GLOB = os.environ.get("PLEX_DB_GLOB", "/plex-db/tv.plex.providers.epg.cloud-*.db")
JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "")
JELLYFIN_API_KEY = os.environ.get("JELLYFIN_API_KEY", "")
EMBY_URL = os.environ.get("EMBY_URL", "")
EMBY_API_KEY = os.environ.get("EMBY_API_KEY", "")
XMLTV_OUT = os.environ.get("XMLTV_OUT", "/tvh-xmltv/guide.xml")
XMLTV_SOCK = os.environ.get("XMLTV_SOCK", "/tvh-epggrab/xmltv.sock")
EXPORT_SCRIPT = os.environ.get("EXPORT_SCRIPT", os.path.join(BASE_DIR, "export_epg.py"))

try:
    EPG_SYNC_INTERVAL_HOURS = max(0.0, float(os.environ.get("EPG_SYNC_INTERVAL_HOURS", "0")))
except ValueError:
    EPG_SYNC_INTERVAL_HOURS = 0.0

DEFAULT_FAVORITE_NUMBERS = {
    x.strip() for x in os.environ.get("DEFAULT_FAVORITES", "").split(",") if x.strip()
}

COOKIE_NAME = "tvh_dvr_session"
SESSION_TTL = 30 * 86400
STREAM_TOKEN_TTL = 86400
_FAILED_LOGINS = {}
_SYNC_LOCK = threading.Lock()
_LAST_SYNC = {"timestamp": 0, "ok": None, "output": "", "error": ""}


def load_or_create_secret() -> bytes:
    env_sec = os.environ.get("DVR_SECRET", "").strip()
    if env_sec:
        return env_sec.encode("utf-8")
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(SECRET_FILE):
        with open(SECRET_FILE, "r", encoding="utf-8") as f:
            val = f.read().strip()
            if val:
                return val.encode("utf-8")
    val = secrets.token_hex(32)
    with open(SECRET_FILE, "w", encoding="utf-8") as f:
        f.write(val)
    try:
        os.chmod(SECRET_FILE, 0o600)
    except Exception:
        pass
    return val.encode("utf-8")


DVR_SECRET = load_or_create_secret()


def make_token(username):
    exp = int(time.time()) + SESSION_TTL
    payload = f"{username}:{exp}".encode("utf-8")
    sig = hmac.new(DVR_SECRET, payload, hashlib.sha256).hexdigest()
    return f"{username}:{exp}:{sig}"


def verify_token(token):
    if not token:
        return None
    parts = token.split(":")
    if len(parts) != 3:
        return None
    username, exp_s, sig = parts
    try:
        exp = int(exp_s)
    except ValueError:
        return None
    if exp < int(time.time()):
        return None
    payload = f"{username}:{exp}".encode("utf-8")
    expected = hmac.new(DVR_SECRET, payload, hashlib.sha256).hexdigest()
    if hmac.compare_digest(sig, expected) and hmac.compare_digest(username, DVR_USER):
        return username
    return None


def make_stream_token(channel_uuid: str) -> str:
    exp = int(time.time()) + STREAM_TOKEN_TTL
    payload = f"stream:{channel_uuid}:{exp}".encode("utf-8")
    sig = hmac.new(DVR_SECRET, payload, hashlib.sha256).hexdigest()
    return f"{exp}:{sig}"


def verify_stream_token(channel_uuid: str, tok: str) -> bool:
    if not tok or ":" not in tok:
        return False
    exp_s, sig = tok.split(":", 1)
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    payload = f"stream:{channel_uuid}:{exp}".encode("utf-8")
    expected = hmac.new(DVR_SECRET, payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def get_tvh_opener():
    user, password = TVH_USER, TVH_PASS
    if not password:
        for path in glob.glob(PASSWD_GLOB):
            if path.endswith(".bak"):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("enabled") and (not user or data.get("username") == user):
                    raw = base64.b64decode(data.get("password2", "")).decode("utf-8", errors="ignore")
                    if raw.startswith("TVHeadend-Hide-"):
                        user = data.get("username")
                        password = raw[len("TVHeadend-Hide-"):]
                        break
            except Exception:
                continue
    if not user or not password:
        return None
    pm = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    pm.add_password(None, TVH_URL, user, password)
    return urllib.request.build_opener(
        urllib.request.HTTPDigestAuthHandler(pm),
        urllib.request.HTTPBasicAuthHandler(pm),
    )


def tvh_request(path, params=None, data=None, admin=False):
    url = f"{TVH_URL}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    body = urllib.parse.urlencode(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(url, data=body, method="POST" if body is not None else "GET")
    opener = get_tvh_opener()
    if opener is not None:
        with opener.open(req, timeout=20) as r:
            return r.status, r.headers.get("Content-Type", "application/json"), r.read()
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status, r.headers.get("Content-Type", "application/json"), r.read()


def detect_capabilities():
    plex_dbs = [p for p in glob.glob(PLEX_DB_GLOB) if not p.endswith(("-wal", "-shm"))]
    has_sock = os.path.exists(XMLTV_SOCK)
    sources = []
    if has_sock and plex_dbs:
        sources.append("plex")
    if has_sock and JELLYFIN_URL and JELLYFIN_API_KEY:
        sources.append("jellyfin")
    if has_sock and EMBY_URL and EMBY_API_KEY:
        sources.append("emby")
    return {
        "epg_sync_sources": sources,
        "postproc_enabled": os.path.exists(POSTPROC_LOG),
        "xmltv_export_enabled": os.path.exists(XMLTV_OUT),
        "epg_sync_interval_hours": EPG_SYNC_INTERVAL_HOURS,
    }


def run_epg_sync(req_source: str = "") -> tuple[bool, str]:
    caps = detect_capabilities()
    sources = caps["epg_sync_sources"]
    if not sources:
        return False, "No guide sync source configured (Plex DB, Jellyfin, or Emby)."
    to_run = [req_source] if req_source in sources else sources
    outputs = []
    with _SYNC_LOCK:
        for src_name in to_run:
            cmd = [
                "python3", EXPORT_SCRIPT,
                "--source", src_name,
                "--out", XMLTV_OUT,
                "--sock", XMLTV_SOCK,
                "--tvh-url", TVH_URL,
                "--passwd-glob", PASSWD_GLOB,
                "--push",
            ]
            if TVH_USER:
                cmd.extend(["--tvh-user", TVH_USER])
            if TVH_PASS:
                cmd.extend(["--tvh-pass", TVH_PASS])
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if res.returncode != 0:
                err = (res.stderr or res.stdout or f"{src_name} sync failed").strip()
                _LAST_SYNC.update({"timestamp": int(time.time()), "ok": False, "output": "", "error": err})
                return False, err
            outputs.append(res.stdout.strip())
        out_str = "\n".join(outputs)
        _LAST_SYNC.update({"timestamp": int(time.time()), "ok": True, "output": out_str, "error": ""})
        return True, out_str


def epg_sync_loop():
    if EPG_SYNC_INTERVAL_HOURS <= 0:
        return
    interval_sec = max(300.0, EPG_SYNC_INTERVAL_HOURS * 3600.0)
    time.sleep(15)
    while True:
        try:
            caps = detect_capabilities()
            if caps["epg_sync_sources"]:
                should_run = True
                if os.path.exists(XMLTV_OUT):
                    age = time.time() - os.path.getmtime(XMLTV_OUT)
                    if age < interval_sec * 0.9:
                        should_run = False
                if should_run:
                    ok, msg = run_epg_sync()
                    print(f"[Auto EPG Sync] ok={ok}: {msg}", flush=True)
        except Exception as e:
            print(f"[Auto EPG Sync] error: {e}", flush=True)
        time.sleep(interval_sec)


def default_prefs_dict():
    return {
        "favorites": [],
        "time_format": "auto",
        "prime_hour": None,
        "density": "comfortable",
        "default_filter": "guide",
        "default_dvr_config": "",
        "default_pad_start": 0,
        "default_pad_stop": 0,
        "default_series_btype": 1,
    }


def load_prefs():
    os.makedirs(DATA_DIR, exist_ok=True)
    base = default_prefs_dict()
    if os.path.exists(PREFS_FILE):
        try:
            with open(PREFS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                base.update(saved)
                return base
        except Exception:
            pass
    fav_uuids = []
    if DEFAULT_FAVORITE_NUMBERS:
        try:
            _, _, raw = tvh_request("/api/channel/grid", params={"limit": "500"})
            for ch in json.loads(raw.decode("utf-8")).get("entries", []):
                if str(ch.get("number") or "").strip() in DEFAULT_FAVORITE_NUMBERS and ch.get("enabled") is not False:
                    fav_uuids.append(ch["uuid"])
        except Exception:
            pass
    base["favorites"] = fav_uuids
    save_prefs(base)
    return base


def save_prefs(prefs):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = PREFS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(prefs, f, indent=2)
    os.replace(tmp, PREFS_FILE)


def parse_postproc_status(max_bytes=2 * 1024 * 1024):
    jobs = []
    tail_lines = []
    if not os.path.exists(POSTPROC_LOG):
        return {"jobs": jobs, "tail": ""}
    try:
        with open(POSTPROC_LOG, "rb") as f:
            f.seek(0, os.SEEK_END)
            sz = f.tell()
            if sz > max_bytes:
                f.seek(sz - max_bytes)
                f.readline()  # discard partial line
            else:
                f.seek(0)
            lines = f.read().decode("utf-8", errors="replace").splitlines()
        tail_lines = [ln.rstrip("\n") for ln in lines[-60:]]
        cur = None
        for ln in lines:
            m_start = re.match(r"^\[([^\]]+)\]\s+Starting post-processing for:\s+(.+?)(?:\s+\|\s+title='([^']*)')?\s*$", ln)
            if m_start:
                in_path = m_start.group(2).strip()
                raw_t = (m_start.group(3) or "").strip() or os.path.basename(in_path).split(" - ")[0].strip()
                cur = {
                    "started": m_start.group(1),
                    "input": os.path.basename(in_path),
                    "title": raw_t,
                    "state": "running",
                    "comskip": "pending",
                    "dest": "",
                }
                jobs.append(cur)
                continue
            if cur is None:
                continue
            if "Commercials were found." in ln or "Injecting chapters from" in ln:
                cur["comskip"] = "chapters injected"
            elif "No commercials or chapters detected" in ln:
                cur["comskip"] = "no commercials"
            elif "Moving to " in ln:
                m_dest = re.search(r"Moving to (.+?)\.\.\.", ln)
                if m_dest:
                    cur["dest"] = m_dest.group(1)
            elif "Finished successfully!" in ln:
                cur["state"] = "done"
                m_ts = re.match(r"^\[([^\]]+)\]", ln)
                if m_ts:
                    cur["finished"] = m_ts.group(1)
            elif "Error:" in ln or "Remux failed" in ln:
                cur["state"] = "error"
    except Exception:
        pass
    jobs.reverse()
    return {"jobs": jobs[:20], "tail": "\n".join(tail_lines)}


def get_disk_status():
    candidates = [p for p in (MEDIA_DIR, "/tv-library", "/recordings", DATA_DIR) if p and os.path.exists(p)]
    target = candidates[0] if candidates else "/"
    try:
        st = os.statvfs(target)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = total - (st.f_bfree * st.f_frsize)
        return {
            "total_gb": round(total / (1024 ** 3), 1),
            "free_gb": round(free / (1024 ** 3), 1),
            "used_pct": round((used / total) * 100, 1) if total else 0,
        }
    except Exception:
        return {"total_gb": 0, "free_gb": 0, "used_pct": 0}


STATIC_FILES = {
    "/static/style.css": ("static/style.css", "text/css; charset=utf-8"),
    "/static/app.js": ("static/app.js", "application/javascript; charset=utf-8"),
    "/sw.js": ("sw.js", "application/javascript; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _client_ip(self):
        return self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or self.client_address[0]

    def _strip_base(self, raw_path: str):
        if BASE_PATH:
            if raw_path == BASE_PATH:
                return "__REDIRECT_SLASH__"
            if raw_path.startswith(BASE_PATH + "/"):
                return raw_path[len(BASE_PATH):]
        return raw_path

    def _auth_info(self):
        if AUTH_HEADER:
            sso_user = (self.headers.get(AUTH_HEADER) or "").strip()
            if sso_user:
                return sso_user, "sso"
        if DISABLE_AUTH or not DVR_PASS:
            return DVR_USER, "none"
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return None, "password"
        c = http.cookies.SimpleCookie()
        try:
            c.load(raw_cookie)
        except Exception:
            return None, "password"
        m = c.get(COOKIE_NAME)
        user = verify_token(m.value) if m else None
        return user, "password"

    def _current_user(self):
        user, _ = self._auth_info()
        return user

    def _is_https(self):
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https" or "https" in self.headers.get("CF-Visitor", "")

    def _external_base(self):
        proto = "https" if self._is_https() else "http"
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or f"127.0.0.1:{PORT}"
        return f"{proto}://{host}{BASE_PATH}"

    def _send_json(self, obj, status=200, extra_headers=None):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = self._strip_base(parsed.path)
        if path == "__REDIRECT_SLASH__":
            self.send_response(302)
            self.send_header("Location", f"{BASE_PATH}/")
            self.end_headers()
            return
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            with open(os.path.join(BASE_DIR, "index.html"), "r", encoding="utf-8") as f:
                html = f.read()
            base_href = f"{BASE_PATH}/" if BASE_PATH else "/"
            cfg_json = json.dumps({
                "appTitle": APP_TITLE,
                "basePath": BASE_PATH,
                "timeFormat": TIME_FORMAT,
                "primeHour": PRIME_TIME_HOUR,
            })
            inject = (
                f'<base href="{base_href}" />\n'
                f'  <script>window.__DVR_CONFIG__ = {cfg_json};</script>\n'
            )
            html = html.replace("<title>Tvheadend DVR Scheduler</title>", f"<title>{APP_TITLE}</title>", 1)
            html = html.replace("<meta charset=\"UTF-8\" />", f"<meta charset=\"UTF-8\" />\n  {inject.rstrip()}", 1)
            raw_html = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw_html)))
            self.end_headers()
            self.wfile.write(raw_html)
            return

        if path == "/manifest.json":
            prefix = f"{BASE_PATH}/" if BASE_PATH else "/"
            manifest = {
                "name": APP_TITLE,
                "short_name": APP_TITLE[:16],
                "description": "Over-the-air program guide and DVR scheduler",
                "start_url": prefix,
                "display": "standalone",
                "background_color": "#0b1120",
                "theme_color": "#0b1120",
                "icons": [
                    {"src": f"{prefix}icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                    {"src": f"{prefix}icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
                    {"src": f"{prefix}icon.svg", "sizes": "any", "type": "image/svg+xml"},
                ],
            }
            self._send_json(manifest, 200, [("Content-Type", "application/manifest+json; charset=utf-8")])
            return

        if path in STATIC_FILES:
            fname, ctype = STATIC_FILES[path]
            fpath = os.path.join(BASE_DIR, fname)
            if not os.path.exists(fpath):
                self._send_json({"error": "Not found"}, 404)
                return
            with open(fpath, "rb") as f:
                raw = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            if path == "/sw.js":
                self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(raw)
            return

        if path == "/xmltv.xml":
            if os.path.exists(XMLTV_OUT):
                with open(XMLTV_OUT, "rb") as f:
                    xml_raw = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/xml; charset=utf-8")
                self.send_header("Content-Length", str(len(xml_raw)))
                self.end_headers()
                self.wfile.write(xml_raw)
            else:
                self._send_json({"error": "No XMLTV guide exported yet"}, 404)
            return

        if path == "/health":
            self._send_json({"ok": True, "service": APP_TITLE})
            return

        if path == "/api/me":
            user, mode = self._auth_info()
            if not user:
                self._send_json({"authenticated": False, "auth_mode": mode}, 401)
            else:
                self._send_json({"authenticated": True, "user": user, "auth_mode": mode})
            return

        # Signed token exception for external player live streaming
        if path.startswith("/tvh/stream/channel/"):
            ch_uuid = path.split("/tvh/stream/channel/", 1)[1].strip("/")
            st_tok = qs.get("st", [""])[0]
            if not self._current_user() and not verify_stream_token(ch_uuid, st_tok):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            profile = qs.get("profile", ["pass"])[0]
            qs_out = urllib.parse.urlencode({"profile": profile}) if profile else ""
            target = f"/stream/channel/{ch_uuid}" + (f"?{qs_out}" if qs_out else "")
            req = urllib.request.Request(f"{TVH_URL}{target}")
            opener = get_tvh_opener() or urllib.request.build_opener()
            try:
                r = opener.open(req, timeout=20)
                with r:
                    self.send_response(r.status)
                    for h in ("Content-Type", "Transfer-Encoding"):
                        val = r.headers.get(h)
                        if val and h.lower() != "transfer-encoding":
                            self.send_header(h, val)
                    if not r.headers.get("Content-Type"):
                        self.send_header("Content-Type", "video/mp2t")
                    self.end_headers()
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                try:
                    self._send_json({"error": str(e)}, 502)
                except Exception:
                    pass
            return

        if not self._current_user():
            self._send_json({"error": "Unauthorized"}, 401)
            return

        try:
            if path == "/api/epg":
                limit = qs.get("limit", ["300"])[0]
                start = qs.get("start", ["0"])[0]
                title = qs.get("q", [""])[0].strip()
                params = {"limit": limit, "start": start}
                if title:
                    params["title"] = title
                _, _, raw = tvh_request("/api/epg/events/grid", params=params)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/api/channels":
                _, _, raw = tvh_request("/api/channel/grid", params={"limit": "500", "sort": "number"})
                data = json.loads(raw.decode("utf-8"))
                for ch in data.get("entries", []):
                    if not ch.get("icon") or str(ch.get("icon", "")).startswith("picon://"):
                        ch.pop("icon_public_url", None)
                self._send_json(data)
                return

            if path.startswith("/api/channels/") and path.endswith(".m3u"):
                ch_uuid = path[len("/api/channels/"):-len(".m3u")]
                profile = qs.get("profile", ["pass"])[0]
                name = qs.get("name", ["Live Channel"])[0]
                tok = make_stream_token(ch_uuid)
                stream_url = f"{self._external_base()}/tvh/stream/channel/{ch_uuid}?profile={urllib.parse.quote(profile)}&st={urllib.parse.quote(tok)}"
                m3u = f"#EXTM3U\n#EXTINF:-1,{name}\n{stream_url}\n".encode("utf-8")
                safe_fn = re.sub(r"[^A-Za-z0-9._-]+", "_", name) or ch_uuid
                self.send_response(200)
                self.send_header("Content-Type", "audio/x-mpegurl; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{safe_fn}.m3u"')
                self.send_header("Content-Length", str(len(m3u)))
                self.end_headers()
                self.wfile.write(m3u)
                return

            if path == "/api/channeltags":
                try:
                    _, _, raw = tvh_request("/api/channeltag/grid", params={"limit": "200"}, admin=True)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(raw)
                except Exception:
                    self._send_json({"entries": [], "total": 0})
                return

            if path == "/api/prefs":
                self._send_json(load_prefs())
                return

            if path == "/api/status":
                inputs, subs = [], []
                try:
                    _, _, iraw = tvh_request("/api/status/inputs", admin=True)
                    inputs = json.loads(iraw.decode("utf-8")).get("entries", [])
                except Exception:
                    pass
                try:
                    _, _, sraw = tvh_request("/api/status/subscriptions", admin=True)
                    subs = json.loads(sraw.decode("utf-8")).get("entries", [])
                except Exception:
                    pass
                caps = detect_capabilities()
                self._send_json({
                    "tuners": inputs,
                    "tuner_count": len(inputs) if inputs else 4,
                    "subscriptions": subs,
                    "disk": get_disk_status(),
                    "postproc": parse_postproc_status() if caps["postproc_enabled"] else {"jobs": [], "tail": ""},
                    "capabilities": caps,
                    "last_epg_sync": _LAST_SYNC,
                    "defaults": {
                        "app_title": APP_TITLE,
                        "time_format": TIME_FORMAT,
                        "prime_hour": PRIME_TIME_HOUR,
                    },
                })
                return

            if path == "/api/dvr/configs":
                _, _, raw = tvh_request("/api/dvr/config/grid")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/api/dvr/upcoming":
                _, _, raw = tvh_request("/api/dvr/entry/grid_upcoming", params={"limit": "200"})
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/api/dvr/finished":
                _, _, raw = tvh_request("/api/dvr/entry/grid_finished", params={"limit": "200"})
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/api/dvr/autorec":
                _, _, raw = tvh_request("/api/dvr/autorec/grid", params={"limit": "200"})
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(raw)
                return

            if path.startswith("/tvh/imagecache/") or path.startswith("/tvh/dvrfile/"):
                target = path.replace("/tvh", "", 1)
                headers = {}
                if "Range" in self.headers:
                    headers["Range"] = self.headers["Range"]
                req = urllib.request.Request(f"{TVH_URL}{target}", headers=headers)
                opener = get_tvh_opener() or urllib.request.build_opener()
                try:
                    r = opener.open(req, timeout=30)
                except urllib.error.HTTPError as he:
                    self.send_response(he.code)
                    self.end_headers()
                    return
                with r:
                    self.send_response(r.status)
                    for h in ("Content-Type", "Content-Length", "Content-Range", "Content-Disposition", "Accept-Ranges"):
                        val = r.headers.get(h)
                        if val:
                            self.send_header(h, val)
                    self.end_headers()
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                return

            self._send_json({"error": "Not found"}, 404)
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = self._strip_base(parsed.path)
        try:
            body = self._read_json_body()

            if path == "/api/login":
                ip = self._client_ip()
                now = time.time()
                fails = [t for t in _FAILED_LOGINS.get(ip, []) if now - t < 300]
                if len(fails) >= 10:
                    self._send_json({"error": "Too many failed attempts. Wait 5 minutes."}, 429)
                    return

                u = str(body.get("username", ""))
                p = str(body.get("password", ""))
                if hmac.compare_digest(u, DVR_USER) and hmac.compare_digest(p, DVR_PASS):
                    _FAILED_LOGINS.pop(ip, None)
                    tok = make_token(u)
                    sec = "; Secure" if self._is_https() else ""
                    cookie_path = BASE_PATH or "/"
                    cookie = f"{COOKIE_NAME}={tok}; Path={cookie_path}; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Lax{sec}"
                    self._send_json({"ok": True, "user": u}, 200, [("Set-Cookie", cookie)])
                else:
                    fails.append(now)
                    _FAILED_LOGINS[ip] = fails
                    self._send_json({"error": "Invalid username or password"}, 401)
                return

            if path == "/api/logout":
                cookie_path = BASE_PATH or "/"
                cookie = f"{COOKIE_NAME}=; Path={cookie_path}; Max-Age=0; HttpOnly; SameSite=Lax"
                self._send_json({"ok": True}, 200, [("Set-Cookie", cookie)])
                return

            if not self._current_user():
                self._send_json({"error": "Unauthorized"}, 401)
                return

            if path == "/api/prefs":
                prefs = load_prefs()
                if "favorites" in body and isinstance(body["favorites"], list):
                    prefs["favorites"] = [str(x) for x in body["favorites"]]
                if "time_format" in body and body["time_format"] in ("auto", "12h", "24h"):
                    prefs["time_format"] = body["time_format"]
                if "prime_hour" in body:
                    ph = body["prime_hour"]
                    prefs["prime_hour"] = max(0, min(23, int(ph))) if ph not in (None, "") else None
                if "density" in body and body["density"] in ("comfortable", "compact"):
                    prefs["density"] = body["density"]
                if "default_filter" in body and body["default_filter"] in ("guide", "fav", "all"):
                    prefs["default_filter"] = body["default_filter"]
                if "default_dvr_config" in body:
                    prefs["default_dvr_config"] = str(body["default_dvr_config"] or "")
                for k in ("default_pad_start", "default_pad_stop", "default_series_btype"):
                    if k in body and body[k] is not None:
                        prefs[k] = int(body[k])
                save_prefs(prefs)
                self._send_json({"ok": True, "prefs": prefs})
                return

            if path == "/api/epg/sync":
                req_source = str(body.get("source") or "").strip().lower()
                ok, msg = run_epg_sync(req_source)
                if not ok:
                    self._send_json({"error": msg}, 500)
                    return
                self._send_json({"ok": True, "output": msg})
                return

            if path == "/api/dvr/record_event":
                event_id = body.get("event_id")
                config_uuid = body.get("config_uuid", "")
                if not config_uuid:
                    _, _, craw = tvh_request("/api/dvr/config/grid")
                    cfgs = json.loads(craw.decode("utf-8")).get("entries", [])
                    if cfgs:
                        config_uuid = cfgs[0].get("uuid", "")
                start_extra = int(body.get("start_extra") or 0)
                stop_extra = int(body.get("stop_extra") or 0)
                data = {"event_id": str(event_id), "config_uuid": config_uuid}
                _, _, raw = tvh_request("/api/dvr/entry/create_by_event", data=data)
                result = json.loads(raw or "{}")
                uuids = result.get("uuid") or []
                if isinstance(uuids, str):
                    uuids = [uuids]
                if uuids and (start_extra > 0 or stop_extra > 0):
                    nodes = [{"uuid": u, "start_extra": start_extra, "stop_extra": stop_extra} for u in uuids]
                    tvh_request("/api/idnode/save", data={"node": json.dumps(nodes)}, admin=True)
                self._send_json({"ok": True, "result": result})
                return

            if path == "/api/dvr/record_series":
                conf = {
                    "enabled": True,
                    "name": body.get("title", "Series"),
                    "title": body.get("title", ""),
                    "channel": body.get("channel_uuid", ""),
                    "config_name": body.get("config_uuid", ""),
                    "btype": int(body.get("btype") or 0),
                    "record": int(body.get("record") if body.get("record") is not None else 15),
                    "start_extra": int(body.get("start_extra") or 0),
                    "stop_extra": int(body.get("stop_extra") or 0),
                    "minduration": 0,
                    "maxduration": 0,
                }
                _, _, raw = tvh_request("/api/dvr/autorec/create", data={"conf": json.dumps(conf)})
                self._send_json({"ok": True, "result": json.loads(raw or "{}")})
                return

            if path == "/api/dvr/autorec_update":
                uuid = body["uuid"]
                node = {"uuid": uuid}
                for k in ("enabled", "name", "title", "channel", "config_name"):
                    if k in body:
                        node[k] = body[k]
                for k in ("btype", "record", "start_extra", "stop_extra"):
                    if k in body:
                        node[k] = int(body[k])
                _, _, raw = tvh_request("/api/idnode/save", data={"node": json.dumps([node])}, admin=True)
                self._send_json({"ok": True, "result": json.loads(raw or "{}")})
                return

            if path == "/api/dvr/entry_update":
                uuid = body["uuid"]
                node = {"uuid": uuid}
                for k in ("start_extra", "stop_extra"):
                    if k in body:
                        node[k] = int(body[k])
                _, _, raw = tvh_request("/api/idnode/save", data={"node": json.dumps([node])}, admin=True)
                self._send_json({"ok": True, "result": json.loads(raw or "{}")})
                return

            if path == "/api/dvr/record_manual":
                conf = {
                    "enabled": True,
                    "start": int(body["start"]),
                    "stop": int(body["stop"]),
                    "start_extra": int(body.get("start_extra") or 0),
                    "stop_extra": int(body.get("stop_extra") or 0),
                    "channel": body["channel_uuid"],
                    "title": {"eng": body.get("title") or "Manual Recording"},
                    "config_name": body.get("config_uuid", ""),
                }
                _, _, raw = tvh_request("/api/dvr/entry/create", data={"conf": json.dumps(conf)})
                self._send_json({"ok": True, "result": json.loads(raw or "{}")})
                return

            if path == "/api/dvr/cancel":
                uuid = body["uuid"]
                _, _, raw = tvh_request("/api/dvr/entry/cancel", data={"uuid": uuid})
                self._send_json({"ok": True, "result": json.loads(raw or "{}")})
                return

            if path == "/api/dvr/delete":
                uuid = body["uuid"]
                _, _, raw = tvh_request("/api/idnode/delete", data={"uuid": uuid})
                self._send_json({"ok": True, "result": json.loads(raw or "{}")})
                return

            self._send_json({"error": "Not found"}, 404)
        except Exception as e:
            self._send_json({"error": str(e)}, 500)


if __name__ == "__main__":
    if "--healthcheck" in sys.argv[1:]:
        hc_url = f"http://127.0.0.1:{PORT}{BASE_PATH}/health"
        with urllib.request.urlopen(hc_url, timeout=3) as resp:
            sys.exit(0 if resp.status == 200 else 1)
    if EPG_SYNC_INTERVAL_HOURS > 0:
        threading.Thread(target=epg_sync_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"{APP_TITLE} listening on 0.0.0.0:{PORT}{BASE_PATH} -> {TVH_URL}", flush=True)
    server.serve_forever()

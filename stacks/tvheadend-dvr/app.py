import base64
import glob
import hashlib
import hmac
import http.cookies
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TVH_URL = os.environ.get("TVH_URL", "http://10.0.0.31:9981")
PORT = int(os.environ.get("PORT", "9985"))
DVR_USER = os.environ.get("DVR_USER", "steve")
DVR_PASS = os.environ.get("DVR_PASS", "")
DVR_SECRET = os.environ.get("DVR_SECRET", "fallback-secret").encode("utf-8")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
PREFS_FILE = os.path.join(DATA_DIR, "prefs.json")
PASSWD_GLOB = "/tvh-passwd/*"
POSTPROC_LOG = "/tvh-config/postproc.log"
TV_LIBRARY_DIR = "/tv-library"
PLEX_DB_GLOB = "/plex-db/tv.plex.providers.epg.cloud-*.db"
XMLTV_OUT = "/tvh-xmltv/guide.xml"
XMLTV_SOCK = "/tvh-epggrab/xmltv.sock"
EXPORT_SCRIPT = "/app/export-plex-epg.py"
COOKIE_NAME = "tvh_dvr_session"
SESSION_TTL = 30 * 86400

DEFAULT_FAVORITE_NUMBERS = {
    "13.3", "18.1", "24.1", "24.4", "26.1", "30.1",
    "43.5", "43.6", "43.8", "47.1", "47.3", "59.1",
}

_FAILED_LOGINS = {}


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


def get_tvh_admin_opener():
    password = None
    for path in glob.glob(PASSWD_GLOB):
        if path.endswith(".bak"):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("username") == "steve" and data.get("enabled"):
                raw = base64.b64decode(data.get("password2", "")).decode("utf-8", errors="ignore")
                if raw.startswith("TVHeadend-Hide-"):
                    password = raw[len("TVHeadend-Hide-"):]
                    break
        except Exception:
            continue
    if not password:
        return None
    pm = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    pm.add_password(None, TVH_URL, "steve", password)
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
    opener = get_tvh_admin_opener() if admin else None
    if opener is not None:
        with opener.open(req, timeout=20) as r:
            return r.status, r.headers.get("Content-Type", "application/json"), r.read()
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status, r.headers.get("Content-Type", "application/json"), r.read()


def load_prefs():
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(PREFS_FILE):
        try:
            with open(PREFS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    # Seed initial favorites from matching default channel numbers
    fav_uuids = []
    try:
        _, _, raw = tvh_request("/api/channel/grid", params={"limit": "500"})
        for ch in json.loads(raw.decode("utf-8")).get("entries", []):
            if str(ch.get("number") or "").strip() in DEFAULT_FAVORITE_NUMBERS and ch.get("enabled") is not False:
                fav_uuids.append(ch["uuid"])
    except Exception:
        pass
    prefs = {"favorites": fav_uuids}
    save_prefs(prefs)
    return prefs


def save_prefs(prefs):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = PREFS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(prefs, f, indent=2)
    os.replace(tmp, PREFS_FILE)


def parse_postproc_status(max_lines=2500):
    jobs = []
    tail_lines = []
    if not os.path.exists(POSTPROC_LOG):
        return {"jobs": jobs, "tail": ""}
    try:
        with open(POSTPROC_LOG, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-max_lines:]
        tail_lines = [ln.rstrip("\n") for ln in lines[-60:]]
        cur = None
        for ln in lines:
            m_start = re.match(r"^\[([^\]]+)\]\s+Starting post-processing for:\s+(.+?)(?:\s+\|\s+title='([^']*)')?\s*$", ln)
            if m_start:
                in_path = m_start.group(2).strip()
                raw_t = (m_start.group(3) or "").strip()
                if not raw_t:
                    raw_t = os.path.basename(in_path).split(" - ")[0].strip()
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
    target = TV_LIBRARY_DIR if os.path.exists(TV_LIBRARY_DIR) else "/"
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
    "/manifest.json": ("manifest.json", "application/manifest+json; charset=utf-8"),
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

    def _current_user(self):
        if not DVR_PASS:
            return DVR_USER
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return None
        c = http.cookies.SimpleCookie()
        try:
            c.load(raw_cookie)
        except Exception:
            return None
        m = c.get(COOKIE_NAME)
        return verify_token(m.value) if m else None

    def _is_https(self):
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https" or "https" in self.headers.get("CF-Visitor", "")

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
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            with open(os.path.join(BASE_DIR, "index.html"), "rb") as f:
                html = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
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

        if path == "/api/me":
            user = self._current_user()
            if not user:
                self._send_json({"authenticated": False}, 401)
            else:
                self._send_json({"authenticated": True, "user": user})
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

            if path == "/api/prefs":
                self._send_json(load_prefs())
                return

            if path == "/api/status":
                inputs = []
                subs = []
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
                self._send_json({
                    "tuners": inputs,
                    "tuner_count": len(inputs) if inputs else 4,
                    "subscriptions": subs,
                    "disk": get_disk_status(),
                    "postproc": parse_postproc_status(),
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
                if qs.get("download", ["0"])[0] == "1":
                    pass
                req = urllib.request.Request(f"{TVH_URL}{target}", headers=headers)
                opener = get_tvh_admin_opener() or urllib.request.build_opener()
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
        path = urllib.parse.urlparse(self.path).path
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
                    cookie = f"{COOKIE_NAME}={tok}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Lax{sec}"
                    self._send_json({"ok": True, "user": u}, 200, [("Set-Cookie", cookie)])
                else:
                    fails.append(now)
                    _FAILED_LOGINS[ip] = fails
                    self._send_json({"error": "Invalid username or password"}, 401)
                return

            if path == "/api/logout":
                cookie = f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
                self._send_json({"ok": True}, 200, [("Set-Cookie", cookie)])
                return

            if not self._current_user():
                self._send_json({"error": "Unauthorized"}, 401)
                return

            if path == "/api/prefs":
                prefs = load_prefs()
                if "favorites" in body and isinstance(body["favorites"], list):
                    prefs["favorites"] = [str(x) for x in body["favorites"]]
                save_prefs(prefs)
                self._send_json({"ok": True, "prefs": prefs})
                return

            if path == "/api/epg/sync":
                dbs = [p for p in glob.glob(PLEX_DB_GLOB) if not p.endswith("-wal") and not p.endswith("-shm")]
                if not dbs:
                    self._send_json({"error": "Plex EPG database not found"}, 404)
                    return
                dbs.sort(key=lambda p: os.path.getsize(p), reverse=True)
                res = subprocess.run(
                    [
                        "python3",
                        EXPORT_SCRIPT,
                        "--db", dbs[0],
                        "--out", XMLTV_OUT,
                        "--sock", XMLTV_SOCK,
                        "--tvh-url", TVH_URL,
                        "--passwd-glob", PASSWD_GLOB,
                        "--push",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if res.returncode != 0:
                    self._send_json({"error": (res.stderr or res.stdout or "Sync failed").strip()}, 500)
                    return
                self._send_json({"ok": True, "output": res.stdout.strip()})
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
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Tvheadend DVR UI listening on 0.0.0.0:{PORT} -> {TVH_URL}", flush=True)
    server.serve_forever()

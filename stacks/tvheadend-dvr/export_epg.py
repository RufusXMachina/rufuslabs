#!/usr/bin/env python3
"""Export EPG from Plex DB, Jellyfin API, or Emby API to XMLTV and push/auto-map into Tvheadend."""

import argparse
import base64
import glob
import json
import os
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

DEFAULT_DB_GLOB = os.environ.get(
    "PLEX_DB_GLOB",
    "/plex-db/tv.plex.providers.epg.cloud-*.db",
)
DEFAULT_OUT = os.environ.get("XMLTV_OUT", "/tvh-xmltv/guide.xml")
DEFAULT_SOCK = os.environ.get("XMLTV_SOCK", "/tvh-epggrab/xmltv.sock")
DEFAULT_TVH_URL = os.environ.get("TVH_URL", "http://127.0.0.1:9981")
DEFAULT_PASSWD_GLOB = os.environ.get("TVH_PASSWD_GLOB", "/tvh-passwd/*")


def fmt_xmltv_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def parse_iso_ts(val: str) -> int | None:
    if not val:
        return None
    s = val.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return None


def indent_xml(elem: ET.Element, level: int = 0) -> None:
    i = "\n" + level * "  "
    if len(elem):
        if not elem.text or not elem.text.strip():
            elem.text = i + "  "
        for child in elem:
            indent_xml(child, level + 1)
        if not elem.tail or not elem.tail.strip():
            elem.tail = i
    else:
        if level and (not elem.tail or not elem.tail.strip()):
            elem.tail = i


def find_plex_db(pattern: str) -> str:
    candidates = [
        p for p in glob.glob(pattern)
        if not p.endswith("-wal") and not p.endswith("-shm")
    ]
    if not candidates:
        raise FileNotFoundError(f"No Plex EPG database found matching: {pattern}")
    candidates.sort(key=lambda p: os.path.getsize(p), reverse=True)
    return candidates[0]


def build_xmltv_from_plex(db_path: str, lookback_sec: int = 7200) -> tuple[bytes, dict]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    cur = conn.cursor()

    channels = {}
    for tag_id, tag_text, extra_json, thumb_url in cur.execute(
        """
        SELECT DISTINCT t.id, t.tag, t.extra_data, t.user_thumb_url
        FROM media_items mi
        JOIN tags t ON t.id = mi.channel_id
        WHERE t.tag_type = 310
        ORDER BY t.tag
        """
    ):
        vcn, callsign = "", ""
        if extra_json:
            try:
                ex = json.loads(extra_json)
                vcn = str(ex.get("at:channelVcn") or "").strip()
                callsign = str(ex.get("at:channelCallSign") or "").strip()
            except Exception:
                pass
        if not vcn and tag_text:
            vcn = tag_text.split()[0].strip()
        xml_id = f"plex.{vcn}" if vcn else f"plex.tag.{tag_id}"
        channels[tag_id] = {
            "id": xml_id,
            "vcn": vcn,
            "callsign": callsign,
            "label": tag_text or xml_id,
            "icon": thumb_url or "",
        }

    genres_by_meta: dict[int, list[str]] = {}
    for meta_id, genre in cur.execute(
        """
        SELECT tg.metadata_item_id, t.tag
        FROM taggings tg
        JOIN tags t ON t.id = tg.tag_id
        WHERE t.tag_type = 1 AND t.tag IS NOT NULL AND t.tag != ''
        ORDER BY tg.id
        """
    ):
        lst = genres_by_meta.setdefault(meta_id, [])
        if genre not in lst:
            lst.append(genre)

    root = ET.Element("tv", {"source-info-name": "Plex EPG", "generator-info-name": "export_epg.py"})
    for ch in channels.values():
        ch_el = ET.SubElement(root, "channel", {"id": ch["id"]})
        ET.SubElement(ch_el, "display-name").text = ch["vcn"]
        if ch["callsign"]:
            ET.SubElement(ch_el, "display-name").text = ch["callsign"]
        ET.SubElement(ch_el, "display-name").text = ch["label"]
        if ch["icon"]:
            ET.SubElement(ch_el, "icon", {"src": ch["icon"]})

    cutoff = int(time.time()) - lookback_sec
    rows = cur.execute(
        """
        SELECT mi.channel_id, mi.begins_at, mi.ends_at, mi.extra_data, m.id, m.metadata_type, m.title, m."index",
               m.summary, m.year, m.originally_available_at, m.content_rating,
               p.id, p.metadata_type, p.title, p."index", gp.id, gp.metadata_type, gp.title
        FROM media_items mi
        JOIN metadata_items m ON m.id = mi.metadata_item_id
        LEFT JOIN metadata_items p ON p.id = m.parent_id
        LEFT JOIN metadata_items gp ON gp.id = p.parent_id
        WHERE mi.ends_at >= ?
        ORDER BY mi.channel_id, mi.begins_at
        """,
        (cutoff,),
    )

    prog_count, min_start, max_stop = 0, None, None
    for row in rows:
        (
            channel_id, begins_at, ends_at, mi_extra, m_id, m_type, m_title, m_index, m_summary,
            m_year, m_orig_avail, m_rating, p_id, p_type, p_title, p_index, gp_id, gp_type, gp_title,
        ) = row
        ch = channels.get(channel_id)
        if not ch or not begins_at or not ends_at or ends_at <= begins_at:
            continue
        min_start = begins_at if min_start is None else min(min_start, begins_at)
        max_stop = ends_at if max_stop is None else max(max_stop, ends_at)

        prog_el = ET.SubElement(
            root, "programme",
            {"start": fmt_xmltv_time(int(begins_at)), "stop": fmt_xmltv_time(int(ends_at)), "channel": ch["id"]},
        )
        if m_type == 4:
            if gp_title:
                show_title, show_meta_id = gp_title, gp_id
            elif p_type == 2 and p_title:
                show_title, show_meta_id = p_title, p_id
            else:
                show_title, show_meta_id = m_title or "Unknown Program", m_id
            ET.SubElement(prog_el, "title", {"lang": "en"}).text = show_title
            if m_title and m_title != show_title:
                ET.SubElement(prog_el, "sub-title", {"lang": "en"}).text = m_title

            season_num = p_index if (p_type == 3 and isinstance(p_index, int) and p_index > 0) else None
            ep_num = m_index if (isinstance(m_index, int) and m_index > 0) else None
            if season_num is not None or ep_num is not None:
                s_part = str(season_num - 1) if season_num is not None else ""
                e_part = str(ep_num - 1) if ep_num is not None else ""
                ET.SubElement(prog_el, "episode-num", {"system": "xmltv_ns"}).text = f"{s_part}.{e_part}."
                if season_num is not None and ep_num is not None:
                    ET.SubElement(prog_el, "episode-num", {"system": "onscreen"}).text = f"S{season_num:02d}E{ep_num:02d}"
                elif ep_num is not None:
                    ET.SubElement(prog_el, "episode-num", {"system": "onscreen"}).text = f"E{ep_num:02d}"
            genres = genres_by_meta.get(show_meta_id) or genres_by_meta.get(m_id) or []
        else:
            ET.SubElement(prog_el, "title", {"lang": "en"}).text = m_title or "Unknown Program"
            genres = list(genres_by_meta.get(m_id) or [])
            if m_type == 1 and "Movie" not in genres and "Movies" not in genres:
                genres.insert(0, "Movie")
            if m_year:
                ET.SubElement(prog_el, "date").text = str(m_year)

        if m_summary:
            ET.SubElement(prog_el, "desc", {"lang": "en"}).text = m_summary
        for g in genres[:4]:
            ET.SubElement(prog_el, "category", {"lang": "en"}).text = g
        is_premiere = False
        if mi_extra:
            try:
                is_premiere = str(json.loads(mi_extra).get("at:premiere") or "") == "1"
            except Exception:
                pass

        has_past_orig = isinstance(m_orig_avail, (int, float)) and m_orig_avail < (begins_at - 43200)
        is_live_news_or_sports = bool(genres) and genres[0] in ("News", "Sports")
        is_paid_prog = (m_title or "") == "Paid Programming" or (gp_title or "") == "Paid Programming"

        if is_premiere:
            ET.SubElement(prog_el, "new")
        elif has_past_orig:
            try:
                orig_str = datetime.fromtimestamp(int(m_orig_avail), tz=timezone.utc).strftime("%Y%m%d%H%M%S +0000")
                ET.SubElement(prog_el, "previously-shown", {"start": orig_str})
            except Exception:
                ET.SubElement(prog_el, "previously-shown")
        elif m_type == 4 and not is_live_news_or_sports and not is_paid_prog:
            ET.SubElement(prog_el, "previously-shown")
        elif m_type == 1 and isinstance(m_year, int) and m_year < datetime.fromtimestamp(int(begins_at), tz=timezone.utc).year:
            ET.SubElement(prog_el, "previously-shown")
        if m_rating:
            r_el = ET.SubElement(prog_el, "rating", {"system": "VCHIP"})
            ET.SubElement(r_el, "value").text = str(m_rating)
        prog_count += 1

    conn.close()
    indent_xml(root)
    xml_bytes = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8") + b"\n"
    return xml_bytes, {"channels": len(channels), "programmes": prog_count, "min_start": min_start, "max_stop": max_stop}


def _media_api_get(base_url: str, api_key: str, path: str, params: dict | None = None) -> dict:
    url = base_url.rstrip("/") + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url,
        headers={
            "X-Emby-Token": api_key,
            "Authorization": f'MediaBrowser Token="{api_key}"',
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8"))


def build_xmltv_from_media_server(kind: str, base_url: str, api_key: str, lookback_sec: int = 7200) -> tuple[bytes, dict]:
    """Build XMLTV from Jellyfin or Emby Live TV REST API (/LiveTv/Channels & /LiveTv/Programs)."""
    prefix = ""
    try:
        ch_data = _media_api_get(base_url, api_key, "/LiveTv/Channels", {"EnableImages": "true", "Limit": "1000"})
    except urllib.error.HTTPError as e:
        if kind == "emby" and e.code == 404:
            prefix = "/emby"
            ch_data = _media_api_get(base_url, api_key, f"{prefix}/LiveTv/Channels", {"EnableImages": "true", "Limit": "1000"})
        else:
            raise

    ch_items = ch_data.get("Items", [])
    channels = {}
    for ch in ch_items:
        cid = str(ch.get("Id") or "")
        num = str(ch.get("ChannelNumber") or ch.get("Number") or "").strip()
        name = str(ch.get("Name") or num or cid).strip()
        if not cid or not num:
            continue
        xml_id = f"{kind}.{num}"
        icon = ""
        if ch.get("ImageTags", {}).get("Primary"):
            icon = f"{base_url.rstrip('/')}{prefix}/Items/{cid}/Images/Primary?api_key={urllib.parse.quote(api_key)}"
        channels[cid] = {"id": xml_id, "num": num, "name": name, "icon": icon}

    now_dt = datetime.now(timezone.utc)
    min_start_dt = (now_dt - timedelta(seconds=lookback_sec)).strftime("%Y-%m-%dT%H:%M:%SZ")
    max_end_dt = (now_dt + timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ")

    programs = []
    start_idx = 0
    page_size = 1000
    while True:
        pdata = _media_api_get(
            base_url,
            api_key,
            f"{prefix}/LiveTv/Programs",
            {
                "MinEndDate": min_start_dt,
                "MaxStartDate": max_end_dt,
                "Fields": "Overview,Genres,OfficialRating,OriginalAirDate,IsRepeat,IsPremiere,IsLive,IsSeries,IsMovie,IsSports,IsNews,EpisodeTitle",
                "StartIndex": str(start_idx),
                "Limit": str(page_size),
            },
        )
        items = pdata.get("Items", [])
        programs.extend(items)
        total = int(pdata.get("TotalRecordCount") or len(programs))
        start_idx += len(items)
        if not items or start_idx >= total:
            break

    root = ET.Element("tv", {"source-info-name": f"{kind.title()} Live TV", "generator-info-name": "export_epg.py"})
    for ch in channels.values():
        ch_el = ET.SubElement(root, "channel", {"id": ch["id"]})
        ET.SubElement(ch_el, "display-name").text = ch["num"]
        ET.SubElement(ch_el, "display-name").text = ch["name"]
        if ch["icon"]:
            ET.SubElement(ch_el, "icon", {"src": ch["icon"]})

    prog_count, min_start, max_stop = 0, None, None
    for p in programs:
        cid = str(p.get("ChannelId") or "")
        ch = channels.get(cid)
        s_ts = parse_iso_ts(p.get("StartDate", ""))
        e_ts = parse_iso_ts(p.get("EndDate", ""))
        if not ch or not s_ts or not e_ts or e_ts <= s_ts:
            continue
        min_start = s_ts if min_start is None else min(min_start, s_ts)
        max_stop = e_ts if max_stop is None else max(max_stop, e_ts)

        prog_el = ET.SubElement(
            root, "programme",
            {"start": fmt_xmltv_time(s_ts), "stop": fmt_xmltv_time(e_ts), "channel": ch["id"]},
        )

        is_series = bool(p.get("IsSeries") or p.get("SeriesName"))
        title = p.get("SeriesName") or p.get("Name") or "Unknown Program"
        sub = p.get("EpisodeTitle") or (p.get("Name") if p.get("SeriesName") else "")
        ET.SubElement(prog_el, "title", {"lang": "en"}).text = title
        if sub and sub != title:
            ET.SubElement(prog_el, "sub-title", {"lang": "en"}).text = sub

        s_num = p.get("ParentIndexNumber")
        e_num = p.get("IndexNumber")
        if is_series and (isinstance(s_num, int) and s_num > 0 or isinstance(e_num, int) and e_num > 0):
            s_part = str(s_num - 1) if isinstance(s_num, int) and s_num > 0 else ""
            e_part = str(e_num - 1) if isinstance(e_num, int) and e_num > 0 else ""
            ET.SubElement(prog_el, "episode-num", {"system": "xmltv_ns"}).text = f"{s_part}.{e_part}."
            if isinstance(s_num, int) and s_num > 0 and isinstance(e_num, int) and e_num > 0:
                ET.SubElement(prog_el, "episode-num", {"system": "onscreen"}).text = f"S{s_num:02d}E{e_num:02d}"

        if p.get("Overview"):
            ET.SubElement(prog_el, "desc", {"lang": "en"}).text = p["Overview"]

        genres = list(p.get("Genres") or [])
        if p.get("IsMovie") and "Movie" not in genres:
            genres.insert(0, "Movie")
        if p.get("IsSports") and "Sports" not in genres:
            genres.insert(0, "Sports")
        if p.get("IsNews") and "News" not in genres:
            genres.insert(0, "News")
        for g in genres[:4]:
            ET.SubElement(prog_el, "category", {"lang": "en"}).text = g

        if p.get("IsPremiere") or p.get("IsNew") or (p.get("IsLive") and not p.get("IsRepeat")):
            ET.SubElement(prog_el, "new")
        elif p.get("IsRepeat"):
            orig_ts = parse_iso_ts(str(p.get("OriginalAirDate") or ""))
            if orig_ts:
                ET.SubElement(prog_el, "previously-shown", {"start": fmt_xmltv_time(orig_ts)})
            else:
                ET.SubElement(prog_el, "previously-shown")

        if p.get("OfficialRating"):
            r_el = ET.SubElement(prog_el, "rating", {"system": "VCHIP"})
            ET.SubElement(r_el, "value").text = str(p["OfficialRating"])

        prog_count += 1

    indent_xml(root)
    xml_bytes = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8") + b"\n"
    return xml_bytes, {"channels": len(channels), "programmes": prog_count, "min_start": min_start, "max_stop": max_stop}


def push_xmltv_socket(sock_path: str, xml_bytes: bytes) -> None:
    if not os.path.exists(sock_path):
        raise FileNotFoundError(f"XMLTV socket not found: {sock_path}")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(30)
        s.connect(sock_path)
        s.sendall(xml_bytes)


def get_tvh_admin_opener(tvh_url: str, tvh_user: str = "", tvh_pass: str = "", passwd_glob: str = DEFAULT_PASSWD_GLOB) -> urllib.request.OpenerDirector | None:
    user = tvh_user or os.environ.get("TVH_USER", "")
    pw = tvh_pass or os.environ.get("TVH_PASS", "")
    if not pw:
        for path in glob.glob(passwd_glob):
            if path.endswith(".bak"):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("enabled") and (not user or data.get("username") == user):
                    raw = base64.b64decode(data.get("password2", "")).decode("utf-8", errors="ignore")
                    if raw.startswith("TVHeadend-Hide-"):
                        user = data.get("username")
                        pw = raw[len("TVHeadend-Hide-"):]
                        break
            except Exception:
                continue
    if not user or not pw:
        return None
    pm = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    pm.add_password(None, tvh_url, user, pw)
    return urllib.request.build_opener(
        urllib.request.HTTPDigestAuthHandler(pm),
        urllib.request.HTTPBasicAuthHandler(pm),
    )


def ensure_xmltv_priority(opener, tvh_url: str) -> None:
    with opener.open(f"{tvh_url}/api/epggrab/module/list", timeout=15) as r:
        mods = json.loads(r.read().decode("utf-8")).get("entries", [])
    xmltv_uuid = None
    max_ota_prio = 0
    xmltv_prio = 0
    for m in mods:
        if m.get("status") != "epggrabmodEnabled":
            continue
        with opener.open(f"{tvh_url}/api/idnode/load?uuid={m['uuid']}", timeout=15) as r:
            entries = json.loads(r.read().decode("utf-8")).get("entries", [])
        if not entries:
            continue
        params = {p["id"]: p.get("value") for p in entries[0].get("params", [])}
        prio = int(params.get("priority") or 0)
        if m.get("title") == "External: XMLTV":
            xmltv_uuid = m["uuid"]
            xmltv_prio = prio
        elif str(params.get("type")) == "Over-the-air" and prio > max_ota_prio:
            max_ota_prio = prio
    if xmltv_uuid and xmltv_prio <= max_ota_prio:
        new_prio = max(10, max_ota_prio + 1)
        payload = urllib.parse.urlencode({"node": json.dumps({"uuid": xmltv_uuid, "priority": new_prio})}).encode("utf-8")
        req = urllib.request.Request(f"{tvh_url}/api/idnode/save", data=payload, method="POST")
        opener.open(req, timeout=15).read()


def auto_map_xmltv_channels(tvh_url: str, tvh_user: str = "", tvh_pass: str = "", passwd_glob: str = DEFAULT_PASSWD_GLOB) -> int:
    opener = get_tvh_admin_opener(tvh_url, tvh_user, tvh_pass, passwd_glob)
    if opener is None:
        return 0
    try:
        ensure_xmltv_priority(opener, tvh_url)
    except Exception:
        pass

    with opener.open(f"{tvh_url}/api/channel/grid?limit=1000", timeout=15) as r:
        tvh_channels = json.loads(r.read().decode("utf-8")).get("entries", [])

    num_to_ch = {}
    for ch in sorted(tvh_channels, key=lambda c: (0 if c.get("enabled") else 1)):
        num = str(ch.get("number") or "").strip()
        if num and num not in num_to_ch:
            num_to_ch[num] = (ch["uuid"], ch.get("name", ""))

    with opener.open(f"{tvh_url}/api/epggrab/channel/grid?limit=1000", timeout=15) as r:
        epg_channels = json.loads(r.read().decode("utf-8")).get("entries", [])

    updates = []
    for ech in epg_channels:
        xml_id = str(ech.get("id") or "")
        matched_prefix = next((p for p in ("plex.", "jellyfin.", "emby.") if xml_id.startswith(p)), None)
        if not matched_prefix or ech.get("channels"):
            continue
        vcn = xml_id[len(matched_prefix):]
        if vcn not in num_to_ch:
            continue
        tvh_uuid, tvh_name = num_to_ch[vcn]
        updates.append({"uuid": ech["uuid"], "channels": [tvh_uuid], "_label": f"{xml_id} -> {vcn} {tvh_name}"})

    if not updates:
        return 0

    payload = urllib.parse.urlencode(
        {"node": json.dumps([{"uuid": u["uuid"], "channels": u["channels"]} for u in updates])}
    ).encode("utf-8")
    req = urllib.request.Request(f"{tvh_url}/api/idnode/save", data=payload, method="POST")
    with opener.open(req, timeout=15) as r:
        if r.status != 200:
            raise RuntimeError(f"/api/idnode/save returned HTTP {r.status}")

    for u in updates:
        print(f"Auto-mapped {u['_label']}")
    return len(updates)


def main() -> int:
    ap = argparse.ArgumentParser(description="Export Plex/Jellyfin/Emby EPG to XMLTV and push to Tvheadend")
    ap.add_argument("--source", choices=["auto", "plex", "jellyfin", "emby"], default="auto")
    ap.add_argument("--db", default="", help="Path to Plex EPG sqlite DB")
    ap.add_argument("--jellyfin-url", default=os.environ.get("JELLYFIN_URL", ""))
    ap.add_argument("--jellyfin-key", default=os.environ.get("JELLYFIN_API_KEY", ""))
    ap.add_argument("--emby-url", default=os.environ.get("EMBY_URL", ""))
    ap.add_argument("--emby-key", default=os.environ.get("EMBY_API_KEY", ""))
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--sock", default=DEFAULT_SOCK)
    ap.add_argument("--tvh-url", default=DEFAULT_TVH_URL)
    ap.add_argument("--tvh-user", default=os.environ.get("TVH_USER", ""))
    ap.add_argument("--tvh-pass", default=os.environ.get("TVH_PASS", ""))
    ap.add_argument("--passwd-glob", default=DEFAULT_PASSWD_GLOB)
    ap.add_argument("--push", action="store_true")
    args = ap.parse_args()

    source = args.source
    if source == "auto":
        if args.db or [p for p in glob.glob(DEFAULT_DB_GLOB) if not p.endswith(("-wal", "-shm"))]:
            source = "plex"
        elif args.jellyfin_url and args.jellyfin_key:
            source = "jellyfin"
        elif args.emby_url and args.emby_key:
            source = "emby"
        else:
            raise RuntimeError("No EPG source configured (Plex DB, Jellyfin API, or Emby API).")

    if source == "plex":
        db_path = args.db or find_plex_db(DEFAULT_DB_GLOB)
        xml_bytes, stats = build_xmltv_from_plex(db_path)
    elif source == "jellyfin":
        if not args.jellyfin_url or not args.jellyfin_key:
            raise RuntimeError("JELLYFIN_URL and JELLYFIN_API_KEY are required for jellyfin source.")
        xml_bytes, stats = build_xmltv_from_media_server("jellyfin", args.jellyfin_url, args.jellyfin_key)
    else:
        if not args.emby_url or not args.emby_key:
            raise RuntimeError("EMBY_URL and EMBY_API_KEY are required for emby source.")
        xml_bytes, stats = build_xmltv_from_media_server("emby", args.emby_url, args.emby_key)

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    tmp_path = f"{args.out}.tmp"
    with open(tmp_path, "wb") as f:
        f.write(xml_bytes)
    os.replace(tmp_path, args.out)

    days = 0.0
    if stats["min_start"] and stats["max_stop"]:
        days = (stats["max_stop"] - stats["min_start"]) / 86400.0
    print(
        f"[{source.upper()}] Exported {stats['programmes']} programmes across {stats['channels']} channels "
        f"({days:.1f} days, {len(xml_bytes)} bytes) -> {args.out}"
    )

    if args.push:
        push_xmltv_socket(args.sock, xml_bytes)
        print(f"Pushed {len(xml_bytes)} bytes to {args.sock}")
        time.sleep(2)
        mapped = auto_map_xmltv_channels(args.tvh_url, args.tvh_user, args.tvh_pass, args.passwd_glob)
        if mapped > 0:
            push_xmltv_socket(args.sock, xml_bytes)
            print(f"Re-pushed {len(xml_bytes)} bytes to populate {mapped} newly mapped channel(s)")

    return 0


if __name__ == "__main__":
    sys.exit(main())

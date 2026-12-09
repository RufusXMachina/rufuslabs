#!/usr/bin/env python3
"""Export Plex Gracenote EPG SQLite DB to XMLTV, push to Tvheadend xmltv.sock, and auto-map new plex.<channel> entries."""

import argparse
import base64
import glob
import json
import os
import socket
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

DEFAULT_DB_GLOB = (
    "/opt/stacks/plex/config/Library/Application Support/"
    "Plex Media Server/Plug-in Support/Databases/tv.plex.providers.epg.cloud-*.db"
)
DEFAULT_OUT = "/opt/stacks/tvheadend/XMLTV/guide.xml"
DEFAULT_SOCK = "/opt/stacks/tvheadend/config/epggrab/xmltv.sock"
DEFAULT_TVH_URL = "http://10.0.0.31:9981"
DEFAULT_PASSWD_GLOB = "/opt/stacks/tvheadend/config/passwd/*"


def find_epg_db(pattern: str) -> str:
    candidates = [
        p for p in glob.glob(pattern)
        if not p.endswith("-wal") and not p.endswith("-shm")
    ]
    if not candidates:
        raise FileNotFoundError(f"No Plex EPG database found matching: {pattern}")
    candidates.sort(key=lambda p: os.path.getsize(p), reverse=True)
    return candidates[0]


def fmt_xmltv_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d%H%M%S +0000")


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


def build_xmltv(db_path: str, lookback_sec: int = 7200) -> tuple[bytes, dict]:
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
        vcn = ""
        callsign = ""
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

    root = ET.Element(
        "tv",
        {
            "source-info-name": "Plex Gracenote EPG",
            "generator-info-name": "export-plex-epg.py",
        },
    )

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
        SELECT
            mi.channel_id,
            mi.begins_at,
            mi.ends_at,
            mi.extra_data,
            m.id,
            m.metadata_type,
            m.title,
            m."index",
            m.summary,
            m.year,
            m.originally_available_at,
            m.content_rating,
            p.id,
            p.metadata_type,
            p.title,
            p."index",
            gp.id,
            gp.metadata_type,
            gp.title
        FROM media_items mi
        JOIN metadata_items m ON m.id = mi.metadata_item_id
        LEFT JOIN metadata_items p ON p.id = m.parent_id
        LEFT JOIN metadata_items gp ON gp.id = p.parent_id
        WHERE mi.ends_at >= ?
        ORDER BY mi.channel_id, mi.begins_at
        """,
        (cutoff,),
    )

    prog_count = 0
    min_start = None
    max_stop = None
    for row in rows:
        (
            channel_id,
            begins_at,
            ends_at,
            mi_extra,
            m_id,
            m_type,
            m_title,
            m_index,
            m_summary,
            m_year,
            m_orig_avail,
            m_rating,
            p_id,
            p_type,
            p_title,
            p_index,
            gp_id,
            gp_type,
            gp_title,
        ) = row

        ch = channels.get(channel_id)
        if not ch or not begins_at or not ends_at or ends_at <= begins_at:
            continue

        if min_start is None or begins_at < min_start:
            min_start = begins_at
        if max_stop is None or ends_at > max_stop:
            max_stop = ends_at

        prog_el = ET.SubElement(
            root,
            "programme",
            {
                "start": fmt_xmltv_time(int(begins_at)),
                "stop": fmt_xmltv_time(int(ends_at)),
                "channel": ch["id"],
            },
        )

        if m_type == 4:
            if gp_title:
                show_title = gp_title
                show_meta_id = gp_id
            elif p_type == 2 and p_title:
                show_title = p_title
                show_meta_id = p_id
            else:
                show_title = m_title or "Unknown Program"
                show_meta_id = m_id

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
                is_premiere = str(json.loads(mi_extra).get('at:premiere') or '') == '1'
            except Exception:
                pass

        has_past_orig = isinstance(m_orig_avail, (int, float)) and m_orig_avail < (begins_at - 43200)
        is_live_news_or_sports = bool(genres) and genres[0] in ('News', 'Sports')
        is_paid_prog = (m_title or '') == 'Paid Programming' or (gp_title or '') == 'Paid Programming'

        if is_premiere:
            ET.SubElement(prog_el, 'new')
        elif has_past_orig:
            try:
                orig_str = datetime.fromtimestamp(int(m_orig_avail), tz=timezone.utc).strftime('%Y%m%d%H%M%S +0000')
                ET.SubElement(prog_el, 'previously-shown', {'start': orig_str})
            except Exception:
                ET.SubElement(prog_el, 'previously-shown')
        elif m_type == 4 and not is_live_news_or_sports and not is_paid_prog:
            ET.SubElement(prog_el, 'previously-shown')
        elif m_type == 1 and isinstance(m_year, int) and m_year < datetime.fromtimestamp(int(begins_at), tz=timezone.utc).year:
            ET.SubElement(prog_el, 'previously-shown')

        if m_rating:
            r_el = ET.SubElement(prog_el, "rating", {"system": "VCHIP"})
            ET.SubElement(r_el, "value").text = str(m_rating)

        prog_count += 1

    conn.close()
    indent_xml(root)
    xml_bytes = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8") + b"\n"
    stats = {
        "channels": len(channels),
        "programmes": prog_count,
        "min_start": min_start,
        "max_stop": max_stop,
    }
    return xml_bytes, stats


def push_xmltv_socket(sock_path: str, xml_bytes: bytes) -> None:
    if not os.path.exists(sock_path):
        raise FileNotFoundError(f"XMLTV socket not found: {sock_path}")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(30)
        s.connect(sock_path)
        s.sendall(xml_bytes)


def get_tvh_admin_opener(tvh_url: str, username: str = "steve", passwd_glob: str = DEFAULT_PASSWD_GLOB) -> urllib.request.OpenerDirector | None:
    password = None
    for path in glob.glob(passwd_glob):
        if path.endswith(".bak"):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("username") == username and data.get("enabled"):
                raw = base64.b64decode(data.get("password2", "")).decode("utf-8", errors="ignore")
                if raw.startswith("TVHeadend-Hide-"):
                    password = raw[len("TVHeadend-Hide-"):]
                    break
        except Exception:
            continue
    if not password:
        return None
    pm = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    pm.add_password(None, tvh_url, username, password)
    return urllib.request.build_opener(
        urllib.request.HTTPDigestAuthHandler(pm),
        urllib.request.HTTPBasicAuthHandler(pm),
    )


def auto_map_plex_channels(tvh_url: str = DEFAULT_TVH_URL, passwd_glob: str = DEFAULT_PASSWD_GLOB) -> int:
    opener = get_tvh_admin_opener(tvh_url, passwd_glob=passwd_glob)
    if opener is None:
        print("Auto-map skipped: Tvheadend admin credentials not found.")
        return 0

    with opener.open(f"{tvh_url}/api/channel/grid?limit=1000", timeout=15) as r:
        tvh_channels = json.loads(r.read().decode("utf-8")).get("entries", [])

    # Prefer enabled channels if duplicate numbers exist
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
        if not xml_id.startswith("plex."):
            continue
        if ech.get("channels"):
            continue
        vcn = xml_id[len("plex."):]
        if vcn not in num_to_ch:
            print(f"Auto-map warning: no Tvheadend channel matching number {vcn} (XMLTV id {xml_id})")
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
    ap = argparse.ArgumentParser(description="Export Plex EPG SQLite DB to XMLTV")
    ap.add_argument("--db", default="", help="Path to Plex EPG sqlite DB")
    ap.add_argument("--out", default=DEFAULT_OUT, help="Output guide.xml path")
    ap.add_argument("--sock", default=DEFAULT_SOCK, help="Tvheadend xmltv.sock path")
    ap.add_argument("--tvh-url", default=DEFAULT_TVH_URL, help="Tvheadend base URL")
    ap.add_argument("--passwd-glob", default=DEFAULT_PASSWD_GLOB, help="Tvheadend passwd files glob")
    ap.add_argument("--push", action="store_true", help="Push XMLTV to Tvheadend xmltv.sock and auto-map new channels")
    args = ap.parse_args()

    db_path = args.db or find_epg_db(DEFAULT_DB_GLOB)
    xml_bytes, stats = build_xmltv(db_path)

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    tmp_path = f"{args.out}.tmp"
    with open(tmp_path, "wb") as f:
        f.write(xml_bytes)
    os.replace(tmp_path, args.out)

    days = 0.0
    if stats["min_start"] and stats["max_stop"]:
        days = (stats["max_stop"] - stats["min_start"]) / 86400.0
    print(
        f"Exported {stats['programmes']} programmes across {stats['channels']} channels "
        f"({days:.1f} days, {len(xml_bytes)} bytes) -> {args.out}"
    )

    if args.push:
        push_xmltv_socket(args.sock, xml_bytes)
        print(f"Pushed {len(xml_bytes)} bytes to {args.sock}")
        time.sleep(2)
        mapped = auto_map_plex_channels(args.tvh_url, passwd_glob=args.passwd_glob)
        if mapped > 0:
            push_xmltv_socket(args.sock, xml_bytes)
            print(f"Re-pushed {len(xml_bytes)} bytes to populate {mapped} newly mapped channel(s)")

    return 0


if __name__ == "__main__":
    sys.exit(main())

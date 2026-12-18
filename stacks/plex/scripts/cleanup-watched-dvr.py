#!/usr/bin/env python3
"""Delete watched TVHeadend .ts recordings from Plex TV library 3 days after being watched."""
import os
import sqlite3
import time
import urllib.request
import yaml

DB_PATH = "/opt/stacks/plex/config/Library/Application Support/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db"
KOMETA_CFG = "/opt/stacks/kometa/config/config.yml"
PLEX_URL = "http://127.0.0.1:32400"
DAYS_AFTER_WATCH = 3


def main():
    cutoff = int(time.time()) - (DAYS_AFTER_WATCH * 86400)
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    cur = conn.cursor()
    rows = cur.execute(
        """
        SELECT DISTINCT p.file, m.title, s.last_viewed_at
        FROM metadata_items m
        JOIN metadata_item_settings s ON s.guid = m.guid
        JOIN media_items mi ON mi.metadata_item_id = m.id
        JOIN media_parts p ON p.media_item_id = mi.id
        WHERE m.library_section_id = 2
          AND m.metadata_type = 4
          AND p.file LIKE '%.ts'
          AND s.view_count >= 1
          AND s.last_viewed_at IS NOT NULL
          AND s.last_viewed_at <= ?
        """,
        (cutoff,),
    ).fetchall()
    conn.close()

    deleted = 0
    for plex_file, title, last_viewed in rows:
        host_path = plex_file.replace("/data/", "/mnt/media/data/", 1)
        if os.path.isfile(host_path) and host_path.endswith(".ts"):
            os.remove(host_path)
            print(f"Deleted watched DVR recording: {host_path}")
            deleted += 1

    if deleted > 0:
        with open(KOMETA_CFG) as f:
            token = yaml.safe_load(f)["plex"]["token"]
        req = urllib.request.Request(
            f"{PLEX_URL}/library/sections/2/refresh",
            headers={"X-Plex-Token": token},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(f"Triggered Plex TV refresh (HTTP {resp.status}) after deleting {deleted} file(s).")
    else:
        print("No watched .ts DVR recordings older than 3 days to delete.")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Auto-apply custom Giggly Squad poster & art to new episodes in Plex YouTube library."""
import os
import sqlite3
import urllib.request
import yaml

PLEX_URL = "http://127.0.0.1:32400"
DB_PATH = "/opt/stacks/plex/config/Library/Application Support/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db"
KOMETA_CFG = "/opt/stacks/kometa/config/config.yml"
POSTER_PATHS = [
    "/mnt/media/data/youtube/Giggly Squad/poster.jpg",
    "/opt/stacks/plex/scripts/giggly-squad-poster.jpg",
]
ART_PATH = "/opt/stacks/plex/scripts/giggly-squad-art.jpg"
FOLDER_PREFIX = "/data/youtube/Giggly Squad/"


def get_token():
    with open(KOMETA_CFG) as f:
        return yaml.safe_load(f)["plex"]["token"]


def pick_file(paths):
    for p in paths:
        if os.path.isfile(p):
            return p
    return None


def post_image(token, path, img_path):
    with open(img_path, "rb") as f:
        data = f.read()
    req = urllib.request.Request(
        f"{PLEX_URL}{path}",
        data=data,
        method="POST",
        headers={"X-Plex-Token": token, "Content-Type": "image/jpeg"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status


def main():
    poster_file = pick_file(POSTER_PATHS)
    if not poster_file:
        return

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    cur = conn.cursor()
    rows = cur.execute(
        """
        SELECT DISTINCT m.id, m.title, m.user_thumb_url, m.user_art_url
        FROM metadata_items m
        JOIN media_items mi ON mi.metadata_item_id = m.id
        JOIN media_parts p ON p.media_item_id = mi.id
        WHERE m.library_section_id = 10
          AND p.file LIKE ?
        """,
        (FOLDER_PREFIX + "%",),
    ).fetchall()
    conn.close()

    token = None
    updated = 0
    for mid, title, thumb_url, art_url in rows:
        need_poster = not (thumb_url or "").startswith("upload://posters/")
        need_art = os.path.isfile(ART_PATH) and not (art_url or "").startswith("upload://art/")
        if not need_poster and not need_art:
            continue
        if token is None:
            token = get_token()
        if need_poster:
            post_image(token, f"/library/metadata/{mid}/posters", poster_file)
            print(f"Applied poster to {mid}: {title}")
            updated += 1
        if need_art:
            post_image(token, f"/library/metadata/{mid}/arts", ART_PATH)
            print(f"Applied art to {mid}: {title}")
            updated += 1

    if updated == 0:
        print("All Giggly Squad episodes already have custom poster and art.")


if __name__ == "__main__":
    main()

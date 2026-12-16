#!/bin/bash
# TVHeadend Post-Processing Script: Remux to MKV + Comskip Chapters + Organize & Refresh Plex/Jellyfin/Emby
exec >> /config/postproc.log 2>&1
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Starting post-processing for: $1 | title='$2' | sub='$3' | arg4='$4'"

REMUX_MKV="${REMUX_MKV:-true}"
RUN_COMSKIP="${RUN_COMSKIP:-true}"
KEEP_ORIGINAL="${KEEP_ORIGINAL:-false}"
ORGANIZE_SHOWS="${ORGANIZE_SHOWS:-true}"
TV_DEST_DIR="${TV_DEST_DIR:-/data/tv}"
COMSKIP_INI="${COMSKIP_INI:-/config/comskip/comskip.ini}"
PLEX_URL="${PLEX_URL:-http://10.0.0.31:32400}"
PLEX_TOKEN="${PLEX_TOKEN:-}"
PLEX_SECTION_ID="${PLEX_SECTION_ID:-2}"

INPUT_FILE="$1"
RAW_TITLE="$2"
RAW_SUB="$3"
RAW_EP="$4"

if [ -z "$INPUT_FILE" ] || [ ! -f "$INPUT_FILE" ]; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Error: File '$INPUT_FILE' not found!"
    exit 1
fi

sanitize() {
    echo "$1" | sed 's#[/:*?"<>|\\]# #g; s/  */ /g; s/^ //; s/ $//'
}

TITLE="$(sanitize "$RAW_TITLE")"
SUB="$(sanitize "$RAW_SUB")"
BASE_IN="$(basename "$INPUT_FILE")"
BASE_NOEXT="${BASE_IN%.*}"

if [ -z "$TITLE" ]; then
    TITLE="$(sanitize "${BASE_NOEXT%% - *}")"
    [ -z "$TITLE" ] && TITLE="TV Recordings"
fi

# Note: In Tvheadend postproc commands, %e passes the error status ("OK" on success), not episode.
# Extract valid SxxExx / date if provided, else parse SxxExx from Tvheadend's filename, else fall back to YYYY-MM-DD.
EP=""
if echo "$RAW_EP" | grep -qiE '^(S[0-9]+E[0-9]+|[0-9]{4}-[0-9]{2}-[0-9]{2})$'; then
    EP="$(sanitize "$RAW_EP" | tr 'se' 'SE')"
fi
if [ -z "$EP" ]; then
    EP="$(echo "$BASE_NOEXT" | grep -oiE 'S[0-9]{1,4}E[0-9]{1,4}' | head -n1 | tr 'se' 'SE')"
fi
if [ -z "$EP" ] && command -v python3 >/dev/null 2>&1; then
    EP="$(INPUT_LOOKUP="$INPUT_FILE" python3 - << 'PY'
import glob, json, os
from datetime import datetime

target = os.environ.get('INPUT_LOOKUP', '')
best = None
for path in glob.glob('/config/dvr/log/*'):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            d = json.load(f)
    except Exception:
        continue
    files = d.get('files') or []
    if any(isinstance(x, dict) and x.get('filename') == target for x in files):
        best = d
        break

if best:
    ep = best.get('episode') or {}
    snum = ep.get('snum')
    enum = ep.get('enum')
    if isinstance(snum, int) and snum > 0 and isinstance(enum, int) and enum > 0:
        print(f'S{snum:02d}E{enum:02d}')
    elif isinstance(best.get('start'), (int, float)) and best['start'] > 0:
        print(datetime.fromtimestamp(int(best['start'])).strftime('%Y-%m-%d'))
PY
)"
fi
if [ -z "$EP" ]; then
    BC_DATE="$(ffprobe -v quiet -show_entries format_tags=DATE_BROADCASTED -of default=nw=1:nk=1 "$INPUT_FILE" 2>/dev/null | grep -oE '^[0-9]{4}-[0-9]{2}-[0-9]{2}' | head -n1)"
    [ -n "$BC_DATE" ] && EP="$BC_DATE"
fi
if [ -z "$EP" ]; then
    EP="$(date '+%Y-%m-%d')"
fi

# Match existing Sonarr show folder in TV_DEST_DIR (e.g. "Late Night With Seth Meyers (2014)")
# and standardize episode numbering (SxxExx zero-padded) + subtitle length (max 90 chars) to match Sonarr.
SERIES_FOLDER="$TITLE"
if [ -d "$TV_DEST_DIR" ] && command -v python3 >/dev/null 2>&1; then
    MATCHED_FOLDER="$(TV_DEST_DIR="$TV_DEST_DIR" SHOW_TITLE="$TITLE" python3 - << 'PY'
import os, re
def norm(s):
    s = re.sub(r'\(\d{4}\)', '', s or '')
    return re.sub(r'[^a-z0-9]+', '', s.lower())
want = norm(os.environ.get('SHOW_TITLE', ''))
dest = os.environ.get('TV_DEST_DIR', '/data/tv')
if want and os.path.isdir(dest):
    cands = [d for d in sorted(os.listdir(dest)) if os.path.isdir(os.path.join(dest, d)) and norm(d) == want]
    if cands:
        # Prefer folder with (YYYY) year if multiple exist, matching Sonarr's {Series Title} ({Year})
        with_yr = [c for c in cands if re.search(r'\(\d{4}\)$', c)]
        print(with_yr[0] if with_yr else cands[0])
PY
)"
    [ -n "$MATCHED_FOLDER" ] && SERIES_FOLDER="$MATCHED_FOLDER"
fi

# Zero-pad SxxExx (e.g. S4E7 -> S04E07) to match Sonarr S{season:00}E{episode:00}
if echo "$EP" | grep -qiE '^S[0-9]+E[0-9]+$'; then
    S_NUM="$(echo "$EP" | sed -nE 's/^[Ss]([0-9]+)[Ee]([0-9]+)$//p')"
    E_NUM="$(echo "$EP" | sed -nE 's/^[Ss]([0-9]+)[Ee]([0-9]+)$//p')"
    EP="$(printf 'S%02dE%02d' "$((10#$S_NUM))" "$((10#$E_NUM))")"
fi

SUB_CLEAN="${SUB:0:90}"
OUT_NAME="$SERIES_FOLDER - $EP"
[ -n "$SUB_CLEAN" ] && OUT_NAME="$OUT_NAME - $SUB_CLEAN"

WORK_DIR="$(dirname "$INPUT_FILE")"
TARGET_FILE="$INPUT_FILE"

if [ "$REMUX_MKV" = "true" ]; then
    MKV_FILE="${WORK_DIR}/${OUT_NAME}.mkv"
    FMT="$(ffprobe -v error -show_entries format=format_name -of default=nw=1:nk=1 "$INPUT_FILE" 2>/dev/null)"
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Detected format: '$FMT'"

    if echo "$FMT" | grep -q "matroska"; then
        if [ "$INPUT_FILE" != "$MKV_FILE" ]; then
            mv -f "$INPUT_FILE" "$MKV_FILE"
        fi
        TARGET_FILE="$MKV_FILE"
    else
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] Remuxing to MKV: $MKV_FILE"
        if ffmpeg -y -i "$INPUT_FILE" -c copy -f matroska "$MKV_FILE"; then
            [ "$KEEP_ORIGINAL" != "true" ] && rm -f "$INPUT_FILE"
            TARGET_FILE="$MKV_FILE"
        else
            echo "[$(date '+%Y-%m-%d %H:%M:%S')] Remux failed, keeping original."
            exit 1
        fi
    fi
fi

if [ "$RUN_COMSKIP" = "true" ]; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Running Comskip on $TARGET_FILE..."
    comskip --ini="$COMSKIP_INI" --scf "$TARGET_FILE"

    SCF_FILE="${TARGET_FILE%.*}.scf"
    if [ -s "$SCF_FILE" ] && [ "${TARGET_FILE##*.}" = "mkv" ]; then
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] Injecting chapters from $SCF_FILE..."
        mkvpropedit "$TARGET_FILE" --chapters "$SCF_FILE"
    else
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] Notice: No commercials or chapters detected."
    fi
fi

if [ "$ORGANIZE_SHOWS" = "true" ]; then
    DEST_DIR="${TV_DEST_DIR%/}/${SERIES_FOLDER}"
    if echo "$EP" | grep -qiE '^S[0-9]+'; then
        SEASON_NUM="$(echo "$EP" | sed -nE 's/^[Ss]([0-9]+).*/\1/p')"
        if [ -n "$SEASON_NUM" ]; then
            SEASON_PAD="$(printf '%02d' "$((10#$SEASON_NUM))")"
            DEST_DIR="${DEST_DIR}/Season ${SEASON_PAD}"
        fi
    fi

    mkdir -p "$DEST_DIR"
    EXT="${TARGET_FILE##*.}"
    FINAL_PATH="${DEST_DIR}/${OUT_NAME}.${EXT}"
    if [ -e "$FINAL_PATH" ]; then
        FINAL_PATH="${DEST_DIR}/${OUT_NAME} ($(date '+%H-%M-%S')).${EXT}"
    fi
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Moving to $FINAL_PATH..."
    mv -f "$TARGET_FILE" "$FINAL_PATH"
    chmod 664 "$FINAL_PATH"
fi

BASE_T="${TARGET_FILE%.*}"
rm -f "${BASE_T}".edl "${BASE_T}".txt "${BASE_T}".log "${BASE_T}".vdr "${BASE_T}".scf "${BASE_T}".logo.txt

AUTO_MATCH_MEDIA="${AUTO_MATCH_MEDIA:-${PLEX_AUTO_MATCH:-true}}"

plex_auto_match() {
    local plex_url="$1"
    local plex_token="$2"
    local section_id="$3"
    local show_title="$4"

    [ -z "$plex_url" ] || [ -z "$plex_token" ] || [ -z "$show_title" ] && return 0
    curl -s "${plex_url%/}/library/sections/${section_id}/refresh?X-Plex-Token=${plex_token}" >/dev/null || true
    [ "$AUTO_MATCH_MEDIA" != "true" ] && return 0
    command -v python3 >/dev/null 2>&1 || return 0

    MEDIA_KIND="plex" MEDIA_URL="${plex_url%/}" MEDIA_TOKEN="$plex_token" MEDIA_SECTION="$section_id" SHOW_TITLE="$show_title" run_media_auto_match
}

jellyfin_emby_auto_match() {
    local kind="$1"
    local base_url="$2"
    local api_key="$3"
    local prefix="$4"
    local show_title="$5"

    [ -z "$base_url" ] || [ -z "$api_key" ] || [ -z "$show_title" ] && return 0
    curl -s -X POST "${base_url%/}${prefix}/Library/Refresh" -H "X-Emby-Token: ${api_key}" >/dev/null || true
    [ "$AUTO_MATCH_MEDIA" != "true" ] && return 0
    command -v python3 >/dev/null 2>&1 || return 0

    MEDIA_KIND="$kind" MEDIA_URL="${base_url%/}" MEDIA_TOKEN="$api_key" MEDIA_PREFIX="$prefix" SHOW_TITLE="$show_title" run_media_auto_match
}

run_media_auto_match() {
    python3 - << 'PY' || true
import json, os, re, time, urllib.parse, urllib.request

kind = os.environ["MEDIA_KIND"]
base = os.environ["MEDIA_URL"]
tok = os.environ["MEDIA_TOKEN"]
prefix = os.environ.get("MEDIA_PREFIX", "")
sec = os.environ.get("MEDIA_SECTION", "2")
title = os.environ["SHOW_TITLE"].strip()
retries = int(os.environ.get("MEDIA_MATCH_RETRIES", "12"))
delay = float(os.environ.get("MEDIA_MATCH_DELAY", "2.5"))

def norm(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())

def pick_match(results, key_name):
    wl = title.lower()
    for res in results:
        if (res.get(key_name) or "").strip().lower() == wl:
            return res
    wn = norm(title)
    if wn:
        for res in results:
            if norm(res.get(key_name)) == wn:
                return res
    return None

def http_req(url, method="GET", headers=None, body=None):
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}

if kind == "plex":
    def p_url(path):
        sep = "&" if "?" in path else "?"
        return f"{base}{path}{sep}X-Plex-Token={urllib.parse.quote(tok)}"
    target = None
    for _ in range(retries):
        time.sleep(delay)
        try:
            d = http_req(p_url(f"/library/sections/{sec}/all?type=2&title={urllib.parse.quote(title)}"))
        except Exception:
            continue
        for item in d.get("MediaContainer", {}).get("Metadata", []) or []:
            if (item.get("title") or "").strip().lower() == title.lower():
                target = item
                break
        if target is not None:
            break
    if not target:
        print(f"[plex-match] Show '{title}' not visible in section {sec} yet.")
        raise SystemExit(0)
    guid = target.get("guid") or ""
    rkey = target.get("ratingKey")
    if not guid.startswith("local://"):
        time.sleep(5)
        http_req(p_url(f"/library/metadata/{rkey}/refresh"), method="PUT")
        print(f"[plex-match] '{title}' (id={rkey}) already matched ({guid}); triggered metadata refresh for new episode.")
        raise SystemExit(0)
    mdata = http_req(p_url(f"/library/metadata/{rkey}/matches?manual=1&title={urllib.parse.quote(title)}"))
    chosen = pick_match(mdata.get("MediaContainer", {}).get("SearchResult", []) or [], "name")
    if not chosen:
        print(f"[plex-match] No confident agent match for '{title}' (id={rkey}); leaving untouched.")
        raise SystemExit(0)
    q = {"guid": chosen["guid"], "name": chosen.get("name") or title}
    if chosen.get("year"):
        q["year"] = str(chosen["year"])
    http_req(p_url(f"/library/metadata/{rkey}/match?{urllib.parse.urlencode(q)}"), method="PUT")
    http_req(p_url(f"/library/metadata/{rkey}/refresh"), method="PUT")
    print(f"[plex-match] Auto-matched '{title}' (id={rkey}) -> {chosen['guid']} ({chosen.get('year', '')})")
else:
    hdr = {"X-Emby-Token": tok}
    target = None
    for _ in range(retries):
        time.sleep(delay)
        try:
            d = http_req(
                f"{base}{prefix}/Items?Recursive=true&IncludeItemTypes=Series&Fields=ProviderIds&SearchTerm={urllib.parse.quote(title)}",
                headers=hdr,
            )
        except Exception:
            continue
        for item in d.get("Items", []) or []:
            if (item.get("Name") or "").strip().lower() == title.lower():
                target = item
                break
        if target is not None:
            break
    if not target:
        print(f"[{kind}-match] Show '{title}' not visible yet.")
        raise SystemExit(0)
    item_id = target.get("Id")
    pids = target.get("ProviderIds") or {}
    if any(str(v).strip() for v in pids.values()):
        print(f"[{kind}-match] '{title}' (id={item_id}) already matched ({pids}).")
        raise SystemExit(0)
    results = http_req(
        f"{base}{prefix}/Items/RemoteSearch/Series",
        method="POST",
        headers=hdr,
        body={"SearchInfo": {"Name": title}, "ItemId": item_id, "IncludeDisabledProviders": False},
    ) or []
    chosen = pick_match([r for r in results if any(str(v).strip() for v in (r.get("ProviderIds") or {}).values())], "Name")
    if not chosen:
        print(f"[{kind}-match] No confident agent match for '{title}' (id={item_id}); leaving untouched.")
        raise SystemExit(0)
    http_req(
        f"{base}{prefix}/Items/RemoteSearch/Apply/{urllib.parse.quote(str(item_id))}?ReplaceAllImages=true",
        method="POST",
        headers=hdr,
        body=chosen,
    )
    print(f"[{kind}-match] Auto-matched '{title}' (id={item_id}) -> {chosen.get('ProviderIds')}")
PY
}

[ -n "$PLEX_URL" ] && [ -n "$PLEX_TOKEN" ] && plex_auto_match "$PLEX_URL" "$PLEX_TOKEN" "${PLEX_SECTION_ID:-2}" "$TITLE"
[ -n "$JELLYFIN_URL" ] && [ -n "$JELLYFIN_API_KEY" ] && jellyfin_emby_auto_match "jellyfin" "$JELLYFIN_URL" "$JELLYFIN_API_KEY" "" "$TITLE"
[ -n "$EMBY_URL" ] && [ -n "$EMBY_API_KEY" ] && jellyfin_emby_auto_match "emby" "$EMBY_URL" "$EMBY_API_KEY" "/emby" "$TITLE"

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Finished successfully!"

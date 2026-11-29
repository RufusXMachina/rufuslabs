#!/bin/bash
# TVHeadend Post-Processing Script: Remux to MKV + Comskip Chapters + Organize for Plex
exec >> /config/postproc.log 2>&1
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Starting post-processing for: $1 | title='$2' | sub='$3' | ep='$4'"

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
EP="$(sanitize "$RAW_EP")"

if [ -z "$TITLE" ]; then
    BASE_IN="$(basename "$INPUT_FILE")"
    BASE_IN="${BASE_IN%.*}"
    TITLE="$(sanitize "${BASE_IN%% - *}")"
    [ -z "$TITLE" ] && TITLE="TV Recordings"
fi

# Build clean filename
OUT_NAME="$TITLE"
[ -n "$EP" ] && OUT_NAME="$OUT_NAME - $EP"
[ -n "$SUB" ] && OUT_NAME="$OUT_NAME - $SUB"
if [ -z "$EP" ] && [ -z "$SUB" ]; then
    OUT_NAME="$OUT_NAME - $(date '+%Y-%m-%d %H-%M')"
fi

WORK_DIR="$(dirname "$INPUT_FILE")"
MKV_FILE="${WORK_DIR}/${OUT_NAME}.mkv"

# Check actual container format via ffprobe
FMT="$(ffprobe -v error -show_entries format=format_name -of default=nw=1:nk=1 "$INPUT_FILE" 2>/dev/null)"
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Detected format: '$FMT'"

if echo "$FMT" | grep -q "matroska"; then
    if [ "$INPUT_FILE" != "$MKV_FILE" ]; then
        mv -f "$INPUT_FILE" "$MKV_FILE"
    fi
else
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Remuxing to MKV: $MKV_FILE"
    if ffmpeg -y -i "$INPUT_FILE" -c copy -f matroska "$MKV_FILE"; then
        rm -f "$INPUT_FILE"
    else
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] Remux failed, keeping original."
        exit 1
    fi
fi

# Run Comskip for chapter markers (.scf)
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Running Comskip on $MKV_FILE..."
comskip --ini=/config/comskip/comskip.ini --scf "$MKV_FILE"

SCF_FILE="${MKV_FILE%.*}.scf"
if [ -s "$SCF_FILE" ]; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Injecting chapters from $SCF_FILE..."
    mkvpropedit "$MKV_FILE" --chapters "$SCF_FILE"
else
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Notice: No commercials or chapters detected."
fi

# Organize into Plex TV Shows structure (/data/tv/<Show Name>/[Season XX/])
DEST_DIR="/data/tv/${TITLE}"
if echo "$EP" | grep -qiE '^S[0-9]+'; then
    SEASON_NUM="$(echo "$EP" | sed -nE 's/^[Ss]([0-9]+).*/\1/p')"
    if [ -n "$SEASON_NUM" ]; then
        SEASON_PAD="$(printf '%02d' "$((10#$SEASON_NUM))")"
        DEST_DIR="${DEST_DIR}/Season ${SEASON_PAD}"
    fi
fi

mkdir -p "$DEST_DIR"
FINAL_PATH="${DEST_DIR}/${OUT_NAME}.mkv"
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Moving to $FINAL_PATH..."
mv -f "$MKV_FILE" "$FINAL_PATH"
chmod 664 "$FINAL_PATH"

# Clean up Comskip temp files
BASE_MKV="${MKV_FILE%.*}"
rm -f "${BASE_MKV}".edl "${BASE_MKV}".txt "${BASE_MKV}".log "${BASE_MKV}".vdr "${BASE_MKV}".scf "${BASE_MKV}".logo.txt

# Trigger Plex TV Shows library refresh (section 2)
curl -s "http://10.0.0.31:32400/library/sections/2/refresh?X-Plex-Token=${PLEX_TOKEN:-YOUR_PLEX_TOKEN}" >/dev/null || true

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Finished successfully!"

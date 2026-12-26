#!/usr/bin/env bash
#
# Posts finished Bambu prints to PrintShare, with the plate preview.
#
#   PRINTSHARE_URL=https://prints.example.com PRINTSHARE_INGEST_TOKEN=ing_... ./bambu-pp-bridge.sh
#
# Needs bambu-pp-cli (already set up for your printer), jq, and curl. Runs until stopped.
# Any arguments go to bambu-pp-cli, e.g. `--printer office` or `--host 192.168.1.50`.
#
# The server has to be https, unless it runs on this computer. For an http server on your own
# network, also set PRINTSHARE_ALLOW_INSECURE_HTTP=1: the token is then sent unencrypted.
#
set -euo pipefail

: "${PRINTSHARE_URL:?Set PRINTSHARE_URL to your server, e.g. https://prints.example.com}"
: "${PRINTSHARE_INGEST_TOKEN:?Set PRINTSHARE_INGEST_TOKEN (PrintShare > Profile > Connect Printer)}"

# The token goes out with every post. "@" and "\" could make an address only look like this computer.
CURL_PROTO="=https"
case "$PRINTSHARE_URL" in
  https://*) ;;
  *@* | *\\*) echo "PRINTSHARE_URL must be a plain address, like https://prints.example.com" >&2; exit 1 ;;
  http://localhost | http://localhost[:/]* | http://127.0.0.1 | http://127.0.0.1[:/]* | "http://[::1]" | "http://[::1]"[:/]*)
    CURL_PROTO="=http" ;;
  http://*)
    case "${PRINTSHARE_ALLOW_INSECURE_HTTP:-}" in
      1 | true | TRUE | True) CURL_PROTO="=http" ;;
      *)
        echo "PRINTSHARE_URL starts with http://, which would send your ingest token unencrypted." >&2
        echo "Use https://. For a server on your own network, set PRINTSHARE_ALLOW_INSECURE_HTTP=1." >&2
        exit 1 ;;
    esac ;;
  *) echo "PRINTSHARE_URL must start with https://, like https://prints.example.com" >&2; exit 1 ;;
esac
# The token is handed to curl as a line of configuration, where a quote would start something else.
case "$PRINTSHARE_INGEST_TOKEN" in
  *[!A-Za-z0-9_-]*) echo "PRINTSHARE_INGEST_TOKEN is not a token. Copy the one that starts with ing_." >&2; exit 1 ;;
esac

STATE_DIR="${PRINTSHARE_BRIDGE_DIR:-$HOME/.local/state/printshare-bridge}"
BAMBU_CLI="${BAMBU_CLI:-bambu-pp-cli}"
RECONNECT_SECONDS="${RECONNECT_SECONDS:-15}"
DELIVERY_SECONDS="${DELIVERY_SECONDS:-30}"   # how often queued prints are sent, or retried
SYNC_AMS="${SYNC_AMS:-1}"                    # set SYNC_AMS=0 to skip syncing AMS spools to PrintShare
PRINTER_NAME="${PRINTSHARE_PRINTER_NAME:-}"  # optional prefix for slot names, e.g. "H2C"

for tool in "$BAMBU_CLI" jq curl; do
  command -v "$tool" >/dev/null || { echo "Missing required tool: $tool" >&2; exit 1; }
done

umask 077
mkdir -p "$STATE_DIR"
STATE_DIR="$(cd -- "$STATE_DIR" && pwd -P)"   # real and absolute, to compare previews against
ASSETS="$STATE_DIR/assets"   # previews written by bambu-pp-cli
OUTBOX="$STATE_DIR/outbox"   # finished prints waiting to be delivered
FAILED="$STATE_DIR/failed"   # prints the server rejected, kept for inspection
CURRENT="$STATE_DIR/current-print.json"
MAX_PREVIEW_BYTES=$((15 * 1024 * 1024))   # the server's limit for a picture
mkdir -p "$ASSETS" "$OUTBOX" "$FAILED"
ASSETS="$(cd -- "$ASSETS" && pwd -P)"

log() { printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >&2; }

# After a reconnect, bambu-pp-cli reports the running print as started again and counts its time from
# there. So the time a print was first seen is kept, along with the preview, which only comes with
# print.started. A print of the same file counts as new if its progress went back, or if the
# remembered one should have finished more than 12 hours ago.
remember_started() {
  local event="$1" previous="null"
  if [ -f "$CURRENT" ]; then previous="$(jq -c . "$CURRENT" 2>/dev/null)" || previous="null"; fi
  jq -c --argjson previous "${previous:-null}" '
    def estimated_end: [.. | objects | .estimated_finish_at? // empty][0]
      | try (sub("\\.[0-9]+"; "") | fromdateiso8601) catch null;
    . as $event
    | (($previous | type) == "object"
        and $previous.job.task_id == .job.task_id
        and $previous.job.name == .job.name
        and (.job.percent // 0) > 0
        and (.job.percent // 0) >= ($previous.job.percent // 0)
        and (($previous | estimated_end) as $end | $end == null or now < $end + 43200)) as $resumed
    | .first_seen = (if $resumed then $previous.first_seen else null end // (now | floor))
    | .attachment = ($event.attachment // (if $resumed then $previous.attachment else null end))
  ' <<<"$event" > "$CURRENT.tmp"
  mv "$CURRENT.tmp" "$CURRENT"
}

# The remembered start of a finished print, or nothing if the bridge did not see it.
started_for() {
  [ -f "$CURRENT" ] || return 0
  jq -c --argjson finished "$1" \
    'select(.job.task_id == $finished.job.task_id and .job.name == $finished.job.name)' "$CURRENT"
}

# bambu-pp-cli names the file of a preview. That name is sent on to the server as a picture, so it
# counts only if it is a PNG or JPEG that really lies in the folder bambu-pp-cli was given: not a
# link, and not a path that leads anywhere else on this computer.
is_own_preview() {
  local path="$1" dir
  [ -n "$path" ] && [ ! -L "$path" ] && [ -f "$path" ] || return 1
  dir="$(cd -P -- "$(dirname -- "$path")" 2>/dev/null && pwd -P)" || return 1
  case "$dir/" in "$ASSETS"/*) ;; *) return 1 ;; esac
  [ "$(wc -c <"$path")" -le "$MAX_PREVIEW_BYTES" ] || return 1
  case "$(head -c 4 <"$path" | od -An -tx1 | tr -d ' \n')" in 89504e47 | ffd8ff*) ;; *) return 1 ;; esac
}

queue_finished() {
  local event="$1" name started preview=""
  name="$(date +%s)-$$-$RANDOM"
  started="$(started_for "$event")"
  if [ -n "$started" ]; then
    preview="$(jq -r '.attachment.path // empty' <<<"$started")"
    event="$(jq -c --argjson started "$started" \
      '.outcome.actual_seconds = ([.outcome.actual_seconds // 0, (now | floor) - ($started.first_seen // (now | floor))] | max)' <<<"$event")"
  fi
  if is_own_preview "$preview"; then
    cp -- "$preview" "$OUTBOX/$name.png"
  elif [ -n "$preview" ]; then
    log "Posting without a picture: $preview is not a picture in $ASSETS"
  fi
  # Written last and renamed into place: a .json file always means a complete entry.
  printf '%s' "$event" > "$OUTBOX/$name.tmp"
  mv "$OUTBOX/$name.tmp" "$OUTBOX/$name.json"
}

# Safe to repeat: the server recognises a print it has already posted.
deliver_outbox() {
  local entry name image status reply="$STATE_DIR/last-reply.json"
  for entry in "$OUTBOX"/*.json; do
    [ -f "$entry" ] || continue
    name="${entry##*/}"
    name="${name%.json}"
    # curl reads ";" and "," in a file name as its own syntax, so only names made up here are sent,
    # and by their name alone, from inside the outbox.
    case "$name" in "" | *[!0-9-]*) continue ;; esac
    image="$OUTBOX/$name.png"
    set -- --form "payload=<$name.json"
    if [ -f "$image" ] && [ ! -L "$image" ]; then set -- "$@" --form "file=@$name.png;type=image/png"; fi
    # The token goes in through stdin, so it does not show up in the process list.
    # Redirects are not followed, so the token is never repeated to another address.
    status="$(cd -- "$OUTBOX" && printf 'header = "X-Ingest-Token: %s"\n' "$PRINTSHARE_INGEST_TOKEN" |
      curl --silent --config - --globoff --proto "$CURL_PROTO" --max-time 60 --output "$reply" --write-out '%{http_code}' \
        "$@" "${PRINTSHARE_URL%/}/v1/ingest/webhook")" || true
    case "$status" in
      201)
        log "Posted: $(jq -r '.post.title' "$reply")"
        rm -f "$entry" "$image"
        ;;
      400 | 413 | 415 | 422)
        log "Server rejected a print (HTTP $status): $(jq -r '.error.message' "$reply"). Moved to $FAILED"
        mv "$entry" "$FAILED/"
        if [ -f "$image" ]; then mv "$image" "$FAILED/"; fi
        ;;
      401) log "The ingest token was rejected. Update PRINTSHARE_INGEST_TOKEN; the print is kept in $OUTBOX" ;;
      *) log "Could not reach PrintShare (HTTP ${status:-000}). Will retry; the print is kept in $OUTBOX" ;;
    esac
  done
}

# Pushes currently loaded Bambu AMS trays to PrintShare's Filament Shelf (best-effort, non-blocking).
sync_ams_trays() {
  [ "$SYNC_AMS" = "1" ] || return 0
  local raw payload status reply="$STATE_DIR/last-ams-reply.json"
  raw="$("$BAMBU_CLI" status --json "$@" 2>/dev/null)" || return 0
  payload="$(jq -c --arg printer "$PRINTER_NAME" '
    (.raw.print // .print // .) as $p
    | select(($p.ams // $p.vt_tray // null) != null)
    | { bambuAms: $p, clearMissingSlots: true } + (if ($printer | length) > 0 then { printerName: $printer } else {} end)
  ' <<<"$raw" 2>/dev/null)" || return 0
  [ -n "$payload" ] || return 0
  status="$(printf 'header = "X-Ingest-Token: %s"\nheader = "Content-Type: application/json"\n' "$PRINTSHARE_INGEST_TOKEN" |
    curl --silent --config - --max-time 30 --data-binary "$payload" --output "$reply" --write-out '%{http_code}' \
      "${PRINTSHARE_URL%/}/v1/filaments/sync-ams")" || true
  if [ "$status" = "200" ]; then
    log "Synced AMS trays: +$(jq -r '.createdCount // 0' "$reply") new, $(jq -r '.updatedCount // 0' "$reply") updated, $(jq -r '.unloadedCount // 0' "$reply") unloaded"
  fi
}

handle_event() {
  local event="$1" type
  shift
  type="$(jq -r '.type // empty' <<<"$event" 2>/dev/null)" || return 0
  case "$type" in
    print.started)
      log "Started: $(jq -r '.job.name' <<<"$event")"
      remember_started "$event"
      sync_ams_trays "$@" || true
      ;;
    print.finished)
      log "Finished: $(jq -r '.job.name' <<<"$event")"
      queue_finished "$event"
      rm -f "$CURRENT"
      sync_ams_trays "$@" || true
      ;;
    print.failed | print.canceled)
      log "Not posting a print that was ${type#print.}"
      rm -f "$CURRENT"
      ;;
  esac
}

# Delivery runs on its own, so a print queued while the server was down goes out once it is back.
while true; do
  deliver_outbox
  sleep "$DELIVERY_SECONDS"
done &
# Stop the courier and bambu-pp-cli too. No INT/TERM trap: bash would sit on it until the next event.
trap 'pkill -P $$ 2>/dev/null || true' EXIT

log "Watching for finished prints"
sync_ams_trays "$@" || true
while true; do
  find "$ASSETS" -type f -mtime +30 -delete
  while IFS= read -r line; do
    handle_event "$line" "$@"
  done < <(exec "$BAMBU_CLI" events watch --agent --asset-dir "$ASSETS" "$@")
  log "The printer connection ended. Reconnecting in ${RECONNECT_SECONDS}s"
  sleep "$RECONNECT_SECONDS"
done

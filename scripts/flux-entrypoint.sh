#!/bin/bash
# PID 1, and the supervisor of the Barotrauma server.
#
# The game runs as a CHILD, never exec, so a stop reaches us first and a server that ends on its own
# is followed by the next one in place:
#
#   - every start: SteamCMD update, the settings / permissions / bans / mod list linked to the data
#     volume and written from the environment and the panel (fluxbt.py apply), the Workshop mods
#     downloaded, a backup of the campaigns, then the server
#   - SIGTERM/SIGINT from Docker: SIGTERM to the server (0.3-0.7 s measured, and it does NOT write
#     the campaign: a campaign is saved by the game at the end of a round, so the backups and the
#     panel's wait-for-empty are what protect it)
#   - a new build on Steam: an outdated server refuses players on the new client, so it is
#     restarted onto it, as soon as nobody is playing or after FLUX_UPDATE_WAIT_MINUTES
#   - BT_RESTART_TIME: a daily restart at that time (in TZ, UTC when unset), on an empty server if
#     one comes within FLUX_RESTART_WAIT_MINUTES
#   - the server ending on its own: a new generation in the same container; FLUX_RESTART_MAX_ATTEMPTS
#     unplanned ones inside FLUX_RESTART_WINDOW seconds end the container with 42
#   - a backup on start (unless one is under an hour old) and every FLUX_BACKUP_HOURS, kept on the
#     data volume (flux/backups), and a backup restored when the panel asked for one
#   - a game update that did not install is not retried for 6 hours (fluxbt.py update-check)
#   - the panel's restart (flux-bt restart) is a marker: the supervisor stops the server for it
#
# Same shape as runonflux/corekeeper-server-flux and runonflux/unturned-server-flux.

set -uo pipefail
# shellcheck source=scripts/flux-lib.sh
source /opt/flux/flux-lib.sh

FLUX_RESTART_MAX_ATTEMPTS="${FLUX_RESTART_MAX_ATTEMPTS:-5}"
FLUX_RESTART_WINDOW="${FLUX_RESTART_WINDOW:-3600}"
FLUX_RESTART_BACKOFF="${FLUX_RESTART_BACKOFF:-10}"
# How long a server asked to stop may take before it is killed. Docker's own deadline on Flux is
# ten seconds, so this only matters for a restart, where nobody is waiting on us.
FLUX_STOP_GRACE="${FLUX_STOP_GRACE:-90}"
FLUX_BACKUP_HOURS="${FLUX_BACKUP_HOURS:-6}"
export FLUX_BACKUP_KEEP="${FLUX_BACKUP_KEEP:-10}"
FLUX_UPDATE_CHECK_MINUTES="${FLUX_UPDATE_CHECK_MINUTES:-30}"
FLUX_UPDATE_WAIT_MINUTES="${FLUX_UPDATE_WAIT_MINUTES:-60}"
FLUX_RESTART_WAIT_MINUTES="${FLUX_RESTART_WAIT_MINUTES:-60}"

s="${FLUX_SERVER_DIR}"
bt() { python3 /opt/flux/fluxbt.py "$@"; }

rm -f "${FLUX_RESTART_MARKER}"
mkdir -p "${s}" "${FLUX_GAME_DATA}" "${FLUX_CONFIG_DIR}" "${FLUX_MODS_DIR}" "${FLUX_STATE_DIR}" "${FLUX_GAME_LOG_DIR}"
# An older image kept flux.log on the synced data volume: move it here, once.
flux_log_migrate "${FLUX_STATE_DIR}/flux.log"
flux_banner "Barotrauma"

# SteamCMD's depotcache onto the INSTALL volume. It holds the manifests of the installed build, which
# the NEXT update needs and which Steam refuses to an anonymous login once a build is old. In the
# container's own layer they are lost on every redeploy, and the first update after it fails with
# "state is 0x6 after update job" (see update_server). Local to the node, like the install, never synced.
steam_home="${HOME:-/root}/.local/share/Steam"
mkdir -p "${s}/flux-steam/depotcache" "${steam_home}"
if [ ! -L "${steam_home}/depotcache" ]; then
  [ -d "${steam_home}/depotcache" ] && cp -an "${steam_home}/depotcache/." "${s}/flux-steam/depotcache/" 2>/dev/null
  rm -rf "${steam_home}/depotcache"
  ln -s "${s}/flux-steam/depotcache" "${steam_home}/depotcache"
fi

if ! port="$(flux_game_port "${BT_PORT-27015}")"; then
  flux_log "ERROR BT_PORT='${BT_PORT:-}' is not a port from 1024 to 65534; refusing to start"
  bt state crashed "BT_PORT is not a usable port"
  exit 42
fi
export BT_PORT="${port}"
if ! restart_at="$(flux_restart_time "${BT_RESTART_TIME:-}")"; then
  flux_log "WARN BT_RESTART_TIME='${BT_RESTART_TIME}' is not HH:MM; no daily restart"
  restart_at=""
fi
flux_log "flux-entrypoint starting (image ${FLUX_IMAGE_VERSION:-dev}): the game on UDP ${port}, the Steam query on UDP $((port + 1))"

game_pid=""
tail_pid=""
watch_pid=""
backup_pid=""
cap_pid=""
terminating=0
generation=0
restart_history=()

# shellcheck disable=SC2329  # invoked by the trap below
term_handler() {
  terminating=1
  flux_log "stop requested: shutting down, no restart will follow"
  local pid
  pid="$(flux_game_pid)"
  pid="${pid:-${game_pid}}"
  [ -n "${pid}" ] && kill -TERM "${pid}" 2>/dev/null
}
trap term_handler TERM INT

update_server() {
  local attempt validate
  if flux_truthy "${SKIP_UPDATE:-}" && [ -x "${s}/${FLUX_GAME_PROCESS}" ]; then
    flux_log "SKIP_UPDATE is set: not updating the server files"
    return 0
  fi
  bt state updating "Downloading the server from Steam"
  flux_log "updating the server from Steam (app ${FLUX_STEAM_APP})"
  # No `validate` on the first attempt: it re-hashes the whole install on every start. An install
  # that is actually broken fails the first attempt, and every retry validates.
  validate=""
  local fresh=0 acf="${s}/steamapps/appmanifest_${FLUX_STEAM_APP}.acf"
  # A stop in the middle of a fresh install leaves the old build's record only as .pre-fresh.
  [ ! -f "${acf}" ] && [ -f "${acf}.pre-fresh" ] && [ -x "${s}/${FLUX_GAME_PROCESS}" ] && cp -f "${acf}.pre-fresh" "${acf}"
  for attempt in 1 2 3 4 5; do
    # shellcheck disable=SC2086  # validate is "" or "validate"
    # app_info_update + a second app_update in the same run: SteamCMD answers "Missing
    # configuration" to a first app_update now and then (measured with other apps).
    if steamcmd +force_install_dir "${s}" +login anonymous +app_info_update 1 +app_update "${FLUX_STEAM_APP}" +app_update "${FLUX_STEAM_APP}" ${validate} +quit >/tmp/steamcmd.log 2>&1; then
      rm -f "${acf}.pre-fresh"
      flux_log "server build $(flux_installed_build "${acf}")"
      return 0
    fi
    [ "${terminating}" = "1" ] && return 2
    if grep -aqE "state is 0x6( |$)" /tmp/steamcmd.log && [ "${fresh}" = "0" ] && [ -f "${acf}" ]; then
      # An update from build A to B needs A's depot manifests (SteamCMD's depotcache, see the top).
      # When they are gone Steam will NOT hand an old manifest to an anonymous login, and neither
      # retrying nor validate gets past it: only a fresh install over the top does (the whole
      # download again). Once, and only for "state is 0x6", never for a network failure, which a
      # re-download cannot fix.
      fresh=1
      validate=""
      [ -f "${acf}.pre-fresh" ] || cp -f "${acf}" "${acf}.pre-fresh"
      rm -rf "${acf}" "${s}/steamapps/downloading" "${s}/steamapps/temp"
      flux_log "WARN Steam no longer serves the installed build's manifests; updating as a new install"
    else
      validate="validate"
    fi
    flux_log "WARN steamcmd failed (attempt ${attempt}/5): $(grep -aE 'ERROR|Error|error' /tmp/steamcmd.log | tail -2 | tr '\n' ' ')retrying in 5s${validate:+ with validate}"
    # A stop (SIGTERM) during the wait ends it at once: a stop is not a failed install.
    sleep 5 &
    wait $! 2>/dev/null
    [ "${terminating}" = "1" ] && return 2
  done
  # The fresh install did not finish: put the old build's record back, so the update watch still
  # knows which build is running.
  [ "${fresh}" = "1" ] && [ -f "${acf}.pre-fresh" ] && cp -f "${acf}.pre-fresh" "${acf}"
  if [ -x "${s}/${FLUX_GAME_PROCESS}" ]; then
    flux_log "WARN could not update from Steam; starting the build already installed"
    return 0
  fi
  flux_log "ERROR could not install the server from Steam"
  return 1
}

# What the server keeps in the INSTALL (local to the node, downloaded again on a new one) and that
# has to survive a move: its settings files and the local mods are LINKS to the data volume. A real
# file or folder already there (the server's own first write, mods put in by hand) is moved across
# once, never overwriting one of ours.
link_one() { # name-in-install, target-on-data
  local from="$1" to="$2"
  mkdir -p "$(dirname "${from}")"
  if [ -L "${from}" ]; then
    [ "$(readlink "${from}")" = "${to}" ] && return 0
    rm -f "${from}"
  elif [ -e "${from}" ]; then
    if [ ! -e "${to}" ]; then
      mv "${from}" "${to}" && flux_log "moved $(basename "${from}") from the install onto the data volume"
    else
      rm -rf "${from}"
    fi
  fi
  ln -s "${to}" "${from}"
}

link_files() {
  local f
  for f in serversettings.xml config_player.xml; do
    link_one "${s}/${f}" "${FLUX_CONFIG_DIR}/${f}"
  done
  mkdir -p "${s}/Data"
  for f in clientpermissions.xml bannedplayers.xml; do
    link_one "${s}/Data/${f}" "${FLUX_CONFIG_DIR}/${f}"
  done
  # The local mods: the install's LocalMods/ (its info.txt moved aside once) is a link to Mods/.
  if [ -d "${s}/LocalMods" ] && [ ! -L "${s}/LocalMods" ]; then
    rm -f "${s}/LocalMods/info.txt"
    local d
    for d in "${s}/LocalMods"/*/; do
      [ -d "${d}" ] || continue
      if [ ! -e "${FLUX_MODS_DIR}/$(basename "${d}")" ] && mv "${d}" "${FLUX_MODS_DIR}/"; then
        flux_log "moved mod $(basename "${d}") from the install onto the data volume"
      fi
    done
    rm -rf "${s}/LocalMods"
  fi
  link_one "${s}/LocalMods" "${FLUX_MODS_DIR}"
}

# A backup (fluxbt.py backup: what goes in, what is skipped and what is kept). $2 = force.
backup_world() {
  local line
  while IFS= read -r line; do
    flux_log "${line#\# }"
  done < <(bt backup "$1" ${2:+"$2"} 2>&1)
}

# shellcheck disable=SC2329  # run in the background below
backupper() {
  [ "${FLUX_BACKUP_HOURS}" -gt 0 ] 2>/dev/null || exit 0
  while true; do
    sleep $((FLUX_BACKUP_HOURS * 3600))
    backup_world "every ${FLUX_BACKUP_HOURS}h"
  done
}

# How many players are on the server now: the larger of the roster read off its log and the Steam
# query's own count (answered while the server is listed), so a player either source sees holds a
# restart. "" when it cannot tell.
player_count() {
  python3 -c '
import json, subprocess, sys
try:
    d = json.loads(subprocess.run(["python3", "/opt/flux/fluxbt.py", "status"], capture_output=True, text=True, timeout=20).stdout)
    print(max(len(d["players"]), int(d.get("queryPlayers") or 0)))
except Exception:
    pass
' 2>/dev/null
}

# Asks the supervisor to restart the server: the marker says why; the main loop's
# wait_for_generation sends the SIGTERM, which stops the server (it does not write a campaign).
request_restart() {
  [ -f "${FLUX_RESTART_MARKER}" ] && return 0
  printf '%s\nnotbefore=0\n' "$1" >"${FLUX_RESTART_MARKER}"
  flux_log "$1: restarting the server"
}

# shellcheck disable=SC2329  # run in the background below
# The current game log, capped at FLUX_GAME_LOG_MAX_BYTES: its last 5 MB go to a rotated file and
# the live one is emptied in place (the server keeps writing it).
log_capper() {
  local current size
  current="$(flux_game_log)"
  while true; do
    sleep 60
    size="$(stat -c %s "${current}" 2>/dev/null || echo 0)"
    if [ "${size}" -gt "${FLUX_GAME_LOG_MAX_BYTES}" ] 2>/dev/null; then
      tail -c 5242880 "${current}" >"${FLUX_GAME_LOG_DIR}/$(date -u +%Y%m%d-%H%M%S)-server.log" 2>/dev/null
      # Read who is on (the roster is cached) before the log is emptied, and say it was emptied on purpose.
      python3 /opt/flux/fluxbt.py status >/dev/null 2>&1
      : >"${FLUX_ROSTER_ROTATED:-/tmp/flux-log-rotated}"
      : >"${current}"
      flux_prune "${FLUX_GAME_LOG_DIR}" '*-server.log' "${FLUX_GAME_LOG_KEEP}"
      flux_log "the game log reached $((size / 1048576)) MB: rotated"
    fi
  done
}

# Waits for an empty server for up to $1 minutes, checking every minute. Returns when it is
# empty or the time is up.
wait_for_empty() {
  local until=$(($(date -u +%s) + $1 * 60)) n
  while [ "$(date -u +%s)" -lt "${until}" ]; do
    n="$(player_count)"
    [ "${n}" = "0" ] && return 0
    sleep 60
  done
  return 0
}

# shellcheck disable=SC2329  # run in the background below
# Marks the server running once its session has started, then follows Steam for a newer build
# and keeps the daily restart.
watcher() {
  local line build public last_check=0 next_restart="" now
  while IFS= read -r line; do
    if [[ "${line}" == *"Server started"* ]]; then
      bt state running
      flux_log "the server is up (generation ${generation})"
      break
    fi
  done < <(tail -n +1 -F "$(flux_game_log)" 2>/dev/null)
  if [ -n "${restart_at}" ]; then
    next_restart="$(flux_next_daily "$(date -u +%s)" "${restart_at}")"
    bt note nextRestart "${next_restart}"
  else
    bt note nextRestart
  fi
  bt note updateWaiting
  while true; do
    sleep 60
    now="$(date -u +%s)"
    if [ "${FLUX_UPDATE_CHECK_MINUTES}" -gt 0 ] 2>/dev/null && [ $((now - last_check)) -ge $((FLUX_UPDATE_CHECK_MINUTES * 60)) ]; then
      last_check="${now}"
      build="$(flux_installed_build "${s}/steamapps/appmanifest_${FLUX_STEAM_APP}.acf")"
      public="$(steamcmd +login anonymous +app_info_update 1 +app_info_print "${FLUX_STEAM_APP}" +quit 2>/dev/null | flux_public_build)"
      if [ -n "${public}" ] && [ -n "${build}" ] && [ "${public}" != "${build}" ] && ! bt update-skip "${public}"; then
        flux_log "a new server build is on Steam (${build} -> ${public}): restarting onto it when the server is empty, at most ${FLUX_UPDATE_WAIT_MINUTES} min from now"
        bt note updateWaiting "${public}"
        wait_for_empty "${FLUX_UPDATE_WAIT_MINUTES}"
        bt update-target "${public}"
        request_restart "planned: game update ${build} -> ${public}"
        exit 0
      fi
    fi
    if [ -n "${next_restart}" ] && [ "${now}" -ge "${next_restart}" ]; then
      flux_log "daily restart (${restart_at} ${TZ:-UTC}): waiting up to ${FLUX_RESTART_WAIT_MINUTES} min for an empty server"
      wait_for_empty "${FLUX_RESTART_WAIT_MINUTES}"
      request_restart "planned: the daily restart (${restart_at} ${TZ:-UTC})"
      exit 0
    fi
  done
}

start_generation() {
  local line current
  generation=$((generation + 1))
  rm -f "${FLUX_RESTART_MARKER}"

  local updated=0
  update_server || updated=$?
  [ "${updated}" = "2" ] && return 2
  [ "${updated}" != "0" ] && return 1
  while IFS= read -r line; do flux_log "${line#\# }"; done < <(bt update-check 2>&1)
  [ "${terminating}" = "1" ] && return 2
  link_files
  # A restore the panel asked for, before anything reads the server's files.
  while IFS= read -r line; do flux_log "restore: ${line#\# }"; done < <(bt do-restore 2>&1)
  backup_world "start"

  # The Workshop mods the panel added, downloaded anonymously into the folder the game reads them from.
  while IFS= read -r line; do flux_log "workshop: ${line#\# }"; done < <(bt workshop-sync 2>&1)

  # apply writes serversettings.xml, clientpermissions.xml, bannedplayers.xml and the mod list; its
  # stdout is only "# " notes and its stderr is only ever logged. A failed apply starts the server on
  # the files as they are.
  local applied
  if applied="$(bt apply 2>/tmp/flux-apply.err)"; then
    while IFS= read -r line; do
      case "${line}" in
        "# "*) flux_log "config: ${line#\# }" ;;
      esac
    done <<<"${applied}"
  else
    flux_log "WARN applying the settings failed; starting on the files as they are: $(tail -3 /tmp/flux-apply.err | tr '\n' ' ')"
  fi

  current="$(flux_game_log)"
  if [ -s "${current}" ]; then
    mv "${current}" "${FLUX_GAME_LOG_DIR}/$(date -u +%Y%m%d-%H%M%S)-server.log"
  fi
  : >"${current}"
  flux_prune "${FLUX_GAME_LOG_DIR}" '*-server.log' "${FLUX_GAME_LOG_KEEP}"
  [ "${terminating}" = "1" ] && return 2

  bt state starting "Starting the server"
  flux_banner "Barotrauma"
  flux_log "starting the server (generation ${generation})"

  # The game's output, onto the container's output.
  tail -n 0 -F "${current}" 2>/dev/null &
  tail_pid=$!

  (
    cd "${s}" || exit 1
    # XDG_DATA_HOME: where the game keeps its campaigns (Multiplayer/) and the Workshop mods. On the
    # data volume, so they survive a move. Steam's own files stay under HOME.
    export XDG_DATA_HOME="${FLUX_GAME_DATA}"
    # The settings (port included) are in serversettings.xml, written by apply: the command line is
    # left empty on purpose (a flag would be written back into the file, over the panel's value).
    # Output to a file: the server then prints plain text, no cursor drawing. Its stdin is ignored
    # (there is no console without a terminal).
    exec "./${FLUX_GAME_PROCESS}" </dev/null >>"${current}" 2>&1
  ) &
  game_pid=$!

  watcher &
  watch_pid=$!
  backupper &
  backup_pid=$!
  log_capper &
  cap_pid=$!
  return 0
}

sweep_generation() {
  local pid
  for pid in "${tail_pid}" "${watch_pid}" "${backup_pid}" "${cap_pid}"; do
    [ -n "${pid}" ] && kill "${pid}" 2>/dev/null
  done
  tail_pid="" watch_pid="" backup_pid="" cap_pid=""
  pkill -f "tail -n [0+1]* -F $(flux_game_log)" 2>/dev/null
  pkill -KILL -f "^\./${FLUX_GAME_PROCESS}( |$)" 2>/dev/null
  game_pid=""
}

# Waits for the game to end. A requested stop or restart that is not honoured within
# FLUX_STOP_GRACE ends it by force; the grace runs from when the request was first seen.
wait_for_generation() {
  local asked_at=0 now signalled=0
  while kill -0 "${game_pid}" 2>/dev/null; do
    sleep 1 &
    wait $!
    # A restart asked for by the panel, an update or the daily restart: the SIGTERM is sent here,
    # once, when the marker allows it (not in the first seconds of a start).
    if [ "${signalled}" = "0" ] && [ "${terminating}" = "0" ] && [ -f "${FLUX_RESTART_MARKER}" ] \
      && [ "$(date -u +%s)" -ge "$(flux_marker_not_before "${FLUX_RESTART_MARKER}")" ]; then
      signalled=1
      kill -TERM "$(flux_game_pid || true)" 2>/dev/null || kill -TERM "${game_pid}" 2>/dev/null
    fi
    if [ "${terminating}" = "1" ] || [ "${signalled}" = "1" ]; then
      now="$(date -u +%s)"
      [ "${asked_at}" = "0" ] && asked_at="${now}"
      if [ $((now - asked_at)) -ge "${FLUX_STOP_GRACE}" ]; then
        flux_log "WARN the server was asked to stop ${FLUX_STOP_GRACE}s ago and has not; ending it"
        kill -KILL "${game_pid}" 2>/dev/null
        break
      fi
    else
      asked_at=0
    fi
  done
  wait "${game_pid}" 2>/dev/null
}

while true; do
  if [ "${terminating}" = "1" ]; then
    flux_log "stopped on request before the server started"
    bt state stopped
    exit 0
  fi
  start_generation
  started=$?
  if [ "${started}" = "2" ]; then
    flux_log "stopped on request before the server started"
    bt state stopped
    exit 0
  elif [ "${started}" != "0" ]; then
    flux_log "ERROR the server could not be prepared; ending the container (42)"
    bt state crashed "The server could not be installed or started"
    exit 42
  fi
  wait_for_generation
  rc=$?

  reason=""
  if [ -f "${FLUX_RESTART_MARKER}" ]; then
    reason="$(head -1 "${FLUX_RESTART_MARKER}" 2>/dev/null)"
  fi
  sweep_generation
  rm -f "${FLUX_RESTART_MARKER}"

  if [ "${terminating}" = "1" ]; then
    flux_log "stopped on request (server exited ${rc})"
    bt state stopped
    exit 0
  fi

  [ -z "${reason}" ] && reason="the server ended on its own (exit ${rc})"

  if flux_restart_counts "${reason}"; then
    now="$(date -u +%s)"
    read -r -a restart_history <<<"$(flux_restarts_in_window "${now}" "${FLUX_RESTART_WINDOW}" "${restart_history[@]}")"
    restart_history+=("${now}")
    if [ "${#restart_history[@]}" -gt "${FLUX_RESTART_MAX_ATTEMPTS}" ]; then
      flux_log "${reason}: ${#restart_history[@]} restarts within ${FLUX_RESTART_WINDOW}s, so restarting it here is not working. Ending the container so the platform can rebuild or move it (42)."
      bt state crashed "The server keeps stopping: ${reason}"
      exit 42
    fi
  fi

  bt state restarting "${reason}"
  flux_log "${reason}: restarting the server in place in ${FLUX_RESTART_BACKOFF}s"
  sleep "${FLUX_RESTART_BACKOFF}" &
  wait $!
done

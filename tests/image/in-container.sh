#!/bin/bash
# shellcheck disable=SC2016  # wait_for conditions are single-quoted and eval-ed later, on purpose
# Runs INSIDE the image (tests/test-image.sh). The repository's tests/ folder is mounted at /t
# and scripts/ at /s.
set -uo pipefail
export LC_ALL=C

pass=0
fail=0
check() { # description, expected, actual
  if [ "$2" = "$3" ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    printf 'FAIL %s\n  expected: [%s]\n  actual:   [%s]\n' "$1" "$2" "$3"
  fi
}
status() { "$@" >/dev/null 2>&1; echo $?; }
# Waits up to $2 seconds for the command in $1 to succeed.
wait_for() {
  local _
  for _ in $(seq 1 $(($2 * 5))); do
    eval "$1" && return 0
    sleep 0.2
  done
  return 1
}

# --- What the scripts need is in the image -----------------------------------------------------
for tool in steamcmd python3 pgrep pkill timeout tail tar gzip; do
  check "${tool} is installed" "0" "$(status command -v "${tool}")"
done
check "flux-bt is on the PATH" "0" "$(status command -v flux-bt)"
check "flux-bt starts (usage)" "64" "$(status flux-bt)"
for script in flux-entrypoint.sh flux-lib.sh; do
  check "${script} parses" "0" "$(status bash -n "/opt/flux/${script}")"
done
check "the image's scripts are the repository's" "0" "$(status diff -r --exclude=__pycache__ /s /opt/flux --exclude=README.md)"
check "the unit tests pass with the image's Python" "0" "$(status bash -c 'cd /tmp && rm -rf repo && mkdir repo && cp -r /s repo/scripts && cp -r /t repo/tests && cd repo && ./tests/test-flux.sh')"
check "no display is needed (no Xvfb in the image)" "1" "$(status command -v Xvfb)"

# --- The supervisor, around a stand-in Steam and a stand-in server -----------------------------
# steamcmd "installs" a server that behaves like Barotrauma where it matters: it runs from the
# install directory, reads serversettings.xml through the link the supervisor makes, prints
# "Server started", ignores stdin, and exits on SIGTERM without a word.
cat >/usr/local/bin/steamcmd <<'STUB'
#!/bin/bash
dir=""
while [ $# -gt 0 ]; do
  [ "$1" = "+force_install_dir" ] && dir="$2"
  shift
done
[ -n "${dir}" ] || exit 0
echo call >>/tmp/steamcmd-calls
acf="${dir}/steamapps/appmanifest_1026340.acf"
# Steam refuses the old build's manifests: every update over an existing install ends in 0x6, only a
# fresh install works. /tmp/steam-down: the fresh install fails too.
if [ -f /tmp/steam-0x6 ] && [ -f "${acf}" ]; then echo "Error! App '1026340' state is 0x6 after update job."; exit 8; fi
if [ -f /tmp/steam-down ]; then echo "Error! App '1026340' state is 0x202 after update job."; exit 8; fi
mkdir -p "${dir}/steamapps" "${dir}/Data" "${dir}/LocalMods"
echo info >"${dir}/LocalMods/info.txt"
cp /t/fixtures/permissionpresets.xml "${dir}/Data/permissionpresets.xml"
printf '"AppState"\n{\n\t"buildid"\t\t"100"\n}\n' >"${dir}/steamapps/appmanifest_1026340.acf"
cat >"${dir}/DedicatedServer" <<'GAME'
#!/bin/bash
# Re-executed under the real server's name: the supervisor and flux-bt find it by
# `^./DedicatedServer`, which a script run by bash would not match.
[ -z "${FLUX_STANDIN:-}" ] && FLUX_STANDIN=1 exec -a ./DedicatedServer bash "$0" "$@"
echo "Barotrauma Dedicated Server 1.15.40.0 (stand-in)"
echo "HOME=${HOME} XDG_DATA_HOME=${XDG_DATA_HOME:-}"
echo "args: $*"
# The real server writes the files it was missing, through the links.
[ -f serversettings.xml ] || echo '<serversettings />' >serversettings.xml
echo "name=$(sed -n 's/.*ServerName="\([^"]*\)".*/\1/p' serversettings.xml) port=$(sed -n 's/.* port="\([0-9]*\)".*/\1/p' serversettings.xml)"
[ -f config_player.xml ] || echo '<config version="1.15.40.0"><contentpackages><corepackage path="Content/ContentPackages/Vanilla.xml" /><regularpackages /></contentpackages></config>' >config_player.xml
mkdir -p "${XDG_DATA_HOME}/Daedalic Entertainment GmbH/Barotrauma/Multiplayer"
trap 'exit 143' TERM
echo "Server started"
while true; do sleep 0.2; done
GAME
chmod +x "${dir}/DedicatedServer"
STUB
chmod +x /usr/local/bin/steamcmd

data=/mnt/barotrauma/data
srv=/mnt/barotrauma/server
export FLUX_RESTART_BACKOFF=1 FLUX_UPDATE_CHECK_MINUTES=0 BT_SERVER_NAME="Image Test" BT_PORT=41000
/opt/flux/flux-entrypoint.sh >/tmp/entry.log 2>&1 &
entry=$!
check "the server comes up" "0" "$(status wait_for 'grep -q "\"running\"" ${data}/flux/state.json 2>/dev/null' 30)"
check "the settings file is a link to the data volume" "${data}/Config/serversettings.xml" "$(readlink ${srv}/serversettings.xml)"
check "so are the permissions" "${data}/Config/clientpermissions.xml" "$(readlink ${srv}/Data/clientpermissions.xml)"
check "and the bans" "${data}/Config/bannedplayers.xml" "$(readlink ${srv}/Data/bannedplayers.xml)"
check "and the local mods" "${data}/Mods" "$(readlink ${srv}/LocalMods)"
check "the server read the name" "1" "$(grep -c 'name=Image Test port=41000' ${srv}/flux-logs/current.log)"
check "the game's data folder is on the data volume" "1" "$(grep -c "XDG_DATA_HOME=${data}/GameData" ${srv}/flux-logs/current.log)"
check "the command line is empty (settings are in the file)" "1" "$(grep -c '^args: $' ${srv}/flux-logs/current.log)"
check "the game log is on the local volume, not the synced one" "1" "$(status test -e ${data}/flux/current.log)"
check "status reads the version" "1.15.40.0" "$(flux-bt status | python3 -c 'import json,sys;print(json.load(sys.stdin)["version"])')"
check "and the port" "41000" "$(flux-bt connect | python3 -c 'import json,sys;print(json.load(sys.stdin)["port"])')"

check "the panel changes a setting the deployment gave an initial value" "0" "$(status flux-bt set-settings '{"server": {"ServerName": "From The Panel", "MaxPlayers": 7}}')"
flux-bt restart >/dev/null
check "a panel restart starts again" "0" "$(status wait_for 'grep -q "\"running\"" ${data}/flux/state.json && [ "$(flux-bt status | python3 -c "import json,sys;print(json.load(sys.stdin)[\"generation\"])")" = 2 ]' 30)"
check "the panel's name won over the deployment's initial one" "1" "$(grep -c 'name=From The Panel' ${srv}/flux-logs/current.log)"
check "the restart was not counted as a crash" "0" "$(grep -c 'restarts within' /tmp/entry.log)"
check "the previous log is kept" "0" "$(status wait_for 'ls ${srv}/flux-logs/*-server.log' 5)"
check "the panel's restart moved the start counter" "2" "$(flux-bt status | python3 -c 'import json,sys;print(json.load(sys.stdin)["generation"])')"
check "the pending edit is gone once applied" "0" "$(flux-bt status | python3 -c 'import json,sys;print(json.load(sys.stdin)["pending"])')"
check "MaxPlayers from the panel is in the file" "7" "$(sed -n 's/.*MaxPlayers="\([0-9]*\)".*/\1/p' ${data}/Config/serversettings.xml)"

# A campaign save, a backup of it, and a restore through the panel's command: the supervisor
# restarts, restores, starts again.
sleep 1
echo "campaign" >"${data}/GameData/Daedalic Entertainment GmbH/Barotrauma/Multiplayer/Crew.save"
flux-bt backup test force >/tmp/backup.out 2>&1
backup="$(flux-bt backups | python3 -c 'import json,sys;print(json.load(sys.stdin)["backups"][0]["name"])')"
check "the backup has the save" "Crew.save" "$(flux-bt backups | python3 -c 'import json,sys;print(json.load(sys.stdin)["backups"][0]["saves"][0])')"
rm -f "${data}/GameData/Daedalic Entertainment GmbH/Barotrauma/Multiplayer/Crew.save"
sleep 1
check "restore restarts the running server" "True" "$(flux-bt restore "${backup}" | python3 -c 'import json,sys;print(json.load(sys.stdin)["restarting"])')"
check "and the third start has the save back" "0" "$(status wait_for 'test -f "${data}/GameData/Daedalic Entertainment GmbH/Barotrauma/Multiplayer/Crew.save" && grep -q "\"running\"" ${data}/flux/state.json && [ "$(flux-bt status | python3 -c "import json,sys;print(json.load(sys.stdin)[\"generation\"])")" = 3 ]' 40)"
check "a safety backup was made first" "0" "$(status grep -q 'before restoring' <(flux-bt backups))"

wait_for 'grep -q "\"running\"" ${data}/flux/state.json' 20
kill -TERM "${entry}"
check "a stop ends the supervisor" "0" "$(status wait_for '! kill -0 ${entry} 2>/dev/null' 20)"
check "and says stopped" "stopped" "$(python3 -c 'import json;print(json.load(open("'"${data}"'/flux/state.json"))["state"])')"

# --- flux.log is local; the banner ----------------------------------------------------------------
logf=${srv}/flux-logs/flux.log
check "flux.log is on the install volume" "0" "$(status test -s "${logf}")"
check "and not on the synced data volume" "1" "$(status test -e "${data}/flux/flux.log")"
check "the banner is in the container output" "0" "$(status grep -q 'Barotrauma server image by FluxCloud - https://runonflux.com' /tmp/entry.log)"
check "and in flux.log" "0" "$(status grep -q 'Host this and 30+ other games in one click: https://runonflux.com/games' "${logf}")"
check "at the container start and again for each generation" "1" "$([ "$(grep -c 'server image by FluxCloud' /tmp/entry.log)" -ge 2 ] && echo 1 || echo 0)"

# --- Steam answers "state is 0x6" (the old build's manifests are gone) ----------------------------
acf="${srv}/steamapps/appmanifest_1026340.acf"
check "the depotcache is on the install volume" "${srv}/flux-steam/depotcache" "$(readlink "${HOME:-/root}/.local/share/Steam/depotcache")"
touch /tmp/steam-0x6
: >/tmp/steamcmd-calls
/opt/flux/flux-entrypoint.sh >/tmp/entry2.log 2>&1 &
entry=$!
check "a 0x6 update is redone as a new install and the server starts" "0" "$(status wait_for 'grep -q "the server is up" /tmp/entry2.log' 40)"
check "after one failed attempt" "2" "$(wc -l </tmp/steamcmd-calls)"
check "and says why" "1" "$(grep -c 'updating as a new install' /tmp/entry2.log)"
check "no leftover copy of the record" "1" "$(status test -e "${acf}.pre-fresh")"
kill -TERM "${entry}"
wait_for '! kill -0 ${entry} 2>/dev/null' 20

# The fresh install fails too: the old record comes back and the installed build starts.
printf '"AppState"\n{\n\t"buildid"\t\t"99"\n}\n' >"${acf}"
touch /tmp/steam-down
: >/tmp/steamcmd-calls
/opt/flux/flux-entrypoint.sh >/tmp/entry3.log 2>&1 &
entry=$!
check "a failed new install starts the installed build" "0" "$(status wait_for 'grep -q "the server is up" /tmp/entry3.log' 60)"
check "after all five attempts" "5" "$(wc -l </tmp/steamcmd-calls)"
check "with the old build's record back" "1" "$(grep -c '"99"' "${acf}")"
kill -TERM "${entry}"
wait_for '! kill -0 ${entry} 2>/dev/null' 20

# A stop between the two left only the copy: the next start puts it back before updating.
mv "${acf}" "${acf}.pre-fresh"
rm -f /tmp/steam-down
: >/tmp/steamcmd-calls
/opt/flux/flux-entrypoint.sh >/tmp/entry4.log 2>&1 &
entry=$!
check "an interrupted new install is picked up again" "0" "$(status wait_for 'grep -q "the server is up" /tmp/entry4.log' 40)"
check "through the same 0x6 path" "2" "$(wc -l </tmp/steamcmd-calls)"
kill -TERM "${entry}"
wait_for '! kill -0 ${entry} 2>/dev/null' 20
rm -f /tmp/steam-0x6

# A bad port stops the container instead of starting a server nobody can reach.
BT_PORT=80 /opt/flux/flux-entrypoint.sh >/tmp/entry5.log 2>&1
check "a bad BT_PORT ends the container with 42" "42" "$?"

printf '\n%d passed, %d failed\n' "${pass}" "${fail}"
[ "${fail}" = "0" ] || { echo '--- entrypoint log'; cat /tmp/entry.log; exit 1; }

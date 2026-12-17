#!/bin/bash
# Unit tests: the pure decisions in flux-lib.sh and fluxbt.py's file handling. No Docker, no
# Steam, no game. Run from the repository root.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
# The daily restart is in TZ: the expectations below are UTC unless a test sets its own.
export TZ=UTC

# shellcheck source=scripts/flux-lib.sh
FLUX_LOG="" source scripts/flux-lib.sh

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
tmp="$(mktemp -d)"
trap 'rm -rf "${tmp}"' EXIT

# --- Inputs ------------------------------------------------------------------------------------
check "27015 is a port" "27015" "$(flux_game_port 27015)"
check "unset BT_PORT is 27015" "27015" "$(flux_game_port)"
check "a leading zero is not octal" "7778" "$(flux_game_port 07778)"
check "empty means the default" "27015" "$(flux_game_port '')"
check "port 80 is refused" "1" "$(status flux_game_port 80)"
check "65535 is refused (the query port is the next one)" "1" "$(status flux_game_port 65535)"
check "a word is not a port" "1" "$(status flux_game_port abc)"
check "restart time 5:00" "05:00" "$(flux_restart_time 5:00)"
check "restart time off" "" "$(flux_restart_time off)"
check "restart time 24:00 refused" "1" "$(status flux_restart_time 24:00)"
check "restart time words refused" "1" "$(status flux_restart_time noon)"
# 2026-10-11 12:00 UTC = 1791720000
check "next 05:00 after noon is tomorrow" "$((1791720000 - 43200 + 86400 + 18000))" "$(flux_next_daily 1791720000 05:00)"
check "next 13:30 after noon is today" "$((1791720000 + 5400))" "$(flux_next_daily 1791720000 13:30)"
check "the time is the zone's (Lisbon is UTC+1 in October)" "$((1791720000 + 5400 - 3600))" "$(TZ=Europe/Lisbon flux_next_daily 1791720000 13:30)"
dst_now="$(TZ=Europe/Stockholm date -d 2026-10-25T00:40:00 +%s)"
check "on the 25-hour day the restart is not run again at once" "$((dst_now + 1490 * 60))" "$(TZ=Europe/Stockholm flux_next_daily "${dst_now}" 00:30)"
dst_now="$(TZ=Europe/Stockholm date -d 2027-03-28T00:10:00 +%s)"
check "a time skipped by spring-forward still fires" "$((dst_now + 140 * 60))" "$(TZ=Europe/Stockholm flux_next_daily "${dst_now}" 02:30)"

# --- Restart budget ----------------------------------------------------------------------------
check "old restarts drop out of the window" "950 990" "$(flux_restarts_in_window 1000 100 800 950 990)"
check "a crash counts" "0" "$(status flux_restart_counts 'the server ended on its own (exit 139)')"
check "a game update does not count" "1" "$(status flux_restart_counts 'planned: game update 1 -> 2')"
check "a panel restart does not count" "1" "$(status flux_restart_counts 'requested: from the panel')"
check "prune keeps the newest" "c d" "$(flux_files_to_prune 2 a b c d | tr '\n' ' ' | sed 's/ $//')"

# --- Steam builds ------------------------------------------------------------------------------
cat >"${tmp}/manifest.acf" <<'EOF'
"AppState"
{
	"appid"		"1026340"
	"buildid"		"27422246"
}
EOF
check "installed build" "27422246" "$(flux_installed_build "${tmp}/manifest.acf")"
check "public build from app_info" "25900000" "$(printf '%s\n' '"1026340"' '{' '"depots"' '{' '"branches"' '{' '"public"' '{' '"buildid"		"25900000"' '}' '"beta"' '{' '"buildid"		"1"' '}' | flux_public_build)"

# --- fluxbt.py ---------------------------------------------------------------------------------
data="${tmp}/data"
srv="${tmp}/server"
mkdir -p "${srv}/Data" "${srv}/flux-logs" "${data}"
cp tests/fixtures/permissionpresets.xml "${srv}/Data/permissionpresets.xml"
bt() { # VAR=value... command args: fluxbt.py with exactly these variables
  local vars=()
  while [[ "${1:-}" == *=* ]]; do vars+=("$1"); shift; done
  env -i PATH="${PATH}" FLUX_DATA_DIR="${data}" FLUX_SERVER_DIR="${srv}" FLUX_ROSTER_CACHE="${tmp}/roster.json" \
    FLUX_RESTART_MARKER="${tmp}/restart-marker" "${vars[@]}" python3 scripts/fluxbt.py "$@"
}
jget() { python3 -c 'import json,sys
d=json.load(open(sys.argv[1]))
for k in sys.argv[2].split("."):
    d=d[int(k)] if isinstance(d,list) else d.get(k)
print(json.dumps(d) if isinstance(d,(dict,list)) else d)' "$@"; }
jout() { python3 -c 'import json,sys
d=json.load(sys.stdin)
for k in sys.argv[1].split("."):
    d=d[int(k)] if isinstance(d,list) else d.get(k)
print(json.dumps(d) if isinstance(d,(dict,list)) else d)' "$@"; }
attr() { python3 -c 'import sys,xml.etree.ElementTree as ET
r=ET.parse(sys.argv[1]).getroot()
n=r
if len(sys.argv)>3:
    n=[c for c in r if c.tag.lower()==sys.argv[3]][0]
print(n.get(sys.argv[2]))' "$@"; }
cfg="${data}/Config/serversettings.xml"

# A first start has no serversettings.xml: apply writes the deploy's part.
bt BT_PORT=41234 apply >"${tmp}/notes"
check "the port is the deploy's" "41234" "$(attr "${cfg}" port)"
check "the query port is the next one" "41235" "$(attr "${cfg}" queryport)"
check "UPnP is off" "False" "$(attr "${cfg}" enableupnp)"
bt apply >/dev/null
check "no port set is 27015" "27015" "$(attr "${cfg}" port)"
bt BT_PORT=80 apply >/dev/null
check "a bad port falls back to 27015" "27015" "$(attr "${cfg}" port)"

# Environment settings.
bt BT_SERVER_NAME="My Sub" BT_MAX_PLAYERS=12 BT_PUBLIC=true BT_PASSWORD=pw1 BT_PLAYSTYLE=roleplay BT_LANGUAGE=German apply >/dev/null
check "the name" "My Sub" "$(attr "${cfg}" ServerName)"
check "max players" "12" "$(attr "${cfg}" MaxPlayers)"
check "public" "True" "$(attr "${cfg}" IsPublic)"
check "the password" "pw1" "$(attr "${cfg}" password)"
check "a choice is spelled the game's way" "Roleplay" "$(attr "${cfg}" PlayStyle)"
bt BT_MAX_PLAYERS=99 apply >"${tmp}/notes"
check "17 or more players is refused, and said" "1" "$(grep -c 'WARN BT_MAX_PLAYERS' "${tmp}/notes")"
check "and the file keeps the last value" "12" "$(attr "${cfg}" MaxPlayers)"
bt BT_MAX_PLAYERS= BT_SERVER_NAME= apply >/dev/null
check "empty variables leave the file's value" "My Sub" "$(attr "${cfg}" ServerName)"

# The panel: pending edits, applied on the next start, then gone.
check "the panel takes settings" "0" "$(status bt set-settings '{"server": {"MaxPlayers": 10, "RespawnMode": "permadeath", "AllowFriendlyFire": false}, "campaign": {"WorldHostility": "high", "OxygenMultiplier": 1.5}, "password": "abc"}')"
check "they are pending" "6" "$(bt status | jout pending)"
check "the file is not touched yet" "12" "$(attr "${cfg}" MaxPlayers)"
bt apply >/dev/null
check "applied: players" "10" "$(attr "${cfg}" MaxPlayers)"
check "applied: a choice" "Permadeath" "$(attr "${cfg}" RespawnMode)"
check "applied: a toggle" "False" "$(attr "${cfg}" AllowFriendlyFire)"
check "applied: the campaign block" "High" "$(attr "${cfg}" WorldHostility campaignsettings)"
check "applied: a decimal" "1.5" "$(attr "${cfg}" OxygenMultiplier campaignsettings)"
check "applied: the password" "abc" "$(attr "${cfg}" password)"
check "and no longer pending" "0" "$(bt status | jout pending)"
check "the environment does not lock a setting (it is an initial value)" "0" "$(status bt BT_MAX_PLAYERS=8 set-settings '{"server": {"MaxPlayers": 9}}')"
bt BT_MAX_PLAYERS=12 BT_SERVER_NAME="My Sub" apply >/dev/null
check "the same deployment value does not overwrite the panel's later" "9" "$(attr "${cfg}" MaxPlayers)"
bt BT_MAX_PLAYERS=15 apply >/dev/null
check "a CHANGED deployment value is applied again" "15" "$(attr "${cfg}" MaxPlayers)"
bt set-settings '{"server": {"MaxPlayers": 10}}' >/dev/null
bt BT_MAX_PLAYERS=15 apply >/dev/null
check "and the panel wins after that" "10" "$(attr "${cfg}" MaxPlayers)"
check "a value out of range is refused" "2" "$(status bt set-settings '{"server": {"MaxPlayers": 17}}')"
check "an unknown setting is refused" "2" "$(status bt set-settings '{"server": {"Port": 1}}')"
check "a wrong choice is refused" "2" "$(status bt set-settings '{"server": {"RespawnMode": "never"}}')"
check "the port is not the panel's" "2" "$(status bt set-settings '{"server": {"port": 1}}')"
check "a bad toggle is refused" "2" "$(status bt set-settings '{"server": {"IsPublic": "maybe"}}')"
check "settings answer with the schema" "int" "$(bt settings | jout schema.server.MaxPlayers.type)"
bt set-settings '{"server": {"ServerName": "x"}}' >/dev/null
bt reset-settings >/dev/null
check "reset replaces the pending edits by the reset itself" "1" "$(bt status | jout pending)"
check "and the settings say a reset waits" "True" "$(bt settings | jout pending.reset)"
# A key the panel did not touch keeps what the file has (an owner's change in the game).
sed -i 's/ServerMessageText=""/ServerMessageText="from the game"/' "${cfg}" 2>/dev/null || true
bt set-settings '{"server": {"MaxPlayers": 6}}' >/dev/null
bt apply >/dev/null
check "an untouched key is kept" "6" "$(attr "${cfg}" MaxPlayers)"

# Hostile and broken input (found by the verifier): nothing wipes the file or crashes.
bt set-settings '{"server": {"ServerName": "a\uffffb\u0001c"}, "password": "keepme"}' >/dev/null
bt apply >/dev/null
bt apply >/dev/null
check "a character XML cannot hold is dropped, and the file still reads" "keepme" "$(attr "${cfg}" password)"
check "and the name is what is left" "abc" "$(attr "${cfg}" ServerName)"
check "a lone surrogate is dropped, not a crash" "0" "$(bt set-settings '{"server": {"ServerName": "x\ud800y"}}' >/dev/null 2>&1; echo $?)"
bt apply >/dev/null 2>&1
check "and the name is what is left" "xy" "$(attr "${cfg}" ServerName)"
check "infinity is refused" "2" "$(status bt set-settings '{"server": {"MaxPlayers": "inf"}}')"
check "1e400 is refused" "2" "$(status bt set-settings '{"server": {"MaxPlayers": "1e400"}}')"
check "NaN is refused" "2" "$(status bt set-settings '{"server": {"TraitorProbability": "nan"}}')"
check "null is refused" "2" "$(status bt set-settings '{"server": {"ServerName": null}}')"
check "a list is refused" "2" "$(status bt set-settings '{"server": {"ServerName": ["x"]}}')"
check "a section that is not an object is refused" "2" "$(status bt set-settings '{"server": "x"}')"
printf '<serversettings ServerName="x" password="keepme"' >"${cfg}"
bt apply >/dev/null 2>&1
check "an unreadable settings file is set aside, not lost" "1" "$(find "${data}/Config" -name "serversettings.xml.broken-*" | wc -l)"
check "and the server gets a working file" "27015" "$(attr "${cfg}" port)"
check "a blank number in the environment is the default" "0" "$(status bt FLUX_MOD_MAX_BYTES= FLUX_BACKUP_MIN_AGE_MINUTES= status)"
bt BT_MAX_PLAYERS=1e999 BT_PORT=30000 apply >/dev/null 2>&1
check "an absurd BT_MAX_PLAYERS does not stop the port from being written" "30000" "$(attr "${cfg}" port)"
rm -f "${data}"/Config/serversettings.xml.broken-*
bt BT_PORT=27015 apply >/dev/null

# Permissions and bans.
perm="${data}/Config/clientpermissions.xml"
check "the panel's admins" "0" "$(status bt set-admins '{"admins": [{"id": "76561198000000001", "name": "Cap", "preset": "Admin"}, {"id": "76561198000000002", "name": "Mod", "preset": "Moderator"}], "bans": [{"id": "76561198000000003", "name": "Bad", "reason": "grief"}]}')"
bt apply >/dev/null
check "two accounts" "2" "$(grep -c '<Client ' "${perm}")"
check "an Admin has everything" "1" "$(grep -c 'permissions="All"' "${perm}")"
check "presets bring their commands (the Admin and Moderator presets both have kick)" "2" "$(grep -c 'command name="kick" />' "${perm}")"
check "the account is written as the game reads it" "1" "$(grep -c 'STEAM64_76561198000000001' "${perm}")"
check "one ban" "1" "$(grep -c '<ban ' "${data}/Config/bannedplayers.xml")"
check "the answer names the preset" "Moderator" "$(bt admins | jout admins.1.preset)"
check "and keeps SteamID64s as strings (above 2^53)" "str" "$(bt admins | python3 -c 'import json,sys;print(type(json.load(sys.stdin)["admins"][0]["id"]).__name__)')"
check "BT_ADMINS adds" "0" "$(status bt BT_ADMINS=76561198000000009 apply)"
check "three now" "3" "$(grep -c '<Client ' "${perm}")"
bt BT_ADMINS=76561198000000009 apply >/dev/null
check "BT_ADMINS twice adds once" "3" "$(grep -c '<Client ' "${perm}")"
bt set-admins '{"admins": [{"id": "76561198000000001", "name": "Cap", "preset": "Admin"}]}' >/dev/null
bt apply >/dev/null
check "the panel's list replaces the managed ones" "1" "$(grep -c '<Client ' "${perm}")"
check "and the bans stay when not sent" "1" "$(grep -c '<ban ' "${data}/Config/bannedplayers.xml")"
bt set-admins '{"bans": []}' >/dev/null
bt apply >/dev/null
check "an empty ban list lifts them" "0" "$(grep -c '<ban ' "${data}/Config/bannedplayers.xml")"
check "a bad SteamID is refused" "2" "$(status bt set-admins '{"admins": [{"id": "123"}]}')"
check "an unknown preset is refused" "2" "$(status bt set-admins '{"admins": [{"id": "76561198000000004", "preset": "God"}]}')"
bt apply >/dev/null
check "and not written" "0" "$(grep -c '76561198000000004' "${perm}")"
# An entry the panel does not manage (an endpoint) is left alone.
python3 - "${perm}" <<'PY'
import sys
p=sys.argv[1]
t=open(p).read().replace("</Clients>", '  <Client name="lan" endpoint="10.0.0.5" permissions="All" />\n</Clients>')
open(p,"w").write(t)
PY
bt set-admins '{"admins": []}' >/dev/null
bt apply >/dev/null
check "an endpoint entry is kept" "1" "$(grep -c 'endpoint="10.0.0.5"' "${perm}")"

# An entry that is already in the file keeps what it has (a hand-edited permission set, a ban's expiry).
python3 - "${perm}" "${data}/Config/bannedplayers.xml" <<'PY'
import sys
p, b = sys.argv[1], sys.argv[2]
open(p, "w").write('<Clients><Client name="Hand" accountid="STEAM64_76561198000000005" permissions="Kick,Ban"><command name="kick" /></Client></Clients>')
open(b, "w").write('<bannedplayers><banned name="Temp" accountid="STEAM64_76561198000000006" reason="x" expirationtime="2026-12-18T00:00:00" /></bannedplayers>')
PY
check "a hand-edited set is shown as Custom" "Custom" "$(bt admins | jout admins.0.preset)"
bt set-admins '{"admins": [{"id": "76561198000000005", "name": "Hand", "preset": "Custom"}], "bans": [{"id": "76561198000000006", "name": "Temp", "reason": "x"}]}' >/dev/null
bt apply >/dev/null
check "sent back unchanged it is kept" "permissions=\"Kick,Ban\"" "$(grep -o 'permissions="Kick,Ban"' "${perm}")"
check "a temporary ban keeps its expiry" "1" "$(grep -c 'expirationtime="2026-12-18T00:00:00"' "${data}/Config/bannedplayers.xml")"
check "an unknown preset is refused" "2" "$(status bt set-admins '{"admins": [{"id": "76561198000000007", "preset": "Bogus"}]}')"
check "a preset that is a list is refused" "2" "$(status bt set-admins '{"admins": [{"id": "76561198000000007", "preset": ["Admin"]}]}')"
bt set-admins '{"admins": []}' >/dev/null
bt apply >/dev/null

# The game's own forms (read from its source): STEAM_0:Y:N ids, preset="..." entries, binary ban times.
python3 - "${perm}" "${data}/Config/bannedplayers.xml" <<'PY'
import sys
open(sys.argv[1], "w").write('<ClientPermissions><Client name="Native" accountid="STEAM_0:1:19" preset="Moderator" /></ClientPermissions>')
open(sys.argv[2], "w").write('<bannedplayers><ban name="B" reason="r" accountid="STEAM_0:0:20" expirationtime="639000000000000000" /></bannedplayers>')
PY
check "a STEAM_0:Y:N id is the same account (76561197960265728 + 2*19 + 1)" "76561197960265767" "$(bt admins | jout admins.0.id)"
check "a preset= entry is read as that preset" "Moderator" "$(bt admins | jout admins.0.preset)"
check "a ban's id from STEAM_0:Y:N" "76561197960265768" "$(bt admins | jout bans.0.id)"
check "a ban's binary time is shown as a date" "2025" "$(bt admins | jout bans.0.expires | cut -c1-4)"
bt set-admins '{"admins": [{"id": "76561197960265767", "name": "Native", "preset": "Moderator"}], "bans": [{"id": "76561197960265768"}]}' >/dev/null
bt apply >/dev/null
check "and a panel save keeps the game's own entry, not a second one" "1" "$(grep -c '<Client ' "${perm}")"
check "and its ban with the expiry" "1" "$(grep -c 'expirationtime="639000000000000000"' "${data}/Config/bannedplayers.xml")"
bt set-admins '{"admins": [], "bans": []}' >/dev/null
bt apply >/dev/null

# Second-pass fixes: a rebuilt file is seeded again, a forgotten variable can be set back, in-game
# entries made after a panel save survive, wrong-typed state files do not stop the start.
rm -f "${cfg}"
bt BT_SERVER_NAME=Seeded BT_PASSWORD=pw1 apply >/dev/null
rm -f "${cfg}"
bt BT_SERVER_NAME=Seeded BT_PASSWORD=pw1 apply >/dev/null
check "a deleted settings file gets the deployment's name again" "Seeded" "$(attr "${cfg}" ServerName)"
check "and its password" "pw1" "$(attr "${cfg}" password)"
bt set-settings '{"server": {"ServerName": "Panel"}}' >/dev/null
bt BT_SERVER_NAME=Seeded apply >/dev/null
bt apply >/dev/null
bt BT_SERVER_NAME=Seeded apply >/dev/null
check "a variable cleared and set back to its old value applies again" "Seeded" "$(attr "${cfg}" ServerName)"
printf '{"server": 5, "campaign": [1], "password": {"x": 1}}' >"${data}/flux/settings-pending.json"
printf '{"admins": "abc", "bans": [5]}' >"${data}/flux/admins-pending.json"
check "wrong-typed pending files do not fail the apply" "0" "$(status bt apply)"
check "and are consumed" "0" "$(find "${data}/flux" -name "*-pending.json" | wc -l)"
mkdir -p "${data}/flux/backups"
printf '[1]' >"${data}/flux/backups/index.json"
check "a wrong-typed backup index does not stop a backup" "0" "$(status bt backup idx force)"
rm -f "${data}/flux/backups/index.json"
python3 - "${perm}" "${data}/Config/bannedplayers.xml" <<'PY'
import sys
open(sys.argv[1], "w").write('<Clients><Client name="Old" accountid="STEAM64_76561198000000011" permissions="All" /></Clients>')
open(sys.argv[2], "w").write('<bannedplayers><ban name="Old" accountid="STEAM64_76561198000000012" reason="r" /></bannedplayers>')
PY
bt set-admins '{"admins": [{"id": "76561198000000011", "preset": "Admin"}], "bans": [{"id": "76561198000000012"}]}' >/dev/null
python3 - "${perm}" "${data}/Config/bannedplayers.xml" <<'PY'
import sys
for path, add in ((sys.argv[1], '<Client name="InGame" accountid="STEAM_0:0:4242" permissions="Kick" /></Clients>'),
                  (sys.argv[2], '<ban name="Griefer" accountid="STEAM_0:1:999" reason="x" /></bannedplayers>')):
    s = open(path).read()
    open(path, "w").write(s.replace("</Clients>", add).replace("</bannedplayers>", add))
PY
bt apply >/dev/null
check "an admin made in the game after the panel's save is kept" "1" "$(grep -c 'STEAM_0:0:4242' "${perm}")"
check "and a ban made in the game" "1" "$(grep -c 'STEAM_0:1:999' "${data}/Config/bannedplayers.xml")"
bt set-admins '{"admins": [], "bans": []}' >/dev/null
bt apply >/dev/null

# The Steam query's player count (a second opinion beside the roster).
check "an A2S_INFO answer is read for its players" "3" "$(python3 - <<'PY'
import importlib.util, os, sys
os.environ["FLUX_DATA_DIR"] = "/tmp/x"
spec = importlib.util.spec_from_file_location("fb", "scripts/fluxbt.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
data = b"\xff\xff\xff\xffI\x11Name\x00Map\x00Dir\x00Game\x00\x00\x00\x03\x0c\x00dl"
print(m.parse_a2s_info(data))
PY
)"
check "anything else is not" "None" "$(python3 - <<'PY'
import importlib.util, os
os.environ["FLUX_DATA_DIR"] = "/tmp/x"
spec = importlib.util.spec_from_file_location("fb", "scripts/fluxbt.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
print(m.parse_a2s_info(b"junk"))
PY
)"

# Reset: defaults on the next apply, the password stays, a backup is made first, the file is not touched now.
bt set-settings '{"server": {"MaxPlayers": 5, "ServerName": "Keep Me Not"}, "password": "stays"}' >/dev/null
bt apply >/dev/null
rm -rf "${data}/flux/backups"
check "reset succeeds" "0" "$(status bt reset-settings)"
check "reset made a backup first" "1" "$(find "${data}/flux/backups" -name '*-barotrauma.tar.gz' | wc -l)"
check "reset leaves the file alone until the restart" "5" "$(attr "${cfg}" MaxPlayers)"
bt apply >/dev/null
check "reset keeps the password" "stays" "$(attr "${cfg}" password)"
check "reset drops the other settings" "None" "$(attr "${cfg}" MaxPlayers)"
check "and the apply still writes the port" "27015" "$(attr "${cfg}" port)"
# A password saved in the panel but not applied yet survives a reset.
bt set-settings '{"password": "newpw"}' >/dev/null
rm -rf "${data}/flux/backups"; bt reset-settings >/dev/null 2>&1; bt apply >/dev/null
check "a saved, unapplied password survives a reset" "newpw" "$(attr "${cfg}" password)"
# The deployment's password does not come back over the panel's after a reset.
bt BT_PASSWORD=envpw apply >/dev/null
bt set-settings '{"password": "panelpw"}' >/dev/null; bt BT_PASSWORD=envpw apply >/dev/null
rm -rf "${data}/flux/backups"; bt reset-settings >/dev/null 2>&1; bt BT_PASSWORD=envpw apply >/dev/null
check "a reset keeps the panel's password over the deployment's" "panelpw" "$(attr "${cfg}" password)"
# A broken file does not lose its password.
printf '<serversettings password="secret&amp;1" ' >"${cfg}"
rm -rf "${data}/flux/backups"; bt reset-settings >/dev/null 2>&1; bt apply >/dev/null
check "a broken file keeps its password through a reset" "secret&1" "$(attr "${cfg}" password)"
# The panel's backup button says what happened.
rm -rf "${data}/flux/backups"
check "backup-panel says made" "True" "$(bt backup-panel panel force 2>/dev/null | tail -1 | python3 -c 'import json,sys; print(json.load(sys.stdin)["made"])')"

check "a boolean is not a password" "2" "$(status bt set-settings '{"password": true}')"

check "name characters must be ranges" "2" "$(status bt set-settings '{"server": {"AllowedClientNameChars": "abc"}}')"
check "a range list is accepted" "0" "$(status bt set-settings '{"server": {"AllowedClientNameChars": "32-126,192-255"}}')"
check "patdown is a choice" "2" "$(status bt set-settings '{"campaign": {"PatdownProbability": "Lots"}}')"
check "a valid patdown is accepted" "0" "$(status bt set-settings '{"campaign": {"PatdownProbability": "High"}}')"
bt reset-settings >/dev/null 2>&1

# Clearing the deployment's password opens the server again; a password the panel set instead is left alone.
rm -rf "${data}/flux/backups"; bt reset-settings >/dev/null 2>&1; bt set-settings '{"password": ""}' >/dev/null; bt apply >/dev/null
bt BT_PASSWORD=abc apply >/dev/null
check "the deployment's password is applied" "abc" "$(attr "${cfg}" password)"
bt BT_PASSWORD= apply >/dev/null
check "cleared in the deployment: the server is open" "None" "$(attr "${cfg}" password)"
bt BT_PASSWORD=abc apply >/dev/null
bt set-settings '{"password": "mine"}' >/dev/null; bt BT_PASSWORD=abc apply >/dev/null
bt BT_PASSWORD= apply >/dev/null
check "a panel password survives the deployment's being cleared" "mine" "$(attr "${cfg}" password)"
rm -rf "${data}/flux/backups"; bt reset-settings >/dev/null 2>&1; bt apply >/dev/null

# Ten panel saves at once: none is lost.
bt reset-settings >/dev/null 2>&1; bt apply >/dev/null
pids=()
for i in 1 2 3 4 5 6 7 8 9 10; do
  bt set-settings "{\"server\": {\"KickAFKTime\": $((i * 10))}, \"campaign\": {\"MaxMissionCount\": $((i % 3 + 1))}}" >/dev/null &
  pids+=($!)
done
wait "${pids[@]}"
check "parallel saves all land" "True" "$(bt settings | python3 -c 'import json,sys;d=json.load(sys.stdin)["pending"];print("KickAFKTime" in d["server"] and "MaxMissionCount" in d["campaign"])')"
bt set-admins '{"admins": []}' >/dev/null &
bt set-settings '{"server": {"MaxPlayers": 3}}' >/dev/null &
wait
bt reset-settings >/dev/null 2>&1; bt apply >/dev/null

# Local mods are in a backup only when small.
mkdir -p "${data}/Mods/BackupProbe" && echo '<contentpackage name="BackupProbe"/>' >"${data}/Mods/BackupProbe/filelist.xml"
rm -rf "${data}/flux/backups"
bt backup mods-in force >/dev/null 2>&1
check "a small mod set is in the backup" "True" "$(bt backups | jout backups.0.mods)"
rm -rf "${data}/flux/backups"
bt FLUX_BACKUP_MODS_MAX_MB=0 backup mods-out force >/dev/null 2>&1
check "a big one is left out" "True" "$(bt backups | jout backups.0.modsLeftOut)"
check "and the backup is still made" "1" "$(find "${data}/flux/backups" -name '*-barotrauma.tar.gz' | wc -l)"
rm -rf "${data}/Mods/BackupProbe" "${data}/flux/backups"

# Workshop mods live on the node's local volume; the game's folder is a link to it.
wsdir="${data}/GameData/Daedalic Entertainment GmbH/Barotrauma/WorkshopMods/Installed"
check "the Workshop folder is a link after apply" "0" "$(bt apply >/dev/null; status test -L "${wsdir}")"
check "to the local volume" "${srv}/flux-steam/workshop-installed" "$(readlink "${wsdir}")"
rm "${wsdir}"; mkdir -p "${wsdir}/123456" && echo x >"${wsdir}/123456/filelist.xml"
bt apply >/dev/null
check "a copy an older version made is moved to the local volume" "0" "$(status test -f "${srv}/flux-steam/workshop-installed/123456/filelist.xml")"
check "and the folder is a link again" "0" "$(status test -L "${wsdir}")"
rm -rf "${srv}/flux-steam/workshop-installed/123456"

# The server log stays on: the supervisor and the roster read it.
check "SaveServerLogs is not the panel's" "2" "$(status bt set-settings '{"server": {"SaveServerLogs": "False"}}')"
cp "${cfg}" "${cfg}.keep"
printf '<serversettings SaveServerLogs="False" />' >"${cfg}"
bt apply >/dev/null
check "an apply turns the server log back on" "True" "$(attr "${cfg}" SaveServerLogs)"
mv "${cfg}.keep" "${cfg}"

# The roster, from log lines in the game's own words.
log="${srv}/flux-logs/current.log"
cat >"${log}" <<'EOF'
Barotrauma Dedicated Server 1.15.40.0 (ReleaseLinux, branch release/dlc-hotfix-2, revision dc101808c1)
[12/17/2026 16:00:00] ‖color:gui.orange‖Alice‖end‖ has joined the server.
[12/17/2026 16:00:10] Bob The Engineer has joined the server.
[12/17/2026 16:00:20] Carol has joined the server.
[12/17/2026 16:05:00] Alice has left the server.
[12/17/2026 16:06:00] Carol has been kicked from the server.
EOF
bt state running >/dev/null
check "the roster has who is on" "Bob The Engineer" "$(bt status | jout players.0)"
check "and only them" "1" "$(bt status | python3 -c 'import json,sys;print(len(json.load(sys.stdin)["players"]))')"
check "the version is read from the banner" "1.15.40.0" "$(bt status | jout version)"
check "players seen are remembered" "0" "$(status python3 -c 'import json,sys;sys.exit(0 if "Alice" in json.load(open(sys.argv[1])) or "Bob The Engineer" in json.load(open(sys.argv[1])) else 1)' "${data}/flux/players-seen.json")"
# The supervisor empties the log in place when it grows too big: who is on must not vanish with it.
: >"${tmp}/flux-log-rotated"
: >"${log}"
check "the roster survives the log being emptied on purpose" "Bob The Engineer" "$(bt status | jout players.0)"
printf '[12/17/2026 17:00:00] Dave has joined the server.\n' >>"${log}"
check "and new joins add to it" "2" "$(bt status | python3 -c 'import json,sys;print(len(json.load(sys.stdin)["players"]))')"
printf '[12/17/2026 17:00:10] Dave has left the server.\n' >>"${log}"
check "and leaves still count" "1" "$(bt status | python3 -c 'import json,sys;print(len(json.load(sys.stdin)["players"]))')"
bt state stopped >/dev/null
check "nobody is on when it is stopped" "0" "$(bt status | python3 -c 'import json,sys;print(len(json.load(sys.stdin)["players"]))')"

# The campaigns.
saves="${data}/GameData/Daedalic Entertainment GmbH/Barotrauma/Multiplayer"
mkdir -p "${saves}"
echo save >"${saves}/Crew One.save"
echo other >"${saves}/notes.txt"
check "saves are listed" "1" "$(bt saves | python3 -c 'import json,sys;print(len(json.load(sys.stdin)["saves"]))')"
check "by name" "Crew One.save" "$(bt saves | jout saves.0.name)"
check "a path is refused" "2" "$(status bt save-delete '../x.save')"
check "a non-save is refused" "2" "$(status bt save-delete notes.txt)"
echo crew >"${saves}/Crew One_CharacterData.xml"
check "a save says it has its crew file" "True" "$(bt saves | jout saves.0.characters)"
check "deleting a save" "0" "$(status bt save-delete 'Crew One.save')"
check "removes it" "1" "$(status test -f "${saves}/Crew One.save")"
check "and its crew file with it" "1" "$(status test -f "${saves}/Crew One_CharacterData.xml")"

check "after a backup of it" "1" "$(bt backups | python3 -c 'import json,sys;print(sum(1 for b in json.load(sys.stdin)["backups"] if "Crew One.save" in b["saves"]))')"

# Mods.
mkdir -p "${tmp}/zip/CoolMod/Assets"
printf '<contentpackage name="Cool Mod" modversion="1.2.0" />' >"${tmp}/zip/CoolMod/filelist.xml"
echo x >"${tmp}/zip/CoolMod/Assets/a.bin"
(cd "${tmp}/zip" && python3 -c 'import zipfile,os
z=zipfile.ZipFile("../cool.zip","w")
for r,_,fs in os.walk("CoolMod"):
    for f in fs: z.write(os.path.join(r,f))')
check "a mod archive installs" "CoolMod" "$(bt mod-install "${tmp}/cool.zip" | jout dir)"
check "with its files" "0" "$(status test -f "${data}/Mods/CoolMod/Assets/a.bin")"
check "the list reads its name" "Cool Mod" "$(bt mods | jout local.0.name)"
check "installing it twice is refused" "2" "$(status bt mod-install "${tmp}/cool.zip")"
mkdir -p "${data}/Config"
cat >"${data}/Config/config_player.xml" <<'EOF'
<config version="1.15.40.0"><contentpackages><corepackage path="Content/ContentPackages/Vanilla.xml" /><regularpackages /></contentpackages></config>
EOF
bt apply >/dev/null
check "an enabled mod is in the game's list" "LocalMods/CoolMod/filelist.xml" "$(grep -o 'LocalMods/CoolMod/filelist.xml' "${data}/Config/config_player.xml")"
bt mod-enable CoolMod off >/dev/null
bt apply >/dev/null
check "a disabled mod is not" "0" "$(grep -c 'CoolMod' "${data}/Config/config_player.xml")"
check "but stays on disk" "0" "$(status test -d "${data}/Mods/CoolMod")"
check "and the list says off" "False" "$(bt mods | jout local.0.enabled)"
bt mod-enable CoolMod on >/dev/null
bt apply >/dev/null
check "on puts it back" "1" "$(grep -c 'CoolMod' "${data}/Config/config_player.xml")"
check "the game's core package is untouched" "1" "$(grep -c 'Vanilla.xml' "${data}/Config/config_player.xml")"
python3 -c 'import zipfile; z=zipfile.ZipFile("'"${tmp}"'/evil.zip","w"); z.writestr("../../escape/filelist.xml","{}")'
check "an archive leaving the folder is refused" "2" "$(status bt mod-install "${tmp}/evil.zip")"
python3 -c 'import zipfile; z=zipfile.ZipFile("'"${tmp}"'/abs.zip","w"); z.writestr("Mod/filelist.xml","{}"); z.writestr("Mod//tmp/flux-zipslip-proof","x")'
check "an absolute path after the folder is refused" "2" "$(status bt mod-install "${tmp}/abs.zip")"
check "and nothing was written there" "1" "$(status test -e /tmp/flux-zipslip-proof)"
python3 -c 'import zipfile; z=zipfile.ZipFile("'"${tmp}"'/bs.zip","w"); z.writestr("Mod/filelist.xml","{}"); z.writestr("Mod\\..\\x","x")'
check "a backslash path is refused" "2" "$(status bt mod-install "${tmp}/bs.zip")"
python3 -c 'import zipfile,shutil; z=zipfile.ZipFile("'"${tmp}"'/1734000000001-Flat.zip","w"); z.writestr("filelist.xml","<contentpackage name=\"Flat\"/>")'
cp "${tmp}/1734000000001-Flat.zip" "${tmp}/1734000000002-Flat.zip"
check "a flat zip is named for the mod, not the upload time" "Flat" "$(bt mod-install "${tmp}/1734000000001-Flat.zip" | jout dir)"
check "so a second upload of it is refused" "2" "$(status bt mod-install "${tmp}/1734000000002-Flat.zip")"
bt mod-remove Flat >/dev/null
python3 -c 'import zipfile; z=zipfile.ZipFile("'"${tmp}"'/nomod.zip","w"); z.writestr("readme.txt","hi")'
check "an archive without a filelist.xml is refused" "2" "$(status bt mod-install "${tmp}/nomod.zip")"
check "a mod name with a slash is refused" "2" "$(status bt mod-remove '../flux')"
check "removing a mod" "0" "$(status bt mod-remove CoolMod)"
check "removes it" "1" "$(status test -d "${data}/Mods/CoolMod")"
check "a Workshop id must be a number" "2" "$(status bt workshop-add 'not a mod')"

# Restart marker and the panel's restart.
check "a restart with no server is refused" "3" "$(status bt restart)"

# Backups and restore.
rm -rf "${data}/flux/backups"
echo save >"${saves}/Crew Two.save"
check "a backup is made" "1" "$(bt backup 'test' force | grep -c 'backup (test)')"
check "it lists the saves" "Crew Two.save" "$(bt backups | jout backups.0.saves.0)"
check "a second one within the hour is skipped" "1" "$(bt backup 'again' | grep -c skipped)"
name="$(bt backups | jout backups.0.name)"
rm -f "${saves}/Crew Two.save"
sleep 1
echo changed >"${data}/Config/extra.txt"
check "restoring a backup" "0" "$(status bt restore "${name}")"
check "is pending" "${name}" "$(bt backups | jout pending)"
bt do-restore >/dev/null
check "the save is back" "0" "$(status test -f "${saves}/Crew Two.save")"
check "and a safety backup was made first" "2" "$(bt backups | python3 -c 'import json,sys;print(len(json.load(sys.stdin)["backups"]))')"
check "a name that is not a backup is refused" "2" "$(status bt restore '../../etc/passwd')"
# Restoring the OLDEST backup of a full set keeps it (the safety backup must not prune it).
rm -rf "${data}/flux/backups"
for i in 01 02 03; do
  mkdir -p "${data}/flux/backups"
  tar -czf "${data}/flux/backups/202612${i}-120000-barotrauma.tar.gz" -C "${data}" Config 2>/dev/null
done
oldest=20261201-120000-barotrauma.tar.gz
bt FLUX_BACKUP_KEEP=3 restore "${oldest}" >/dev/null
bt FLUX_BACKUP_KEEP=3 do-restore >/dev/null
check "the backup being restored survives the safety backup's pruning" "0" "$(status test -f "${data}/flux/backups/${oldest}")"
check "a finished restore leaves no pending request" "None" "$(bt backups | jout pending)"
echo "{\"backup\": \"${oldest}\", \"tries\": 2}" >"${data}/flux/restore-pending.json"
check "a request that already failed twice is given up" "restore: given up" "$(bt do-restore | grep -o 'restore: given up')"
check "and removed" "None" "$(bt backups | jout pending)"
# A link in the data is left out of a backup, and the backup restores.
ln -sf /etc/passwd "${data}/Mods/evil" 2>/dev/null || true
check "a backup with a link in the data is made" "1" "$(bt backup linky force | grep -c 'backup (linky)')"
newest="$(bt backups | jout backups.0.name)"
check "and has no link in it" "0" "$(tar -tvzf "${data}/flux/backups/${newest}" | grep -c '^l')"
rm -f "${data}/Mods/evil"
# A failed backup stops a deletion.
echo save >"${saves}/Keep.save"
sleep 1
chmod 555 "${data}/flux/backups"
if [ "$(id -u)" != "0" ]; then
  check "a save is kept when the backup before deleting it failed" "3" "$(status bt FLUX_BACKUP_MIN_AGE_MINUTES=0 save-delete Keep.save)"
  check "and still there" "0" "$(status test -f "${saves}/Keep.save")"
fi
chmod 755 "${data}/flux/backups"
# Pruning: the newest N, the newest older than a day, the newest older than a week.
check "pruning keeps the newest and one per age" "20261217-120000-barotrauma.tar.gz 20261216-120000-barotrauma.tar.gz 20261201-120000-barotrauma.tar.gz" "$(python3 - <<'PY'
import importlib.util, time, calendar
spec = importlib.util.spec_from_file_location("fluxbt", "scripts/fluxbt.py"); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
names = ["20261217-120000", "20261217-110000", "20261216-120000", "20261215-120000", "20261201-120000", "20261120-120000"]
names = [n + "-barotrauma.tar.gz" for n in names]
now = calendar.timegm(time.strptime("20261217-130000", "%Y%m%d-%H%M%S"))
kept = m.backups_to_keep(names, 1, now)
print(" ".join(n for n in names if n in kept))
PY
)"

# Game updates that did not land.
mkdir -p "${srv}/steamapps"
printf '"AppState"\n{\n\t"buildid"\t\t"100"\n}\n' >"${srv}/steamapps/appmanifest_1026340.acf"
bt update-target 999 >/dev/null
bt update-check >/dev/null
check "an update target that was not reached is remembered" "0" "$(status test -f "${data}/flux/update-failed.json")"
check "and skipped" "0" "$(status bt update-skip 999)"
check "another build is not" "1" "$(status bt update-skip 1000)"

# The restart marker's earliest time.
printf 'requested: x\nnotbefore=123\n' >"${tmp}/marker"
check "the marker's earliest time" "123" "$(flux_marker_not_before "${tmp}/marker")"
check "no marker is 0" "0" "$(flux_marker_not_before "${tmp}/nothing")"

# --- Result ------------------------------------------------------------------------------------
echo "${pass} passed, ${fail} failed"
[ "${fail}" -eq 0 ]

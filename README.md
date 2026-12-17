# barotrauma-server-flux

The Barotrauma dedicated server for [Flux](https://runonflux.io), as
`runonflux/barotrauma-server-flux`. The game's native Linux server (Steam app 1026340, anonymous
download), installed and updated with SteamCMD on every start, under a supervisor that:

- writes `serversettings.xml` (about 120 settings, plus the campaign block), `clientpermissions.xml`,
  `bannedplayers.xml` and the mod list in `config_player.xml` from the environment and from the
  hub's panel, so nobody edits a file
- keeps the settings, permissions, bans, campaign saves and mods on the data volume (links from the
  install), so a move to another node loses nothing
- adds Steam Workshop mods by id (downloaded anonymously at the next start) and unpacks local mod
  archives
- restarts the server in place when it ends on its own, with a restart budget
- follows game updates: an outdated server refuses players on the new client, so a newer build on
  Steam means a restart onto it, as soon as nobody is playing (at most an hour later)
- restarts it daily at `BT_RESTART_TIME` (in `TZ`) if asked, on an empty server if one comes within the hour
- makes a backup (settings, permissions, bans, campaigns, local mods, the Workshop list) on start and
  every 6 hours, kept so a crash loop can never rotate the good ones away, and restores one when
  the panel asks (after a safety backup)
- does not restart for the same failed game update more than once every 6 hours
- gives the hub a JSON status, the settings (with their schema), the campaigns, the permissions
  and bans, and the mods

## Volumes

| Path | Flux mount | What |
|---|---|---|
| `/mnt/barotrauma/data` | `g:` (synced) | `Config/` (serversettings.xml, config_player.xml, clientpermissions.xml, bannedplayers.xml), `GameData/` (the game's XDG data folder: `Daedalic Entertainment GmbH/Barotrauma/Multiplayer` holds the campaigns, `WorkshopMods/Installed` the Workshop mods), `Mods/` (local mods), `flux/` (state, the panel's pending edits, backups) |
| `/mnt/barotrauma/server` | `ml:server` (local) | the game install (about 240 MB), the server's output and `flux-logs/flux.log` (5 MB, one `.1`). Downloaded again on a new node |

Spec: `g:/mnt/barotrauma/data|ml:server:/mnt/barotrauma/server`.

## Ports

Two consecutive UDP ports. The game's (Lidgren) is `BT_PORT` (default 27015), written into
`serversettings.xml` as `port`; `queryport` is the next one (27016). With `BT_PUBLIC=true` the server
opens an A2S query socket on the query port (measured: it answers `A2S_INFO` with the name, players
and max), which is the Steam listing, so a listed server needs **both** ports reachable. The server
advertises the ports it binds, so each public port and its container port must be the same number
(the spec fixes 27015/27016; the hub can roll a consecutive pair at deploy time and passes the first as
`BT_PORT`).

`flux-bt status` also reports `queryPlayers`, that query's own player count (only while the server is
listed); the restart gate and the hub use the larger of it and the roster read off the log.

## Environment

A setting variable (`BT_SERVER_NAME`, `BT_PASSWORD`, `BT_MAX_PLAYERS`, `BT_PUBLIC`, `BT_MESSAGE`,
`BT_PLAYSTYLE`, `BT_LANGUAGE`) is an **initial value**: it is written when the deployment's value is
new or changed (remembered in `flux/env-seeds.json`), and after that the panel, and the owner's
changes in the game, own the setting, so the settings page is never locked. `BT_PORT` and
`BT_ADMINS` are applied on every start (the port is the deploy's; admins are only ever added). A
variable that is not set, **or set empty** (the marketplace writes every declared parameter, blank
ones as `NAME=`), changes nothing.

| Variable | Setting | |
|---|---|---|
| `BT_PORT` | `port` | 1024-65534, default 27015 |
| `BT_SERVER_NAME` | `ServerName` | up to 60 characters |
| `BT_PASSWORD` | `password` | empty = open |
| `BT_MAX_PLAYERS` | `MaxPlayers` | 1-16 (the game's own ceiling, `NetConfig.MaxPlayers`) |
| `BT_PUBLIC` | `IsPublic` | listed in the in-game browser |
| `BT_MESSAGE` | `ServerMessageText` | shown to players joining |
| `BT_PLAYSTYLE` | `PlayStyle` | `Serious`, `Casual`, `Roleplay`, `Rampage` |
| `BT_LANGUAGE` | `Language` | |
| `BT_ADMINS` | `clientpermissions.xml` | SteamID64s, comma separated, made Admin. Adds, never removes |
| `BT_RESTART_TIME` | | `HH:MM`, a daily restart, in `TZ` (UTC when unset). Empty = none |
| `TZ` | | the time zone of `BT_RESTART_TIME` |

Supervisor knobs: `FLUX_BACKUP_HOURS` (6), `FLUX_BACKUP_KEEP` (10, plus the newest older than a day
and the newest older than a week), `FLUX_BACKUP_MIN_AGE_MINUTES` (60), `FLUX_GAME_LOG_MAX_BYTES`
(50 MB), `FLUX_MOD_MAX_BYTES` (512 MB unpacked), `FLUX_UPDATE_CHECK_MINUTES` (30, 0 = off),
`FLUX_UPDATE_WAIT_MINUTES` (60), `FLUX_RESTART_WAIT_MINUTES` (60), `FLUX_RESTART_MAX_ATTEMPTS` (5 in
`FLUX_RESTART_WINDOW` 3600 s, then exit 42), `SKIP_UPDATE`.

## For the hub

Commands, run through appexec. Each prints one JSON document.

| Command | |
|---|---|
| `flux-bt status` | `state` (`updating`, `starting`, `running`, `restarting`, `crashed`, `stopped`), `generation` (counts the starts: wait for it to move after a restart), `players` (the roster read off the game's log), `queryPlayers` (the Steam query's count on the game port + 1, answered while the server is listed; the hub shows the larger of the two), `version`, `build`, `server` (name, max players, public, password set, port), `pending` (edits waiting for a restart), `nextRestart`, `updateWaiting` |
| `flux-bt connect` | port, query port, password, name, max players |
| `flux-bt settings` | every setting's current value, the panel's pending edits, and the **schema** (type, range, choices) so the hub renders the form from the image, not from a copy |
| `flux-bt set-settings '<json>'` | `{"server": {...}, "campaign": {...}, "password": "..."}`. All or nothing: an unknown key or a bad value refuses the call (exit 2, `errors` per key) |
| `flux-bt reset-settings` | every setting back to the game's defaults on the next start (backup first; keeps the password in force, the admins, bans, campaigns and mods; the deployment's initial values apply again) |
| `flux-bt saves` / `save-delete <name>` | the campaigns (a backup is made before one is deleted) |
| `flux-bt admins` / `set-admins '<json>'` | accounts with a permission preset, bans, the presets (from the game's own `permissionpresets.xml`), and the players seen. Every SteamID64 is a STRING (above 2^53) |
| `flux-bt mods` / `mod-install <zip>` / `mod-enable <dir> on\|off` / `mod-remove <dir>` | local mods (`filelist.xml`). Archives over 512 MB unpacked are refused; absolute, `..`, empty-segment and backslash paths and symlink entries are refused |
| `flux-bt workshop-add <id or URL>` / `workshop-enable <id> on\|off` / `workshop-remove <id>` | Steam Workshop mods; the id is checked against Steam's public API (must be a Barotrauma item). Downloaded at the next start |
| `flux-bt restart` | a restart in place (how the panel applies the above): returns at once, the supervisor stops the server and starts it again |
| `flux-bt backups` / `restore <name>` | the backups (name, size, time, why, saves); a restore on the next start, after a safety backup, the server restarted now |

Why "on the next start": the server owns its files while it runs and rewrites `serversettings.xml`
on every start (flags included) and writes the permission and ban files as they change, so an edit
made under it would be undone. The panel's edits are kept as pending and written by `apply` just
before the server starts. A key the panel did not touch keeps whatever the file has, so a change an
owner made in the game's own settings screen survives.

## Measured (build 27422246, version 1.15.40.0, 2026-12-17)

- Install 236 MB. Up in ~4 s on a started image; ~230 MB RAM and ~1% of a core with nobody on.
- `SIGTERM` exits in 0.3-0.7 s (143), **without writing anything**: the game saves a campaign at the
  end of a round, not on quit. The backups and the panel's wait-for-empty protect it.
- A UDP socket on the game port (dual-stack) and, with `IsPublic=true`, an A2S query socket on port+1.
- No console: stdin is ignored (a pipe, a FIFO, `-simpleio`), and with a pty the server asks the
  terminal for the cursor position and waits. Admins act in game.
- Output redirected to a file is plain text (no cursor drawing).
- `serversettings.xml` is rewritten on every start, command-line flags included, so flags are never
  used (they would overwrite the panel's value in the file). The symlinks to the data volume survive
  the server's writes.
- First `app_update` on a fresh container answers `Missing configuration` now and then: the update
  step runs `app_info_update` and `app_update` twice, and retries.
- Workshop items download anonymously (`+workshop_download_item 602960 <id>`), and the server loads a
  package listed in `config_player.xml` by its absolute path (a mod's plugin printed its load line).
- The log lines the roster is read from (game text, `servermessage.joinedserver` ...):
  `<name> has joined the server.`, `has left the server.`, `has disconnected.`, `has been kicked/banned
  from the server.`. **Not yet seen with a real client**: only the game's own strings were checked.
- `clientpermissions.xml` and `bannedplayers.xml` entries are written with `accountid="STEAM64_<id>"`;
  the game's parser accepts the `STEAM64_` and `STEAM_1:` prefixes (strings in the binary). **Not yet
  tried with a real client.**

## Versions

- **1.0.2**: backups keep the local mods only while they are small (`FLUX_BACKUP_MODS_MAX_MB`, default 100; the mod list is always in) and
  the backup list no longer decompresses every archive; Workshop mods live on the node's local volume (the game's folder is a link to
  it) instead of being copied into the synced data volume; a restore request survives a kill (two tries); the panel's
  backup says when mods were left out.
- **1.0.1**: a mod zip can no longer write outside its folder (`Mod//abs/path`); the roster survives the log being
  emptied and `status` reads the log incrementally; `docker stop` during a failing SteamCMD is a clean stop; clearing
  `BT_PASSWORD` in the deployment opens the server; panel saves are serialised (flock); daily restart across DST;
  a campaign's `_CharacterData.xml` is listed and deleted with it; flat mod zips are named for the mod.
- **1.0.0**: first release.

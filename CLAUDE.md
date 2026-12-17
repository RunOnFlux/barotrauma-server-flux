# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A **Docker image repo**, not an application: the Barotrauma dedicated server for Flux,
`runonflux/barotrauma-server-flux`. steamcmd/steamcmd:ubuntu-24, the game's native Linux server and a
supervisor in bash. Same family as `~/work/corekeeper-server-flux` and `~/work/unturned-server-flux`;
read them for the patterns this one follows.

The rule that shapes everything: **the container supervises its own server.** PID 1 is
`flux-entrypoint.sh`, never the game. The game runs as a child so a stop becomes a clean exit, and a
server that ends on its own is followed by the next one in place.

## Commands

```bash
./tests/test-flux.sh
docker build -t barotrauma-server-flux:local .
./tests/test-image.sh                    # the scripts INSIDE the built image; CI gates the publish on it
docker run --rm -v "$PWD:/mnt" -w /mnt koalaman/shellcheck:stable -x scripts/*.sh tests/*.sh tests/image/*.sh
```

A change to what the image does bumps `VERSION` and gets a line under "Versions" in the README.

## The files

- `scripts/flux-entrypoint.sh`: PID 1. Per generation: SteamCMD update, the settings / permissions /
  bans / local mods linked to the data volume, a restore if asked, a backup, the Workshop download,
  `fluxbt.py apply`, then the server (output to the game log), then the watcher (ready, game updates,
  daily restart) and the backupper.
- `scripts/fluxbt.py`: every decision about the server's files (serversettings.xml with its schema,
  clientpermissions.xml, bannedplayers.xml, config_player.xml's mod list) and the hub's commands
  (`flux-bt ...`). The one place those rules live.
- `scripts/flux-lib.sh`: shared helpers. **Sourcing it must stay side-effect free**: the tests source
  it directly.

## Things that will bite you

- **No command line.** The server writes `serversettings.xml` back on every start with the flags it
  was given, so a flag would overwrite the panel's value. Everything goes through the file; the
  command line is empty.
- **The server owns its files while it runs.** Anything the panel changes is a pending edit
  (`flux/settings-pending.json`, `flux/admins-pending.json`) written by `apply` before the next start.
  Never edit serversettings.xml / clientpermissions.xml under a running server.
- **The settings schema is in `fluxbt.py`** (`SERVER_SETTINGS`, `CAMPAIGN_SETTINGS`) and goes to the
  hub with `flux-bt settings`, so the hub renders the form from the image. A key not in the table is
  refused. Adding a game setting = one line there (type, range, choices).
- **The environment gives INITIAL values, never locks.** A `BT_*` setting is written when the
  deployment's value is new or changed (recorded in `flux/env-seeds.json`); after that the panel and
  the owner's in-game changes own it. `set-settings` is all or nothing: one bad key refuses the call.
- **The files in the install are links** to `Config/` on the data volume (`link_files`). A real
  file the server wrote first is moved across once. The links survive the server's own writes.
- **Barotrauma does not save on SIGTERM**: a campaign is written at the end of a round. Do not
  promise a save on stop anywhere (README, hub copy).
- **No console.** With `IsPublic=true` there IS an A2S query socket on port+1 (`queryPlayers`). Liveness and the
  roster come from the container (state.json, the game log, cached incrementally in `ROSTER_CACHE`). The roster parser reads the game's own message texts and is untested with a real client.
- **A mod is loaded only if it is listed in config_player.xml's `<regularpackages>`.** `apply_mods`
  owns that list: local mods that are on (`LocalMods/<dir>/filelist.xml`, relative) and Workshop mods
  that are on and downloaded (absolute path). "Off" means "not listed"; the folder stays.
- **XDG_DATA_HOME is the data volume's `GameData/`** (exported by the entrypoint): campaigns and
  Workshop mods land there. Steam's own files stay under HOME.
- **SteamID64s are above 2^53.** Every ID the hub reads is a string.
- **Steam answers `Missing configuration` to a first app_update now and then**; the update step
  repeats `app_update` after `app_info_update` and retries up to five times.
- **The depotcache lives on the install volume** (`flux-steam/depotcache`): without it an update
  after a redeploy fails with `state is 0x6` and the step redoes it as a new install.
- **Flux stops a container with Docker's default 10 seconds.** SIGTERM exit measured at 0.3-1.4 s.
- **Empty env = unset**: the marketplace writes blank declared parameters as `NAME=`.
- **flux.log is local** (`${FLUX_SERVER_DIR}/flux-logs/flux.log`, 5 MB + one `.1`, on the `ml:` mount),
  never the synced data volume. The start-up banner is `flux_banner "<game>"`; keep its text.

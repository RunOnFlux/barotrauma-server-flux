# Real-client checklist (before the marketplace import)

Everything below needs the game client; the image tests cannot cover it. Run it against a server
started from this image (a local `docker run` or a test deployment), with `BT_PUBLIC=true`.

1. **Join.** Join by IP and port. Then with `BT_PASSWORD` set: wrong password refused, right one accepted.
2. **Roster.** With one or two players in, `flux-bt status` must list them in `players`
   (the update and daily restarts wait for an empty server on this). If it stays empty, the log lines
   do not reach stdout: send me `current.log` (`/mnt/barotrauma/server/flux-logs/`).
   The restart gate also uses `queryPlayers` (the Steam query's count), but that only answers while
   the server is LISTED: on a private server (`BT_PUBLIC=false`) the log roster is the only source,
   so check this item with the server private as well.
3. **Admin recognised.** Put your SteamID64 in `BT_ADMINS`, restart: you must see the admin
   controls in the lobby. Then change your preset to Moderator in the panel, restart, check again.
4. **Ban.** Ban someone in the game, then `flux-bt admins` shows it (the game writes `STEAM_0:Y:N`;
   the image maps it to the SteamID64). Lift it from the panel, restart, and they can join again.
5. **Public listing.** With `BT_PUBLIC=true`, the server appears in the in-game browser under
   Steam servers, with the right name. On a random port, both ports of the pair (game and game+1)
   must be reachable: the browser asks the second one (it answers A2S; measured in the container).
6. **Saves.** Start a campaign, finish a round, `flux-bt saves` lists it. Then `docker stop` in the
   middle of a round and start again: report what is lost (SIGTERM does not save).
7. **Mods.** Install a Workshop mod by ID in the panel, restart, join: the client downloads it.
8. **RAM.** With a full 16-player round, read the container's memory. The plans are 3 / 4.5 / 5.5 GB.

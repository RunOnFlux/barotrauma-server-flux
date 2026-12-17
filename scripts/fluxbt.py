#!/usr/bin/env python3
"""Every decision about the Barotrauma server's files, and the hub's commands.

    fluxbt.py apply                  write serversettings.xml, clientpermissions.xml, bannedplayers.xml and
                                     config_player.xml's mod list from the environment and the panel's
                                     pending edits (the entrypoint, before every start)
    fluxbt.py state <state> [msg]    record what the supervisor is doing (flux/state.json)

    flux-bt status                   state, connection, players, build (one JSON document)
    flux-bt connect                  port, password and whether the server is listed
    flux-bt settings                 every setting the server has (current value, default, who owns it)
    flux-bt set-settings '<json>'    {"server": {"ServerName": "...", "MaxPlayers": 12, ...},
                                      "campaign": {"WorldHostility": "High", ...}, "password": "..."}
    flux-bt reset-settings           every setting back to the game's defaults on the next start
    flux-bt saves                    the campaign saves (name, size, age)
    flux-bt save-delete <name>       delete a campaign save
    flux-bt admins                   permissions and bans, the presets, and the players seen (to pick from)
    flux-bt set-admins '<json>'      {"admins": [{"id": "<SteamID64>", "name": "...", "preset": "Admin"}...],
                                      "bans": [{"id": "<SteamID64>", "name": "...", "reason": "..."}...]}
    flux-bt mods                     the local mods (Mods/<dir>/filelist.xml) and the Workshop mods
    flux-bt mod-install <zip>        unpack a local mod archive into Mods/
    flux-bt mod-enable <dir> on|off  switch a local mod on or off (off = not listed in config_player.xml)
    flux-bt mod-remove <dir>         delete a local mod
    flux-bt workshop-add <id>        add a Steam Workshop mod (downloaded at the next start)
    flux-bt workshop-enable <id> on|off
    flux-bt workshop-remove <id>
    flux-bt restart                  stop and start the server again (applies the above)
    flux-bt backups                  the backups in flux/backups (name, size, date, why, saves)
    flux-bt restore <backup>         restore one: on the next start (the server is restarted now),
                                     after a safety backup of what is there

    fluxbt.py backup <why> [force]   make a backup (the supervisor): skipped when the newest is
                                     younger than FLUX_BACKUP_MIN_AGE_MINUTES unless forced; prunes
    fluxbt.py do-restore             apply a pending restore (the supervisor, before a start)
    fluxbt.py workshop-sync          download the Workshop mods that are missing (the supervisor)
    fluxbt.py note <key> [value]     a field of flux/state.json the supervisor keeps (nextRestart,
                                     updateWaiting); no value removes it
    fluxbt.py update-target <build>  remember the build a planned update restart is for
    fluxbt.py update-check           after the update step: a target that was not reached is
                                     remembered as failed (the watcher skips it for 6 hours)
    fluxbt.py update-skip <build>    exit 0 when that build failed less than 6 hours ago

The server owns serversettings.xml, clientpermissions.xml and bannedplayers.xml while it runs and
writes them back (measured: serversettings.xml is rewritten on every start, flags included). So the
panel never edits them under a running server: its changes are kept as PENDING edits
(flux/settings-pending.json, flux/admins-pending.json) and written into the files by `apply` before the
next start. Whatever the owner changes in the game's own settings screen is kept: it is only
overwritten by a key the panel (or the environment) changed.

Precedence: a setting variable (BT_SERVER_NAME, BT_PASSWORD, ...) is an INITIAL value: applied when
the deployment's value is new or changed (flux/env-seeds.json), and never locks the panel. One that is
not set, or set EMPTY (the marketplace writes every declared parameter, blank ones included), changes
nothing. BT_PORT is the deploy's and always applied; BT_ADMINS only adds.
"""

import datetime
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

SERVER_DIR = os.environ.get("FLUX_SERVER_DIR", "/mnt/barotrauma/server")
DATA_DIR = os.environ.get("FLUX_DATA_DIR", "/mnt/barotrauma/data")
CONFIG_DIR = os.environ.get("FLUX_CONFIG_DIR", os.path.join(DATA_DIR, "Config"))
GAME_DATA = os.environ.get("FLUX_GAME_DATA", os.path.join(DATA_DIR, "GameData"))
MODS_DIR = os.environ.get("FLUX_MODS_DIR", os.path.join(DATA_DIR, "Mods"))
STATE_DIR = os.environ.get("FLUX_STATE_DIR", os.path.join(DATA_DIR, "flux"))
STATE_FILE = os.path.join(STATE_DIR, "state.json")
SETTINGS_PENDING = os.path.join(STATE_DIR, "settings-pending.json")
ADMIN_EDITS_FILE = os.path.join(STATE_DIR, "admins-pending.json")
SEEN_FILE = os.path.join(STATE_DIR, "players-seen.json")
MODS_STATE_FILE = os.path.join(STATE_DIR, "mods.json")
WORKSHOP_FILE = os.path.join(STATE_DIR, "workshop.json")
# The game's XDG_DATA_HOME is GAME_DATA (the supervisor exports it): saves and Workshop mods.
GAME_FOLDER = os.path.join(GAME_DATA, "Daedalic Entertainment GmbH", "Barotrauma")
SAVES_DIR = os.path.join(GAME_FOLDER, "Multiplayer")
WORKSHOP_DIR = os.path.join(GAME_FOLDER, "WorkshopMods", "Installed")
SETTINGS_XML = os.path.join(CONFIG_DIR, "serversettings.xml")
PLAYER_XML = os.path.join(CONFIG_DIR, "config_player.xml")
PERMISSIONS_XML = os.path.join(CONFIG_DIR, "clientpermissions.xml")
BANS_XML = os.path.join(CONFIG_DIR, "bannedplayers.xml")
PRESETS_XML = os.path.join(SERVER_DIR, "Data", "permissionpresets.xml")
STEAM_APP = os.environ.get("FLUX_STEAM_APP", "1026340")
WORKSHOP_APP = "602960"  # the game, whose Workshop the server's mods come from
ANSWER_MAX = 28000  # bytes `admins` may answer with (the exec's limit is 32 KiB)
SEEN_ANSWER = 150
SEEN_MAX = 300
# The server's output, on the INSTALL volume (local to the node, never synced).
GAME_LOG = os.environ.get("FLUX_GAME_LOG", os.path.join(SERVER_DIR, "flux-logs", "current.log"))
ROSTER_CACHE = os.environ.get("FLUX_ROSTER_CACHE", "/tmp/flux-roster.json")
BACKUP_DIR = os.environ.get("FLUX_BACKUP_DIR", os.path.join(STATE_DIR, "backups"))
BACKUP_INDEX = os.path.join(BACKUP_DIR, "index.json")
BACKUP_META = os.path.join(BACKUP_DIR, "meta.json")  # per backup: its campaigns and whether the local mods are in it
RESTORE_FILE = os.path.join(STATE_DIR, "restore-pending.json")
UPDATE_TARGET_FILE = os.path.join(STATE_DIR, "update-target.json")
UPDATE_FAILED_FILE = os.path.join(STATE_DIR, "update-failed.json")
UPDATE_FAILED_SKIP = 6 * 3600
RESTART_MARKER = os.environ.get("FLUX_RESTART_MARKER", "/tmp/flux-restart-requested")
BACKUP_NAME_RE = re.compile(r"^\d{8}-\d{6}-barotrauma\.tar\.gz$")


def env_int(name, default):
    """An integer from the environment; unset, empty (the marketplace writes blank parameters as NAME=)
    or not a number is the default."""
    try:
        return int(str(os.environ.get(name, "")).strip())
    except ValueError:
        return default


MOD_MAX_BYTES = env_int("FLUX_MOD_MAX_BYTES", 512 * 1024 * 1024)
# How long after a round starts a quit is not trusted to have saved it: a campaign is written at
# the end of a round, so this only avoids stopping the server in the first seconds of a start.
SETTLE_SECONDS = 15
MAX_PLAYERS_CAP = 16  # NetConfig.MaxPlayers in the game's code

# The log lines the roster is read from. Texts from the game's own strings (EnglishVanilla.xml:
# servermessage.joinedserver, clientleftserver, hasdisconnected, kickedfromserver, bannedfromserver);
# a client's name can carry ‖...‖ rich-text markers, which are removed.
RICH_RE = re.compile(r"‖[^‖]*‖")
JOIN_RE = re.compile(r"^(?:\[[^\]]*\]\s*)?(.+?) has joined the server\.\s*$")
LEAVE_RES = [
    re.compile(r"^(?:\[[^\]]*\]\s*)?(.+?) has left the server\.\s*$"),
    re.compile(r"^(?:\[[^\]]*\]\s*)?(.+?) has disconnected(?:\. Reason: .*)?\.?\s*$"),
    re.compile(r"^(?:\[[^\]]*\]\s*)?(.+?) has been (?:kicked|banned) from the server\.\s*$"),
]
VERSION_RE = re.compile(r"Barotrauma Dedicated Server (\d+\.\d+\.\d+\.\d+)")

# ------------------------------------------------------------------------------------------------
# The settings. Every attribute of the <serversettings> element (and of its <campaignsettings>
# child) of build 1.15.40.0, with its type; unknown keys are refused. Types: bool, int, float, str.
# Ranges and choices are what the game's own settings screen allows. `owned` keys are the
# image's: the port (the deploy's), UPnP (a container has no router) and the ones with a command
# of their own.
# ------------------------------------------------------------------------------------------------

S = lambda *c: {"type": "str", "choices": list(c)}  # noqa: E731 - a short table below
B = {"type": "bool"}


def I(lo, hi):  # noqa: E743, E741
    return {"type": "int", "min": lo, "max": hi}


def F(lo, hi):
    return {"type": "float", "min": lo, "max": hi}


def T(limit=500):
    return {"type": "str", "limit": limit}


SERVER_SETTINGS = {
    # Listing and access
    "ServerName": T(60), "ServerMessageText": T(600), "IsPublic": B, "MaxPlayers": I(1, MAX_PLAYERS_CAP),
    "Language": T(40), "PlayStyle": S("Serious", "Casual", "Roleplay", "Rampage"),
    "RequireAuthentication": B, "AllowModDownloads": B, "AllowFileTransfers": B,
    "BanAfterWrongPassword": B, "MaxPasswordRetriesBeforeBan": I(1, 20),
    "AutoBanTime": I(0, 31536000), "MaxAutoBanTime": I(0, 31536000),
    "AllowedClientNameChars": {"type": "str", "limit": 1500, "pattern": r"\d+(-\d+)?(,\d+(-\d+)?)*", "hint": "Unicode ranges such as 32-126,192-255"}, "EnableDoSProtection": B, "MaxPacketAmount": I(10, 100000),
    # The game
    "GameModeIdentifier": S("sandbox", "mission", "multiplayercampaign", "pvp"),
    "ModeSelectionMode": S("Manual", "Random", "Vote"), "SubSelectionMode": S("Manual", "Random", "Vote"),
    "SelectedSubmarine": T(120), "SelectedShuttle": T(120), "HiddenSubs": T(1500),
    "MissionTypes": T(1500), "AllowedRandomMissionTypes": T(1500),
    "Biome": T(60), "SelectedOutpostName": T(60), "SelectedLevelDifficulty": I(0, 100),
    "RandomizeSeed": B, "StartWhenClientsReady": B, "StartWhenClientsReadyRatio": F(0, 1),
    "AutoRestart": B, "AutoRestartInterval": I(10, 86400),
    "AllowSpectating": B, "AllowAFK": B, "KickAFKTime": I(0, 86400),
    "DisabledMonsters": T(1500), "DestructibleOutposts": B, "KillableNPCs": B,
    # Crew and respawn
    "RespawnMode": S("BetweenRounds", "MidRound", "Permadeath"), "UseRespawnShuttle": B,
    "RespawnInterval": I(0, 3600), "MaxTransportTime": I(0, 3600), "MinRespawnRatio": F(0, 1),
    "SkillLossPercentageOnDeath": I(0, 100), "SkillLossPercentageOnImmediateRespawn": I(0, 100),
    "ReplaceCostPercentage": I(0, 1000), "AllowBotTakeoverOnPermadeath": B, "IronmanMode": B,
    "BotCount": I(0, 16), "MaxBotCount": I(0, 16), "BotSpawnMode": S("Normal", "Fill"),
    "DisableBotConversations": B, "KillDisconnectedTime": I(0, 86400),
    "DespawnDisconnectedPermadeathTime": I(0, 86400),
    # Rules
    "AllowFriendlyFire": B, "AllowDisguises": B, "AllowRewiring": B, "AllowImmediateItemDelivery": B,
    "LockAllDefaultWires": B, "AllowLinkingWifiToChat": B, "AllowDragAndDropGive": B,
    "AllowRemoteCampaignInteractions": B, "VoiceChatEnabled": B,
    "LosMode": S("None", "Opaque", "Transparent"), "ShowEnemyHealthBars": S("ShowAll", "BossHealthBarsOnly", "HideAll"),
    "LootedMoneyDestination": S("Bank", "Wallet"), "MaximumMoneyTransferRequest": I(0, 1000000000),
    "NewCampaignDefaultSalary": I(0, 100), "DisembarkPointAllowance": I(0, 100),
    "KarmaEnabled": B, "KarmaPreset": S("default", "strict", "custom"),
    "TraitorProbability": F(0, 1), "TraitorDangerLevel": I(1, 3), "TraitorsMinPlayerCount": I(1, 16),
    "MinPercentageOfPlayersForTraitorAccusation": I(0, 100),
    # Voting
    "AllowVoteKick": B, "AllowEndVoting": B, "EndVoteRequiredRatio": F(0, 1), "VoteRequiredRatio": F(0, 1),
    "VoteTimeout": I(0, 600), "KickVoteRequiredRatio": F(0, 1), "DisallowKickVoteTime": I(0, 3600),
    # PvP
    "PvpTeamSelectionMode": S("PlayerChoice", "PlayerPreference"), "PvpAutoBalanceThreshold": I(0, 16),
    "PvPStunResist": F(0, 1), "PvPSpawnMonsters": B, "PvPSpawnWrecks": B, "TrackOpponentInPvP": B,
    "WinScorePvP": I(1, 100000), "SelectedCoalitionPerks": T(1500), "SelectedSeparatistsPerks": T(1500),
    # Network (the defaults are right for nearly everyone)
    "TickRate": I(10, 60), "MaxLagCompensation": I(0, 500), "MinimumMidRoundSyncTimeout": I(1, 600),
    "RoundStartSyncDuration": I(1, 600), "EventRemovalTime": I(1, 600), "OldReceivedEventKickTime": I(1, 600),
    "OldEventKickTime": I(1, 600), "TimeoutThresholdNotInGame": I(1, 600), "TimeoutThresholdInGame": I(1, 600),
    # Logs
    "LinesPerLogFile": I(100, 100000),
}
CAMPAIGN_SETTINGS = {
    "PresetName": T(40), "TutorialEnabled": B, "RadiationEnabled": B, "MaxMissionCount": I(1, 3),
    "WorldHostility": S("Low", "Medium", "High", "Hellish"), "StartItemSet": S("easy", "normal", "hard"),
    "StartingBalanceAmount": S("Low", "Medium", "High"), "CrewVitalityMultiplier": F(0.1, 10),
    "NonCrewVitalityMultiplier": F(0.1, 10), "OxygenMultiplier": F(0.1, 10), "FuelMultiplier": F(0.1, 10),
    "MissionRewardMultiplier": F(0.1, 10), "ExperienceRewardMultiplier": F(0.1, 10),
    "ShopPriceMultiplier": F(0.1, 10), "ShipyardPriceMultiplier": F(0.1, 10), "RepairFailMultiplier": F(0.1, 10),
    "ShowHuskWarning": B, "PatdownProbability": S("Off", "Low", "Medium", "High"),
}
# Written by the image, never by the panel: the deploy's port and the query port next to it, UPnP
# (a container has no router), and the password, which has its own field.
OWNED = ("port", "queryport", "enableupnp", "password")

# The environment variables that fix a setting. (variable, section, XML attribute, how to read it)
ENV_SETTINGS = [
    ("BT_SERVER_NAME", "server", "ServerName", "str"),
    ("BT_MAX_PLAYERS", "server", "MaxPlayers", "int"),
    ("BT_PUBLIC", "server", "IsPublic", "bool"),
    ("BT_MESSAGE", "server", "ServerMessageText", "str"),
    ("BT_PLAYSTYLE", "server", "PlayStyle", "str"),
    ("BT_LANGUAGE", "server", "Language", "str"),
]
PASSWORD_MAX = 60


# ------------------------------------------------------------------------------------------------
# Files
# ------------------------------------------------------------------------------------------------

def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data, indent=4):
    """Written beside and renamed, so a cut-off write never leaves half a file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".flux-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=indent, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def out(data):
    print(json.dumps(data, ensure_ascii=False))


def fail(message, code=1):
    out({"ok": False, "error": message})
    sys.exit(code)


def read_xml(path):
    """The root element of an XML file, or None when it is missing or broken."""
    try:
        return ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None


def keep_broken(path):
    """A file that exists but cannot be read is set aside, never overwritten without a trace."""
    try:
        if os.path.getsize(os.path.realpath(path)) == 0:
            return
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        shutil.copy2(os.path.realpath(path), os.path.realpath(path) + f".broken-{stamp}")
        print(f"# WARN {os.path.basename(path)} could not be read; a copy is kept as {os.path.basename(path)}.broken-{stamp}")
    except OSError:
        pass


def write_xml(path, root):
    """Written beside and renamed (the path may be a link the install points at: the LINK stays)."""
    real = os.path.realpath(path)
    os.makedirs(os.path.dirname(real), exist_ok=True)
    ET.indent(root, space="  ")
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(real), prefix=".flux-")
    with os.fdopen(fd, "wb") as f:
        ET.ElementTree(root).write(f, encoding="utf-8", xml_declaration=True)
        f.write(b"\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, real)


# ------------------------------------------------------------------------------------------------
# Values
# ------------------------------------------------------------------------------------------------

def env_set(name):
    """A variable counts only with a value: the marketplace writes every declared parameter, the
    ones left blank as NAME=, and a blank one must not wipe what the panel set."""
    return str(os.environ.get(name, "")).strip() != ""


def truthy(value):
    return str(value).strip().lower() in ("1", "true", "yes", "on")


# What XML 1.0 can hold. A character outside it (U+FFFF, a lone surrogate from a non-UTF-8 environment
# value) is written by the writer but refused by the parser, which would then read the whole file as empty.
XML_BAD = re.compile("[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def clean_text(value, limit):
    """One line of printable text: it ends up in an XML attribute and in a player's screen."""
    value = XML_BAD.sub("", str(value))
    value = re.sub(r"[\x00-\x1f\x7f\x80-\x9f]", " ", value).strip()
    return value[:limit]


def coerce(spec, value):
    """The value as the game writes it (True/False, an integer, a float), or raises ValueError."""
    kind = spec["type"]
    if value is None or isinstance(value, (dict, list)):
        raise ValueError("needs a single value")
    if kind == "bool":
        if isinstance(value, bool):
            return "True" if value else "False"
        text = str(value).strip().lower()
        if text in ("true", "1", "yes", "on"):
            return "True"
        if text in ("false", "0", "no", "off"):
            return "False"
        raise ValueError("not true or false")
    if kind == "int":
        x = float(str(value).strip())
        if not math.isfinite(x):
            raise ValueError("not a number")
        n = int(x)
        if n < spec["min"] or n > spec["max"]:
            raise ValueError(f"must be {spec['min']} to {spec['max']}")
        return str(n)
    if kind == "float":
        x = float(str(value).strip())
        if not math.isfinite(x) or x < spec["min"] or x > spec["max"]:
            raise ValueError(f"must be {spec['min']} to {spec['max']}")
        return f"{x:g}"
    text = clean_text(value, spec.get("limit", 120))
    if "choices" in spec:
        for choice in spec["choices"]:
            if text.lower() == choice.lower():
                return choice
        raise ValueError("must be one of " + ", ".join(spec["choices"]))
    if "pattern" in spec and not re.fullmatch(spec["pattern"], text):
        raise ValueError(spec.get("hint", "not in the form the game reads"))
    return text


def clean_password(value):
    return clean_text(value, PASSWORD_MAX)


def steam_id(value):
    """A SteamID64 as a string, or None. It is above 2^53: it travels as a string everywhere."""
    value = str(value).strip()
    return value if re.fullmatch(r"7656119\d{10}", value) else None


def account_id(value):
    """The SteamID64 inside an accountid/steamid attribute as the game writes it (STEAM_0:Y:N for an
    ordinary account, STEAM64_<id> otherwise, a bare number from an older file), or None (an endpoint, ...)."""
    value = str(value or "").strip()
    m = re.fullmatch(r"(?:STEAM64_)?(7656119\d{10})", value, re.IGNORECASE)
    if m:
        return m.group(1)
    # The game writes an ordinary account as STEAM_<universe>:<Y>:<number> (SteamId.cs): the same id.
    m = re.fullmatch(r"STEAM_\d+:([01]):(\d{1,10})", value, re.IGNORECASE)
    if m:
        return str(76561197960265728 + 2 * int(m.group(2)) + int(m.group(1)))
    return None


def game_port():
    value = str(os.environ.get("BT_PORT", "")).strip() or "27015"
    try:
        n = int(value)
    except ValueError:
        return 27015
    return n if 1024 <= n <= 65534 else 27015


# ------------------------------------------------------------------------------------------------
# apply: the files the server reads
# ------------------------------------------------------------------------------------------------

def load_pending():
    data = read_json(SETTINGS_PENDING, {})
    if not isinstance(data, dict):
        data = {}
    def section(name):
        v = data.get(name)
        return dict(v) if isinstance(v, dict) else {}

    password = data.get("password")
    return {"server": section("server"), "campaign": section("campaign"), "reset": data.get("reset") is True,
            "password": password if isinstance(password, (str, int)) and not isinstance(password, bool) else None}


def settings_root(set_aside=False):
    """serversettings.xml as it is now; a minimal one when the server has not written it yet. With
    set_aside (apply), a file that exists but cannot be read is copied away before it is replaced."""
    root = read_xml(SETTINGS_XML)
    if root is None or root.tag.lower() != "serversettings":
        if set_aside:
            keep_broken(SETTINGS_XML)
        root = ET.Element("serversettings")
    return root


def campaign_node(root, create=False):
    for child in root:
        if child.tag.lower() == "campaignsettings":
            return child
    if create:
        return ET.SubElement(root, "campaignsettings")
    return None


SEEDS_FILE = os.path.join(STATE_DIR, "env-seeds.json")


def env_overrides():
    """{section: {attribute: value}} from the environment, validated; invalid ones are dropped with a note.

    These are INITIAL values, not locks: a value is written when the deployment's variable is new or
    changed (the owner edited the deployment), and recorded in flux/env-seeds.json; after that the
    panel, and the owner's changes in the game, own the setting. That is what lets the settings page
    change anything without a redeploy."""
    found = {"server": {}, "campaign": {}}
    notes = []
    for variable, section, attr, _kind in ENV_SETTINGS:
        if not env_set(variable):
            continue
        spec = (SERVER_SETTINGS if section == "server" else CAMPAIGN_SETTINGS)[attr]
        try:
            found[section][attr] = coerce(spec, os.environ[variable])
        except (ValueError, TypeError, OverflowError) as e:
            notes.append(f"WARN {variable}='{os.environ[variable]}' ignored: {e}")
    return found, notes


def apply_settings(notes):
    root = settings_root(set_aside=True)
    pending = load_pending()
    if pending["reset"]:
        # The owner reset the settings: start from an empty file (the game fills in its defaults).
        root = ET.Element("serversettings")
        notes.append("settings: reset to the game's defaults")
    env, env_notes = env_overrides()
    notes.extend(env_notes)
    seeds = read_json(SEEDS_FILE, {})
    seeds = seeds if isinstance(seeds, dict) else {}
    if pending["reset"]:
        seeds = {}
    # A variable that is no longer set forgets its seed, so setting it back to the old value applies again.
    for variable, section, attr, _kind in ENV_SETTINGS:
        if not env_set(variable):
            seeds.pop(f"{section}.{attr}", None)
    previous_password = seeds.get("password")
    if not env_set("BT_PASSWORD"):
        seeds.pop("password", None)
    camp = campaign_node(root)
    seeded = 0
    for section, table, node in (("server", SERVER_SETTINGS, root), ("campaign", CAMPAIGN_SETTINGS, camp)):
        # The deployment's initial values first (only when new or changed) ...
        for attr, value in env[section].items():
            key = f"{section}.{attr}"
            if seeds.get(key) == value and node is not None and node.get(attr) is not None:
                continue  # already applied (and the file still has it: a rebuilt file is seeded again)
            if section == "campaign" and node is None:
                node = campaign_node(root, create=True)
            node.set(attr, value)
            seeds[key] = value
            seeded += 1
        # ... then the panel's pending edits, which win.
        for attr, value in pending[section].items():
            if attr not in table:
                continue
            if section == "campaign" and node is None:
                node = campaign_node(root, create=True)
            try:
                node.set(attr, coerce(table[attr], value))
            except (ValueError, TypeError, OverflowError) as e:
                notes.append(f"WARN the panel's {attr}={value!r} ignored: {e}")
    password = pending.get("password")
    if env_set("BT_PASSWORD"):
        value = clean_password(os.environ["BT_PASSWORD"])
        if seeds.get("password") != value or root.get("password") is None:
            root.set("password", value)
            seeds["password"] = value
            seeded += 1
    elif previous_password and root.get("password") == previous_password:
        # The deployment's password was cleared (BT_PASSWORD now empty): the server it opened is open again,
        # unless the owner has since set a different one in the panel (then the file no longer holds the old one).
        del root.attrib["password"]
        notes.append("settings: the deployment's password was cleared, the server is open")
    if password is not None:
        root.set("password", clean_password(password))
    # The deploy's. A container has no router to open: UPnP is off. The query port is the next one.
    port = game_port()
    root.set("port", str(port))
    root.set("queryport", str(port + 1))
    root.set("enableupnp", "False")
    # The image reads the server's own log for "Server started" and for who joins: with this off the
    # game stops writing it (measured 2026-12-17: the server runs, but the supervisor never sees it
    # start). So it is not the panel's to change.
    root.set("SaveServerLogs", "True")
    write_xml(SETTINGS_XML, root)
    write_json(SEEDS_FILE, seeds, indent=None)
    try:
        os.remove(SETTINGS_PENDING)
    except OSError:
        pass
    shown = sum(len(v) for v in (pending["server"], pending["campaign"])) + (1 if pending.get("password") is not None else 0)
    notes.append(f"settings: port {port}/udp, query {port + 1}/udp, {shown} change(s) from the panel, {seeded} from the deployment")


def preset_table():
    """{name: {"permissions": "...", "commands": [...]}} from the game's own permissionpresets.xml and
    the owner's permissionpresets_player.xml."""
    table = {}
    for name in ("permissionpresets.xml", "permissionpresets_player.xml"):
        root = read_xml(os.path.join(SERVER_DIR, "Data", name))
        if root is None:
            continue
        for p in root.iter():
            if p.tag.lower() != "preset" or not p.get("name"):
                continue
            table[p.get("name")] = {
                "permissions": p.get("permissions", "None"),
                "description": p.get("description", ""),
                "commands": [c.get("name") for c in p if c.tag.lower() == "command" and c.get("name")],
            }
    if not table:
        table = {"None": {"permissions": "None", "description": "", "commands": []},
                 "Admin": {"permissions": "All", "description": "", "commands": []}}
    return table


def read_permissions():
    """[{id, raw, name, preset, permissions}] from clientpermissions.xml; entries it cannot read are kept as they are."""
    root = read_xml(PERMISSIONS_XML)
    entries = []
    if root is None:
        return entries
    presets = preset_table()
    for c in root:
        if c.tag.lower() != "client":
            continue
        raw = c.get("accountid") or c.get("steamid") or c.get("endpoint") or ""
        perms = c.get("permissions", "None")
        commands = sorted(x.get("name") for x in c if x.tag.lower() == "command" and x.get("name"))
        preset = c.get("preset")
        if not preset:
            for pname, p in presets.items():
                if p["permissions"] == perms and sorted(p["commands"]) == commands:
                    preset = pname
                    break
        entries.append({"id": account_id(raw), "raw": raw, "name": c.get("name", ""), "preset": preset or "Custom",
                        "permissions": perms})
    return entries


def ban_expiry(raw):
    """An ISO time from a ban's expirationtime: the game saves a .NET binary DateTime (a number), older
    or hand-written files may hold a date. None when the ban is permanent."""
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        ticks = int(raw) & 0x3FFFFFFFFFFFFFFF
        if ticks == 0:
            return None
        try:
            return (datetime.datetime(1, 1, 1) + datetime.timedelta(microseconds=ticks // 10)).isoformat()
        except OverflowError:
            return None
    return raw


def read_bans():
    root = read_xml(BANS_XML)
    rows = []
    if root is None:
        return rows
    for b in root:
        raw = b.get("accountid") or b.get("steamid") or b.get("endpoint") or ""
        rows.append({"id": account_id(raw), "raw": raw, "name": b.get("name", ""), "reason": b.get("reason", ""),
                     "expires": ban_expiry(b.get("expirationtime"))})
    return rows


def read_or_new(path, tag):
    """The XML root of a file, a new one when it does not exist, and (set aside first) when it exists
    but cannot be read."""
    root = read_xml(path)
    if root is None:
        keep_broken(path)
        root = ET.Element(tag)
    return root


def entry_id(element):
    return account_id(element.get("accountid") or element.get("steamid") or "")


def apply_admins(notes):
    """The panel's pending permission and ban lists, and BT_ADMINS (which only adds), written into
    the files before the server reads them. An entry that is already in the file keeps everything it
    has (a hand-edited permission set, a ban's expiry): only new ones are built."""
    edits = read_json(ADMIN_EDITS_FILE, None)
    if not isinstance(edits, dict):
        edits = None
    else:
        clean = {}
        for k in ("admins", "bans"):
            if isinstance(edits.get(k), list):
                clean[k] = [e for e in edits[k] if isinstance(e, dict)]
        for k in ("baseAdmins", "baseBans"):
            clean[k] = {str(x) for x in edits.get(k) or [] if isinstance(x, (str, int))} if isinstance(edits.get(k), list) else None
        edits = clean
    admins_env = [i for i in (steam_id(x) for x in re.split(r"[,\s;]+", os.environ.get("BT_ADMINS", ""))) if i]
    if edits is None and not admins_env:
        return
    presets = preset_table()
    root = read_or_new(PERMISSIONS_XML, "Clients")
    if "admins" in (edits or {}):
        wanted = {}
        for e in edits["admins"]:
            sid = steam_id(e.get("id"))
            preset = e.get("preset") or "Admin"
            if sid and isinstance(preset, str) and (preset in presets and preset != "None" or preset == "Custom"):
                wanted[sid] = (clean_text(e.get("name") or "", 60), preset)
        existing = {}
        base = edits.get("baseAdmins")
        for c in list(root):
            sid = entry_id(c)
            if sid is not None:
                existing[sid] = c
                root.remove(c)  # put back below, only the ones that are still wanted
                if base is not None and sid not in base and sid not in wanted:
                    wanted[sid] = ("", "Custom")  # made in the game after the panel's snapshot: kept as it is
        for sid, (name, preset) in wanted.items():
            c = existing.get(sid)
            current = None
            if c is not None:
                cmds = sorted(x.get("name") for x in c if x.tag.lower() == "command" and x.get("name"))
                current = c.get("preset") or next((p for p, d in presets.items() if d["permissions"] == c.get("permissions", "None")
                                                   and sorted(d["commands"]) == cmds), None)
            if c is None and preset != "Custom":
                p = presets[preset]
                c = ET.Element("Client", {"name": name or sid, "accountid": "STEAM64_" + sid, "permissions": p["permissions"]})
                for command in p["commands"]:
                    ET.SubElement(c, "command", {"name": command})
            elif c is not None and preset not in ("Custom", current):
                p = presets[preset]
                c = ET.Element("Client", {"name": name or c.get("name", sid), "accountid": "STEAM64_" + sid,
                                          "permissions": p["permissions"]})
                for command in p["commands"]:
                    ET.SubElement(c, "command", {"name": command})
            elif c is not None and name:
                c.set("name", name)
            if c is not None:
                root.append(c)
        notes.append(f"permissions: {len(root)} account(s)")
    # BT_ADMINS adds, never removes: an admin made in the panel or the game is kept.
    have = {entry_id(c) for c in root}
    for sid in admins_env:
        if sid in have:
            continue
        c = ET.SubElement(root, "Client", {"name": sid, "accountid": "STEAM64_" + sid,
                                           "permissions": presets.get("Admin", {"permissions": "All"})["permissions"]})
        for command in presets.get("Admin", {}).get("commands", []):
            ET.SubElement(c, "command", {"name": command})
        have.add(sid)
        notes.append(f"permissions: BT_ADMINS added {sid}")
    write_xml(PERMISSIONS_XML, root)

    if "bans" in (edits or {}):
        bans = read_or_new(BANS_XML, "bannedplayers")
        existing = {}
        base = edits.get("baseBans")
        added = []
        for b in list(bans):
            sid = entry_id(b)
            if sid is not None:
                existing[sid] = b
                bans.remove(b)
                if base is not None and sid not in base:
                    added.append({"id": sid})  # banned in the game after the panel's snapshot: kept
        count = 0
        for e in edits["bans"] + [a for a in added if a["id"] not in {steam_id(x.get("id")) for x in edits["bans"]}]:
            sid = steam_id(e.get("id"))
            if not sid:
                continue
            b = existing.get(sid)
            if b is None:
                b = ET.Element("ban", {"name": clean_text(e.get("name") or sid, 60), "accountid": "STEAM64_" + sid,
                                          "reason": clean_text(e.get("reason") or "", 200)})
            elif e.get("reason") is not None:
                b.set("reason", clean_text(e.get("reason"), 200))
            bans.append(b)
            count += 1
        write_xml(BANS_XML, bans)
        notes.append(f"bans: {count} account(s)")
    try:
        os.remove(ADMIN_EDITS_FILE)
    except OSError:
        pass


def apply_mods(notes):
    """config_player.xml's <regularpackages>: the local mods that are on and the Workshop mods that
    are on and downloaded. The game loads exactly this list."""
    root = read_xml(PLAYER_XML)
    if root is None:
        return  # the server has not written it yet: the next start does this
    packages = None
    for node in root.iter():
        if node.tag.lower() == "contentpackages":
            for child in node:
                if child.tag.lower() == "regularpackages":
                    packages = child
    if packages is None:
        return
    off = set((read_json(MODS_STATE_FILE, {}) or {}).get("disabled", []))
    paths = []
    for entry in local_mods():
        if entry["name"] not in off:
            paths.append(f"LocalMods/{entry['dir']}/filelist.xml")
    for item in (read_json(WORKSHOP_FILE, {}) or {}).get("items", []):
        manifest = os.path.join(WORKSHOP_DIR, str(item.get("id")), "filelist.xml")
        if item.get("enabled", True) and os.path.isfile(manifest):
            paths.append(manifest)
    current = [p.get("path") for p in packages]
    if current != paths:
        for p in list(packages):
            packages.remove(p)
        for path in paths:
            ET.SubElement(packages, "package", {"path": path})
        write_xml(PLAYER_XML, root)
    notes.append(f"mods: {len(paths)} on")


WORKSHOP_LOCAL = os.path.join(SERVER_DIR, "flux-steam", "workshop-installed")


def ensure_workshop_local():
    """The Workshop mods are downloaded again on any node, so they are kept on the node's LOCAL volume (the ml:
    server folder) and the game's WorkshopMods/Installed is a link to it: they are never copied into the synced
    data volume (which would sync tens or hundreds of MB to every node on every update)."""
    os.makedirs(WORKSHOP_LOCAL, exist_ok=True)
    os.makedirs(os.path.dirname(WORKSHOP_DIR), exist_ok=True)
    if os.path.islink(WORKSHOP_DIR):
        if os.readlink(WORKSHOP_DIR) == WORKSHOP_LOCAL:
            return
        os.remove(WORKSHOP_DIR)
    elif os.path.isdir(WORKSHOP_DIR):
        for entry in os.listdir(WORKSHOP_DIR):  # what an earlier version copied there
            dest = os.path.join(WORKSHOP_LOCAL, entry)
            if os.path.exists(dest):
                shutil.rmtree(os.path.join(WORKSHOP_DIR, entry), ignore_errors=True)
            else:
                shutil.move(os.path.join(WORKSHOP_DIR, entry), dest)
        shutil.rmtree(WORKSHOP_DIR, ignore_errors=True)
    os.symlink(WORKSHOP_LOCAL, WORKSHOP_DIR)


def cmd_apply():
    notes = []
    try:
        ensure_workshop_local()
    except OSError as e:
        notes.append(f"WARN the Workshop folder could not be linked to the local volume: {e}")
    for directory in (CONFIG_DIR, GAME_FOLDER, SAVES_DIR, WORKSHOP_DIR, MODS_DIR, STATE_DIR):
        os.makedirs(directory, exist_ok=True)
    for step in (apply_settings, apply_admins, apply_mods):
        try:
            step(notes)
        except Exception as e:  # noqa: BLE001 - one step failing must not stop the others
            notes.append(f"WARN {step.__name__} failed: {type(e).__name__}: {e}")
    for line in notes:
        print(f"# {line}")


# ------------------------------------------------------------------------------------------------
# State
# ------------------------------------------------------------------------------------------------

def cmd_state(state, message=None):
    """`generation` counts the server's starts: the panel waits for it to change after asking for
    a restart, rather than comparing its own clock with this machine's."""
    data = read_json(STATE_FILE, {}) or {}
    if data.get("state") != state:
        data["since"] = int(time.time())
    if state == "starting":
        data["generation"] = int(data.get("generation") or 0) + 1
    data.update({"state": state, "message": message or None,
                 "image": os.environ.get("FLUX_IMAGE_VERSION", "dev")})
    write_json(STATE_FILE, data, indent=None)


NOTE_KEYS = ("nextRestart", "updateWaiting")


def cmd_note(key, value=None):
    if key not in NOTE_KEYS:
        fail(f"unknown note {key}", 64)
    data = read_json(STATE_FILE, {}) or {}
    if value in (None, ""):
        data.pop(key, None)
    else:
        data[key] = int(value) if str(value).isdigit() and key == "nextRestart" else value
    write_json(STATE_FILE, data, indent=None)


# ------------------------------------------------------------------------------------------------
# status / connect / the roster
# ------------------------------------------------------------------------------------------------

def read_log(path=GAME_LOG):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()
    except OSError:
        return []


def clean_name(name):
    return RICH_RE.sub("", name).strip()


def roster(lines):
    """The players on the server now, from the join and leave lines of this session's log, in order."""
    players = {}
    for line in lines:
        text = RICH_RE.sub("", line).strip()
        m = JOIN_RE.match(text)
        if m:
            players[clean_name(m.group(1))] = int(time.time())
            continue
        for rx in LEAVE_RES:
            m = rx.match(text)
            if m:
                players.pop(clean_name(m.group(1)), None)
                break
    return list(players)


ROSTER_ROTATED = os.path.join(os.path.dirname(ROSTER_CACHE), "flux-log-rotated")
ROSTER_MAX_READ = 8 * 1024 * 1024


def roster_state(state):
    """(players, version) read INCREMENTALLY: only the log bytes written since the last call are parsed, and the
    answer survives the log being emptied in place by the supervisor's capper (it leaves a marker first), so a
    server with players on it never looks empty. A new session (generation) or a replaced log starts over."""
    cache = read_json(ROSTER_CACHE, {}) or {}
    cache = cache if isinstance(cache, dict) else {}
    gen = state.get("generation", 0)
    try:
        size = os.path.getsize(GAME_LOG)
        with open(GAME_LOG, "rb") as f:
            head = f.read(256).hex()
    except OSError:
        return [], cache.get("version") if cache.get("gen") == gen else None
    players = cache.get("players") if isinstance(cache.get("players"), dict) else {}
    offset = cache.get("offset") if isinstance(cache.get("offset"), int) else 0
    version = cache.get("version")
    if cache.get("gen") != gen:
        players, offset, version = {}, 0, None
    elif size < offset:
        if os.path.exists(ROSTER_ROTATED):
            offset = 0  # emptied by the capper: who was on still is
        else:
            players, offset, version = {}, 0, None  # replaced by a shorter log
    elif offset and cache.get("head") and head[:len(cache["head"])] != cache["head"][:len(head)] and size >= 256:
        players, offset, version = {}, 0, None  # a different log
    try:
        os.remove(ROSTER_ROTATED)
    except OSError:
        pass
    start = max(offset, size - ROSTER_MAX_READ)
    try:
        with open(GAME_LOG, "rb") as f:
            f.seek(start)
            chunk = f.read(size - start)
    except OSError:
        chunk = b""
    cut = chunk.rfind(b"\n") + 1  # a half-written last line waits for the next call
    lines = chunk[:cut].decode("utf-8", errors="replace").splitlines()
    now = int(time.time())
    for line in lines:
        text = RICH_RE.sub("", line).strip()
        m = JOIN_RE.match(text)
        if m:
            players[clean_name(m.group(1))] = now
            continue
        for rx in LEAVE_RES:
            m = rx.match(text)
            if m:
                players.pop(clean_name(m.group(1)), None)
                break
        if version is None:
            v = VERSION_RE.search(line)
            if v:
                version = v.group(1)
    write_json(ROSTER_CACHE, {"gen": gen, "offset": start + cut, "players": players, "version": version, "head": head[:64]}, indent=None)
    return list(players), version


def remember_players(names):
    seen = read_json(SEEN_FILE, {}) or {}
    now = int(time.time())
    if names and all(n in seen for n in names) and all(now - seen[n] < 300 for n in names):
        return seen  # nothing new: no write on the synced volume for every poll
    for n in names:
        seen[n] = now
    if len(seen) > SEEN_MAX:
        for n, _ in sorted(seen.items(), key=lambda kv: kv[1])[: len(seen) - SEEN_MAX]:
            seen.pop(n, None)
    write_json(SEEN_FILE, seen, indent=None)
    return seen


def installed_build():
    try:
        with open(os.path.join(SERVER_DIR, "steamapps", f"appmanifest_{STEAM_APP}.acf"), encoding="utf-8") as f:
            m = re.search(r'"buildid"\s+"(\d+)"', f.read())
            return m.group(1) if m else None
    except OSError:
        return None


def game_version(lines=None):
    for line in lines if lines is not None else read_log():
        m = VERSION_RE.search(line)
        if m:
            return m.group(1)
    root = read_xml(PLAYER_XML)
    return root.get("version") if root is not None else None


def settings_summary():
    root = settings_root()
    return {"name": root.get("ServerName", ""), "maxPlayers": int(float(root.get("MaxPlayers", "8") or 8)),
            "public": root.get("IsPublic", "False") == "True", "passwordSet": bool(root.get("password")),
            "port": int(float(root.get("port", game_port()) or game_port()))}


def parse_a2s_info(data):
    """The player count out of an A2S_INFO answer (0xFFFFFFFF 'I' protocol name map folder game appid players ...),
    or None when it is not one."""
    try:
        if data[:5] != b"\xff\xff\xff\xffI":
            return None
        pos = 6
        for _ in range(4):  # name, map, folder, game
            pos = data.index(b"\x00", pos) + 1
        return data[pos + 2]  # past the 2-byte app id
    except (ValueError, IndexError):
        return None


def query_players(port):
    """The Steam query's player count on the game port + 1 (answered while the server is listed), or None.
    A second opinion beside the roster read off the log: the hub shows the larger of the two."""
    import socket
    request = b"\xff\xff\xff\xffTSource Engine Query\x00"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.6)
            s.sendto(request, ("127.0.0.1", port + 1))
            data, _ = s.recvfrom(2048)
            if data[:5] == b"\xff\xff\xff\xffA" and len(data) >= 9:  # a challenge: ask again with it
                s.sendto(request + data[5:9], ("127.0.0.1", port + 1))
                data, _ = s.recvfrom(2048)
            return parse_a2s_info(data)
    except OSError:
        return None


def cmd_status():
    state = read_json(STATE_FILE, {}) or {}
    players, log_version = roster_state(state)
    if state.get("state") != "running":
        players = []
    if players:
        remember_players(players)
    out({"state": state.get("state", "stopped"), "message": state.get("message"), "since": state.get("since"),
         "generation": state.get("generation", 0), "image": state.get("image"),
         "nextRestart": state.get("nextRestart"), "updateWaiting": state.get("updateWaiting"),
         "players": players, "version": log_version or game_version([]), "build": installed_build(),
         "queryPlayers": query_players(game_port()) if state.get("state") == "running" else None,
         "server": settings_summary(), "pending": pending_changes(state)})


def pending_changes(state):
    p = load_pending()
    n = len(p["server"]) + len(p["campaign"]) + (1 if p.get("password") is not None else 0)
    n += 1 if os.path.exists(ADMIN_EDITS_FILE) else 0
    return n if n or not p["reset"] else 1  # a reset is itself a change waiting for the restart


def cmd_connect():
    s = settings_summary()
    out({"port": s["port"], "queryPort": s["port"] + 1, "public": s["public"], "passwordSet": s["passwordSet"],
         "password": settings_root().get("password", ""), "name": s["name"], "maxPlayers": s["maxPlayers"]})


# ------------------------------------------------------------------------------------------------
# settings
# ------------------------------------------------------------------------------------------------

def schema_row(spec):
    row = {"type": spec["type"]}
    for key in ("min", "max", "choices", "limit", "pattern", "hint"):
        if key in spec:
            row[key] = spec[key]
    return row


def cmd_settings():
    root = settings_root()
    camp = campaign_node(root)
    pending = load_pending()
    server = {k: root.get(k) for k in SERVER_SETTINGS if root.get(k) is not None}
    campaign = {k: camp.get(k) for k in CAMPAIGN_SETTINGS if camp is not None and camp.get(k) is not None}
    out({"server": server, "campaign": campaign,
         "password": root.get("password", ""),
         "pendingPassword": pending.get("password"),
         "pending": {"server": pending["server"], "campaign": pending["campaign"],
                     "password": pending.get("password") is not None, "reset": pending["reset"]},
         "schema": {"server": {k: schema_row(v) for k, v in SERVER_SETTINGS.items()},
                    "campaign": {k: schema_row(v) for k, v in CAMPAIGN_SETTINGS.items()}},
         "port": game_port(), "maxPlayersCap": MAX_PLAYERS_CAP, "fileExists": os.path.isfile(SETTINGS_XML)})


def cmd_set_settings(raw):
    try:
        body = json.loads(raw)
    except ValueError:
        fail("not JSON", 2)
    if not isinstance(body, dict):
        fail("expected an object", 2)
    pending = load_pending()
    errors = {}
    for section, table in (("server", SERVER_SETTINGS), ("campaign", CAMPAIGN_SETTINGS)):
        values = body.get(section) or {}
        if not isinstance(values, dict):
            errors[section] = "expected an object"
            continue
        for attr, value in values.items():
            if attr not in table:
                errors[attr] = "unknown setting"
            else:
                try:
                    pending[section][attr] = coerce(table[attr], value)
                except (ValueError, TypeError, OverflowError) as e:
                    errors[attr] = str(e)
    if "password" in body:
        if body["password"] is not None and (not isinstance(body["password"], (str, int)) or isinstance(body["password"], bool)):
            errors["password"] = "needs a single value"
        else:
            pending["password"] = clean_password(body["password"] or "")
    if errors:
        out({"ok": False, "errors": errors})
        sys.exit(2)
    write_json(SETTINGS_PENDING, pending)
    out({"ok": True, "appliesOn": "restart"})


def cmd_reset_settings():
    """Every setting back to the game's defaults, applied on the next start (serversettings.xml is not
    touched under a running server): the pending edits are replaced by a "reset" mark that keeps only the
    password in force now (a saved-but-unapplied one, else the file's), and the deployment's initial
    values (name, player limit, ...) apply again. The admins, bans, campaigns and mods are untouched.
    A backup is made first, and the reset is refused when it cannot be."""
    import contextlib
    with contextlib.redirect_stdout(sys.stderr):
        made = cmd_backup("before resetting the settings", "force")
    if made is False:
        fail("the backup made before resetting failed (disk full?): nothing was changed", 3)
    password = load_pending().get("password")
    if password is None:
        root = read_xml(SETTINGS_XML)
        password = root.get("password") if root is not None else None
        if password is None:
            # A file the parser cannot read: take the attribute from the text, so the server is not left open.
            try:
                with open(SETTINGS_XML, encoding="utf-8", errors="replace") as f:
                    m = re.search(r'password="([^"]*)"', f.read())
                password = html.unescape(m.group(1)) if m else None
            except OSError:
                password = None
    write_json(SETTINGS_PENDING, {"reset": True, "password": password if password is not None else None})
    try:
        os.remove(SEEDS_FILE)
    except OSError:
        pass
    out({"ok": True, "appliesOn": "restart"})


# ------------------------------------------------------------------------------------------------
# campaigns (the saves)
# ------------------------------------------------------------------------------------------------

def safe_name(name):
    name = str(name)
    if not name or "/" in name or "\\" in name or name.startswith(".") or ".." in name:
        return None
    return name


def cmd_saves():
    rows = []
    try:
        names = sorted(os.listdir(SAVES_DIR))
    except OSError:
        names = []
    for n in names:
        p = os.path.join(SAVES_DIR, n)
        if os.path.isfile(p) and n.endswith(".save"):
            st = os.stat(p)
            crew = os.path.join(SAVES_DIR, n[: -len(".save")] + "_CharacterData.xml")
            rows.append({"name": n, "size": st.st_size, "time": int(st.st_mtime), "characters": os.path.isfile(crew)})
    rows.sort(key=lambda r: -r["time"])
    out({"saves": rows, "path": os.path.relpath(SAVES_DIR, DATA_DIR)})


def cmd_save_delete(name):
    import contextlib
    name = safe_name(name)
    if not name or not name.endswith(".save"):
        fail("not a save", 2)
    path = os.path.join(SAVES_DIR, name)
    if not os.path.isfile(path):
        fail("no such save", 2)
    # A backup first: a campaign is hours of play.
    with contextlib.redirect_stdout(sys.stderr):
        made = cmd_backup("before deleting " + name, "force")
    if made is not True:
        fail("no backup could be made before deleting, so the save was kept", 3)
    os.remove(path)
    # The crew's file the game keeps beside it ("<name>_CharacterData.xml", and its numbered backups).
    stem = name[: -len(".save")]
    for extra in os.listdir(SAVES_DIR):
        if extra == f"{stem}_CharacterData.xml" or (extra.startswith(f"{stem}_CharacterData") and extra[len(f"{stem}_CharacterData"):].startswith(".backup")):
            try:
                os.remove(os.path.join(SAVES_DIR, extra))
            except OSError:
                pass
    out({"ok": True})


# ------------------------------------------------------------------------------------------------
# permissions and bans
# ------------------------------------------------------------------------------------------------

def cmd_admins():
    presets = preset_table()
    perms = read_permissions()
    bans = read_bans()
    edits = read_json(ADMIN_EDITS_FILE, None)
    seen = read_json(SEEN_FILE, {}) or {}
    recent = [n for n, _ in sorted(seen.items(), key=lambda kv: -kv[1])[:SEEN_ANSWER]]
    answer = {"admins": perms, "bans": bans, "presets": {k: {"description": v["description"],
                                                                "permissions": v["permissions"]} for k, v in presets.items()},
              "pending": edits, "seen": recent, "path": os.path.relpath(PERMISSIONS_XML, DATA_DIR)}
    text = json.dumps(answer, ensure_ascii=False)
    while len(text.encode()) > ANSWER_MAX and answer["seen"]:
        answer["seen"] = answer["seen"][: len(answer["seen"]) // 2]
        text = json.dumps(answer, ensure_ascii=False)
    print(text)


def cmd_set_admins(raw):
    try:
        body = json.loads(raw)
    except ValueError:
        fail("not JSON", 2)
    if not isinstance(body, dict):
        fail("expected an object", 2)
    current = read_json(ADMIN_EDITS_FILE, {})
    current = current if isinstance(current, dict) else {}
    if "baseAdmins" not in current:
        current["baseAdmins"] = sorted({e["id"] for e in read_permissions() if e["id"]})
        current["baseBans"] = sorted({e["id"] for e in read_bans() if e["id"]})
    for key in ("admins", "bans"):
        if key in body:
            if not isinstance(body[key], list):
                fail(f"{key} must be a list", 2)
            known = set(preset_table()) | {"Custom"} | {e["preset"] for e in read_permissions()}
            for e in body[key]:
                if not isinstance(e, dict) or not steam_id(e.get("id")):
                    fail("every entry needs a SteamID64 as 'id' (17 digits, starts 7656119)", 2)
                if key == "admins" and e.get("preset") is not None and (not isinstance(e["preset"], str) or e["preset"] not in known):
                    fail("unknown preset: one of " + ", ".join(sorted(known)), 2)
            current[key] = body[key]
    write_json(ADMIN_EDITS_FILE, current)
    out({"ok": True, "appliesOn": "restart"})


# ------------------------------------------------------------------------------------------------
# mods
# ------------------------------------------------------------------------------------------------

def mod_name(filelist):
    root = read_xml(filelist)
    return root.get("name") if root is not None and root.get("name") else None


def local_mods():
    rows = []
    try:
        dirs = sorted(os.listdir(MODS_DIR))
    except OSError:
        dirs = []
    for d in dirs:
        filelist = os.path.join(MODS_DIR, d, "filelist.xml")
        if os.path.isfile(filelist):
            rows.append({"dir": d, "name": mod_name(filelist) or d,
                         "version": (read_xml(filelist).get("modversion") if read_xml(filelist) is not None else None)})
    return rows


def dir_size(path):
    total = 0
    for base, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(base, f))
            except OSError:
                pass
    return total


def load_workshop():
    data = read_json(WORKSHOP_FILE, {}) or {}
    items = data.get("items") if isinstance(data.get("items"), list) else []
    return {"items": items}


def cmd_mods():
    off = set((read_json(MODS_STATE_FILE, {}) or {}).get("disabled", []))
    local = [dict(m, enabled=m["name"] not in off, size=dir_size(os.path.join(MODS_DIR, m["dir"]))) for m in local_mods()]
    workshop = []
    for item in load_workshop()["items"]:
        manifest = os.path.join(WORKSHOP_DIR, str(item.get("id")), "filelist.xml")
        workshop.append({"id": str(item.get("id")), "title": item.get("title") or mod_name(manifest) or str(item.get("id")),
                         "enabled": bool(item.get("enabled", True)), "downloaded": os.path.isfile(manifest)})
    out({"local": local, "workshop": workshop, "path": os.path.relpath(MODS_DIR, DATA_DIR)})


def cmd_mod_install(archive):
    if not os.path.isfile(archive):
        fail("no such archive", 2)
    try:
        z = zipfile.ZipFile(archive)
    except zipfile.BadZipFile:
        fail("not a zip archive", 2)
    with z:
        names = z.namelist()
        # Every name must stay inside the folder it is unpacked into: no absolute path, no "..", no empty
        # segment ("Mod//etc/x" would make os.path.join forget the staging folder), no backslash or drive.
        if any(n.startswith("/") or "//" in n or "\\" in n or re.match(r"^[A-Za-z]:", n) or ".." in n.split("/") or "\x00" in n for n in names):
            fail("unsafe paths in the archive", 2)
        if sum(i.file_size for i in z.infolist()) > MOD_MAX_BYTES:
            fail("the unpacked mod is over the size limit", 2)
        roots = sorted({n.split("/")[0] for n in names if "/" in n})
        flat = "filelist.xml" in names
        if flat:
            # The hub stores an upload as "<epoch>-<name>.zip": the folder is named for the mod, so uploading the
            # same mod twice is "already installed" rather than a second copy.
            stem = re.sub(r"^\d{10,}-", "", os.path.splitext(os.path.basename(archive))[0])
            folder = re.sub(r"[^A-Za-z0-9._ -]", "_", stem)[:60] or "mod"
            prefix = ""
        elif len(roots) == 1 and f"{roots[0]}/filelist.xml" in names:
            folder = re.sub(r"[^A-Za-z0-9._ -]", "_", roots[0])[:60]
            prefix = roots[0] + "/"
        else:
            fail("no filelist.xml at the top of the archive (a Barotrauma mod has one)", 2)
        target = os.path.join(MODS_DIR, folder)
        if os.path.exists(target):
            fail(f"a mod folder named {folder} is already installed", 2)
        staging = tempfile.mkdtemp(dir=os.path.dirname(MODS_DIR) or ".", prefix=".flux-mod-")
        try:
            for info in z.infolist():
                if not info.filename.startswith(prefix) or info.is_dir():
                    continue
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    continue  # a symlink in an archive is never unpacked
                dest = os.path.join(staging, info.filename[len(prefix):])
                if os.path.commonpath([os.path.realpath(staging), os.path.realpath(dest)]) != os.path.realpath(staging):
                    fail("unsafe paths in the archive", 2)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with z.open(info) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            os.makedirs(MODS_DIR, exist_ok=True)
            os.chmod(staging, 0o755)
            os.replace(staging, target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    out({"ok": True, "dir": folder, "appliesOn": "restart"})


def cmd_mod_enable(directory, onoff):
    directory = safe_name(directory)
    if not directory or onoff not in ("on", "off"):
        fail("usage: mod-enable <dir> on|off", 2)
    filelist = os.path.join(MODS_DIR, directory, "filelist.xml")
    if not os.path.isfile(filelist):
        fail("no such mod", 2)
    name = mod_name(filelist) or directory
    state = read_json(MODS_STATE_FILE, {}) or {}
    off = set(state.get("disabled", []))
    (off.discard if onoff == "on" else off.add)(name)
    write_json(MODS_STATE_FILE, {"disabled": sorted(off)}, indent=None)
    out({"ok": True, "appliesOn": "restart"})


def cmd_mod_remove(directory):
    directory = safe_name(directory)
    path = os.path.join(MODS_DIR, directory or "")
    if not directory or not os.path.isdir(path):
        fail("no such mod", 2)
    if os.path.islink(path):
        os.remove(path)
    else:
        shutil.rmtree(path)
    out({"ok": True, "appliesOn": "restart"})


def workshop_details(item_id):
    """(title, size) from Steam's public API, or None when it cannot be asked or the item is not Barotrauma's."""
    try:
        data = ("itemcount=1&publishedfileids[0]=" + item_id).encode()
        req = urllib.request.Request("https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/", data=data)
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.load(r)["response"]["publishedfiledetails"][0]
    except (OSError, ValueError, KeyError, IndexError):
        return None
    if d.get("result") != 1:
        return {"error": "Steam does not know that item"}
    if str(d.get("consumer_app_id")) != WORKSHOP_APP:
        return {"error": "that item is not a Barotrauma mod"}
    return {"title": clean_text(d.get("title", ""), 80), "size": int(d.get("file_size") or 0)}


def cmd_workshop_add(item_id):
    item_id = str(item_id).strip()
    m = re.search(r"(\d{6,12})", item_id)
    if not m:
        fail("a Workshop mod is a number (the id= in its Steam page address)", 2)
    item_id = m.group(1)
    details = workshop_details(item_id)
    if details and details.get("error"):
        fail(details["error"], 2)
    data = load_workshop()
    if any(str(i.get("id")) == item_id for i in data["items"]):
        fail("already added", 2)
    data["items"].append({"id": item_id, "enabled": True, "title": (details or {}).get("title") or item_id})
    write_json(WORKSHOP_FILE, data, indent=None)
    out({"ok": True, "id": item_id, "title": (details or {}).get("title"), "appliesOn": "restart"})


def cmd_workshop_enable(item_id, onoff):
    data = load_workshop()
    for i in data["items"]:
        if str(i.get("id")) == str(item_id):
            i["enabled"] = onoff == "on"
            write_json(WORKSHOP_FILE, data, indent=None)
            out({"ok": True, "appliesOn": "restart"})
            return
    fail("no such Workshop mod", 2)


def cmd_workshop_remove(item_id):
    data = load_workshop()
    data["items"] = [i for i in data["items"] if str(i.get("id")) != str(item_id)]
    write_json(WORKSHOP_FILE, data, indent=None)
    shutil.rmtree(os.path.join(WORKSHOP_DIR, re.sub(r"\D", "", str(item_id)) or "x"), ignore_errors=True)
    out({"ok": True, "appliesOn": "restart"})


def cmd_workshop_sync():
    """The supervisor, before a start: downloads every Workshop mod that is on and not yet here (and
    refreshes the others), anonymously with SteamCMD, into the folder the game reads them from."""
    items = [i for i in load_workshop()["items"] if i.get("enabled", True) and re.fullmatch(r"\d{6,12}", str(i.get("id")))]
    if not items:
        return
    try:
        ensure_workshop_local()
    except OSError:
        pass
    stage = os.path.join(SERVER_DIR, "flux-steam", "workshop")
    os.makedirs(stage, exist_ok=True)
    args = ["steamcmd", "+force_install_dir", stage, "+login", "anonymous"]
    for i in items:
        args += ["+workshop_download_item", WORKSHOP_APP, str(i["id"])]
    args.append("+quit")
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"# WARN the Workshop download did not run: {e}")
        return
    for i in items:
        src = os.path.join(stage, "steamapps", "workshop", "content", WORKSHOP_APP, str(i["id"]))
        dst = os.path.join(WORKSHOP_DIR, str(i["id"]))
        if os.path.isfile(os.path.join(src, "filelist.xml")):
            if os.path.isdir(dst) and dir_size(dst) == dir_size(src):
                continue  # already in place and the same size: no copy
            shutil.rmtree(dst, ignore_errors=True)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copytree(src, dst)
            print(f"# Workshop mod {i['id']} ({i.get('title') or ''}) is in place")
        elif not os.path.isfile(os.path.join(dst, "filelist.xml")):
            print(f"# WARN Workshop mod {i['id']} could not be downloaded: {result.stdout.strip().splitlines()[-1:] or ''}")


# ------------------------------------------------------------------------------------------------
# restart
# ------------------------------------------------------------------------------------------------

def game_pids():
    return subprocess.run(["pgrep", "-f", r"^\./DedicatedServer"], capture_output=True, text=True).stdout.split()


def request_restart(reason):
    """Asks the supervisor for a restart and returns at once: it writes the marker the supervisor
    reads, with the earliest time it may stop the server, and the supervisor sends the SIGTERM. One
    restart at a time: a request while one is pending joins it."""
    if os.path.exists(RESTART_MARKER):
        return False
    state = read_json(STATE_FILE, {}) or {}
    not_before = 0
    if state.get("state") == "running" and state.get("since"):
        not_before = int(state["since"]) + SETTLE_SECONDS
    tmp = RESTART_MARKER + ".tmp"
    with open(tmp, "w") as f:
        f.write(f"{reason}\nnotbefore={not_before}\n")
    os.replace(tmp, RESTART_MARKER)
    return True


def cmd_restart():
    if not game_pids():
        fail("the server is not running", 3)
    state = read_json(STATE_FILE, {}) or {}
    started = request_restart("requested: from the panel")
    out({"ok": True, "alreadyPending": not started, "generation": state.get("generation", 0)})


# ------------------------------------------------------------------------------------------------
# Backups: flux/backups/<UTC>-barotrauma.tar.gz, made by the supervisor (on start and every few
# hours), before a restore and before a save is deleted. index.json says why each was made.
#
# In it: Config/ (settings, permissions, bans, the mod list), Saves/ (the campaigns) and Mods/ (the
# local mods), plus workshop.json (the list: the mods themselves are downloaded again).
#
# Kept: the FLUX_BACKUP_KEEP newest, AND the newest one older than a day and the newest one older
# than a week, so a server that crash-loops (each start a backup) can never rotate every good copy
# away. A start backup is skipped when the newest is younger than FLUX_BACKUP_MIN_AGE_MINUTES.
# ------------------------------------------------------------------------------------------------

def backup_files():
    try:
        names = [n for n in os.listdir(BACKUP_DIR) if BACKUP_NAME_RE.match(n)]
    except OSError:
        return []
    return sorted(names, reverse=True)


def backup_time(name):
    import calendar
    try:
        return calendar.timegm(time.strptime(name[:15], "%Y%m%d-%H%M%S"))
    except ValueError:
        return 0


def backups_to_keep(names, keep, now, protect=None):
    """Names newest first. The `keep` newest, the newest older than 1 day, the newest older than 7."""
    kept = set(names[:max(keep, 0)])
    if protect:
        kept.add(protect)
    for age in (86400, 7 * 86400):
        older = [n for n in names if now - backup_time(n) >= age]
        if older:
            kept.add(older[0])
    return kept


def has_something_to_back_up():
    try:
        if any(f.endswith(".save") for f in os.listdir(SAVES_DIR)):
            return True
    except OSError:
        pass
    return os.path.isfile(PERMISSIONS_XML) or os.path.isfile(SETTINGS_XML)


def cmd_backup(why, force=None, protect=None):
    """Makes a backup. Returns True when one was made, False when it FAILED, None when none was needed."""
    if not has_something_to_back_up():
        print("# backup skipped: nothing to back up yet")
        return None
    names = backup_files()
    now = int(time.time())
    min_age = env_int("FLUX_BACKUP_MIN_AGE_MINUTES", 60) * 60
    if force != "force" and names and now - backup_time(names[0]) < min_age:
        print(f"# backup ({why}) skipped: the newest is {(now - backup_time(names[0])) // 60} min old")
        return None
    os.makedirs(BACKUP_DIR, exist_ok=True)
    for leftover in os.listdir(BACKUP_DIR):  # a backup killed half-way leaves its .part
        if leftover.endswith(".part") and now - os.path.getmtime(os.path.join(BACKUP_DIR, leftover)) > 3600:
            try:
                os.remove(os.path.join(BACKUP_DIR, leftover))
            except OSError:
                pass
    name = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now)) + "-barotrauma.tar.gz"
    if name in names and force == "force":
        # A forced backup (before something is deleted) must hold the files as they are NOW: wait the second out.
        time.sleep(1.1)
        now = int(time.time())
        name = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now)) + "-barotrauma.tar.gz"
    if name in names:
        print(f"# backup ({why}) skipped: one was made this second")
        return None
    out_path = os.path.join(BACKUP_DIR, name)
    try:
        # Python's tarfile, not tar: GNU tar exits 1 for "file changed as we read it".
        part = f"{out_path}.{os.getpid()}.part"
        with tarfile.open(part, "w:gz") as t:
            def no_links(info):
                # A link in a backup could never be restored (and could point anywhere): left out.
                return None if info.issym() or info.islnk() else info

            # The local mods are in a backup only when they are small: a big mod pack, kept ten times over on the
            # synced volume, would fill the plan's disk. They can be uploaded again; the mod list is always in.
            mods_in = os.path.isdir(MODS_DIR) and dir_size(MODS_DIR) <= env_int("FLUX_BACKUP_MODS_MAX_MB", 100) * 1024 * 1024
            for arc, src in (("Config", CONFIG_DIR), ("Saves", SAVES_DIR), ("Mods", MODS_DIR)):
                if os.path.isdir(src) and (arc != "Mods" or mods_in):
                    t.add(src, arcname=arc, filter=no_links)
            if os.path.isfile(WORKSHOP_FILE):
                t.add(WORKSHOP_FILE, arcname="workshop.json")
            if os.path.isfile(MODS_STATE_FILE):
                t.add(MODS_STATE_FILE, arcname="mods.json")
        os.replace(part, out_path)
    except (OSError, tarfile.TarError) as e:
        try:
            os.remove(part)
        except OSError:
            pass
        print(f"# WARN backup ({why}) failed: {e}")
        return False
    index = read_json(BACKUP_INDEX, {})
    index = index if isinstance(index, dict) else {}
    index[name] = why
    keep = env_int("FLUX_BACKUP_KEEP", 10)
    names = backup_files()
    kept = backups_to_keep(names, keep, now, protect)
    for old in names:
        if old not in kept:
            try:
                os.remove(os.path.join(BACKUP_DIR, old))
            except OSError:
                pass
            index.pop(old, None)
    write_json(BACKUP_INDEX, {k: v for k, v in index.items() if k in kept}, indent=None)
    meta = read_json(BACKUP_META, {})
    meta = meta if isinstance(meta, dict) else {}
    meta[name] = {"saves": sorted(f for f in os.listdir(SAVES_DIR) if f.endswith(".save")) if os.path.isdir(SAVES_DIR) else [],
                  "mods": bool(mods_in), "hadMods": os.path.isdir(MODS_DIR) and bool(os.listdir(MODS_DIR))}
    write_json(BACKUP_META, {k: v for k, v in meta.items() if k in kept}, indent=None)
    print(f"# backup ({why}): flux/backups/{name}, {os.path.getsize(out_path) // 1024} KB")
    return True


def cmd_backup_panel(why="panel", force=None):
    """The panel's "Back up now": the notes, then one JSON line saying what happened."""
    made = cmd_backup(why, force)
    if made is False:
        out({"ok": False, "made": False, "error": "The backup could not be made (is the disk full?)."})
        sys.exit(1)
    out({"ok": True, "made": made is True})


def cmd_backups():
    index = read_json(BACKUP_INDEX, {})
    index = index if isinstance(index, dict) else {}
    meta = read_json(BACKUP_META, {})
    meta = meta if isinstance(meta, dict) else {}
    rows = []
    changed = False
    for n in backup_files():
        p = os.path.join(BACKUP_DIR, n)
        m = meta.get(n)
        if not isinstance(m, dict):
            # An older backup: read its archive once, then remember (a backup list is not a decompression of them all).
            m = {"saves": [], "mods": False, "hadMods": False}
            try:
                with tarfile.open(p) as tf:
                    names = tf.getnames()
                m["saves"] = sorted(os.path.basename(x) for x in names if x.startswith("Saves/") and x.endswith(".save"))
                m["mods"] = m["hadMods"] = any(x.startswith("Mods/") for x in names)
            except (OSError, tarfile.TarError):
                pass
            meta[n] = m
            changed = True
        rows.append({"name": n, "size": os.path.getsize(p), "time": backup_time(n), "why": index.get(n),
                     "saves": m.get("saves", []), "mods": bool(m.get("mods")), "modsLeftOut": bool(m.get("hadMods")) and not m.get("mods")})
    if changed:
        write_json(BACKUP_META, {k: v for k, v in meta.items() if k in {r["name"] for r in rows}}, indent=None)
    out({"backups": rows, "path": "flux/backups", "pending": (read_json(RESTORE_FILE, {}) or {}).get("backup")})


def cmd_restore(name):
    """Restores a whole backup (campaigns, settings, permissions, bans, mods) on the next start,
    after a safety backup of what is there now. The server is restarted now when it runs."""
    if not BACKUP_NAME_RE.match(str(name)) or not os.path.isfile(os.path.join(BACKUP_DIR, name)):
        fail("no such backup", 2)
    write_json(RESTORE_FILE, {"backup": name, "at": int(time.time())}, indent=None)
    restarted = bool(game_pids()) and request_restart(f"requested: restore {name}")
    out({"ok": True, "backup": name, "restarting": restarted, "appliesOn": "restart"})


def swap_in(staging, arc, target):
    src = os.path.join(staging, arc)
    if not os.path.isdir(src):
        return
    old = target + ".flux-old"
    shutil.rmtree(old, ignore_errors=True)
    if os.path.isdir(target):
        os.replace(target, old)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    os.replace(src, target)
    shutil.rmtree(old, ignore_errors=True)


def cmd_do_restore():
    """The supervisor, before a start: the pending restore, if any. A safety backup first, then the
    archive into a staging folder, then swapped in. A broken archive leaves everything as it was."""
    pending = read_json(RESTORE_FILE)
    if not isinstance(pending, dict):
        return

    def done():
        try:
            os.remove(RESTORE_FILE)
        except OSError:
            pass

    # The request stays until the restore has finished (or failed for good), so a container killed half-way retries
    # it on the next start instead of dropping it; two tries at most, so a broken one cannot loop.
    tries = int(pending.get("tries") or 0) + 1 if str(pending.get("tries") or 0).isdigit() else 1
    if tries > 2:
        print("# WARN restore: given up after two tries; nothing more is restored")
        done()
        return
    write_json(RESTORE_FILE, {**pending, "tries": tries}, indent=None)
    name = pending.get("backup", "")
    src = os.path.join(BACKUP_DIR, name)
    if not BACKUP_NAME_RE.match(name) or not os.path.isfile(src):
        print(f"# WARN restore: {name} is not a backup; nothing restored")
        done()
        return
    made = cmd_backup("before restoring " + name, "force", protect=name)
    if made is False:
        print(f"# WARN restore of {name} not done: the safety backup of what is there failed, so nothing was replaced")
        done()
        return
    staging = tempfile.mkdtemp(dir=DATA_DIR, prefix=".flux-restore-")
    try:
        with tarfile.open(src) as t:
            members = [m for m in t.getmembers()
                       if m.name.split("/")[0] in ("Config", "Saves", "Mods", "workshop.json", "mods.json")]
            if not members or any(m.issym() or m.islnk() or ".." in m.name.split("/") for m in members):
                raise ValueError("not a Barotrauma backup")
            t.extractall(staging, members=members, filter="data")
        swap_in(staging, "Config", CONFIG_DIR)
        swap_in(staging, "Saves", SAVES_DIR)
        swap_in(staging, "Mods", MODS_DIR)
        for f, dest in (("workshop.json", WORKSHOP_FILE), ("mods.json", MODS_STATE_FILE)):
            if os.path.isfile(os.path.join(staging, f)):
                os.replace(os.path.join(staging, f), dest)
        # Edits made against the files that were just replaced would undo the restore.
        for path in (SETTINGS_PENDING, ADMIN_EDITS_FILE):
            try:
                os.remove(path)
            except OSError:
                pass
        print(f"# restored {name}")
        done()
    except (OSError, tarfile.TarError, ValueError) as e:
        print(f"# WARN restore of {name} failed ({e}); nothing changed")
        done()
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# ------------------------------------------------------------------------------------------------
# Game updates that did not land: a planned update restart remembers its target; after the update
# step a target the install did not reach is remembered as failed, and the watcher leaves that
# build alone for 6 hours instead of restarting the server for it every half hour.
# ------------------------------------------------------------------------------------------------

def cmd_update_target(build):
    write_json(UPDATE_TARGET_FILE, {"target": str(build), "at": int(time.time())}, indent=None)


def cmd_update_check():
    target = read_json(UPDATE_TARGET_FILE)
    if not isinstance(target, dict):
        return
    try:
        os.remove(UPDATE_TARGET_FILE)
    except OSError:
        pass
    have = installed_build()
    if have and have != target.get("target"):
        write_json(UPDATE_FAILED_FILE, {"target": target.get("target"), "at": int(time.time()), "installed": have}, indent=None)
        print(f"# WARN the update to build {target.get('target')} did not install (still {have}): not retried for 6 hours")
    else:
        try:
            os.remove(UPDATE_FAILED_FILE)
        except OSError:
            pass


def cmd_update_skip(build):
    failed = read_json(UPDATE_FAILED_FILE, {}) or {}
    recent = failed.get("target") == str(build) and time.time() - int(failed.get("at") or 0) < UPDATE_FAILED_SKIP
    sys.exit(0 if recent else 1)


LOCKED_COMMANDS = {"apply", "set-settings", "reset-settings", "set-admins"}


def main(argv):
    if not argv:
        print(__doc__, file=sys.stderr)
        return 64
    cmd, rest = argv[0], argv[1:]
    commands = {
        "apply": (cmd_apply, 0),
        "state": (cmd_state, (1, 2)),
        "status": (cmd_status, 0),
        "connect": (cmd_connect, 0),
        "settings": (cmd_settings, 0),
        "set-settings": (cmd_set_settings, 1),
        "reset-settings": (cmd_reset_settings, 0),
        "saves": (cmd_saves, 0),
        "save-delete": (cmd_save_delete, 1),
        "admins": (cmd_admins, 0),
        "set-admins": (cmd_set_admins, 1),
        "mods": (cmd_mods, 0),
        "mod-install": (cmd_mod_install, 1),
        "mod-enable": (cmd_mod_enable, 2),
        "mod-remove": (cmd_mod_remove, 1),
        "workshop-add": (cmd_workshop_add, 1),
        "workshop-enable": (cmd_workshop_enable, 2),
        "workshop-remove": (cmd_workshop_remove, 1),
        "workshop-sync": (cmd_workshop_sync, 0),
        "restart": (cmd_restart, 0),
        "backup": (cmd_backup, (1, 2)),
        "backup-panel": (cmd_backup_panel, (0, 2)),
        "backups": (cmd_backups, 0),
        "restore": (cmd_restore, 1),
        "do-restore": (cmd_do_restore, 0),
        "note": (cmd_note, (1, 2)),
        "update-target": (cmd_update_target, 1),
        "update-check": (cmd_update_check, 0),
        "update-skip": (cmd_update_skip, 1),
    }
    if cmd not in commands:
        print(__doc__, file=sys.stderr)
        return 64
    fn, arity = commands[cmd]
    allowed = arity if isinstance(arity, tuple) else (arity,)
    if len(rest) not in allowed:
        print(__doc__, file=sys.stderr)
        return 64
    lock = None
    if cmd in LOCKED_COMMANDS:
        # One writer of the settings, the admin edits and the seeds at a time: two panel saves in a row (or a save
        # while the supervisor applies) would otherwise lose one of them.
        try:
            import fcntl
            os.makedirs(STATE_DIR, exist_ok=True)
            lock = open(os.path.join(STATE_DIR, ".lock"), "w")
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError:
            lock = None
    try:
        fn(*rest)
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001 - the hub parses JSON, never a traceback
        print(f"{cmd} failed: {type(e).__name__}: {e}", file=sys.stderr)
        if cmd in ("apply", "backup", "do-restore", "workshop-sync", "update-check", "state", "note", "update-target"):
            return 1
        out({"ok": False, "error": f"{type(e).__name__}: {e}"})
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

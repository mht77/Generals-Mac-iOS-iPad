#!/usr/bin/env python3
"""Clone a skirmish AI player in SkirmishScripts.scb or in a map's SidesList.

Usage:
    skirmish_ai.py scb --in SkirmishScripts.scb --out <scb> \\
        --clone SkirmishAmerica=SkirmishAmericaNavalGeneral --faction FactionAmericaNavalGeneral \\
        --rename AmericaCommandCenter=Navy_AmericaCommandCenter --rename AmericaVehicleDozer=Navy_AmericaVehicleDozer
    skirmish_ai.py map --in <map> --out <map> --clone SkirmishAmerica=SkirmishAmericaNavalGeneral \\
        --faction FactionAmericaNavalGeneral [--rename A=B ...]
    skirmish_ai.py embed --in <map> --out <map> --scb SkirmishScripts.scb --spec skirmish_ai.txt
    skirmish_ai.py check <scb or map> ...     # parse + serialize must reproduce the file

An AI slot binds to the map side whose PlayerTemplate has the AI's Side (Player::init), and that side gets the
script list from SkirmishScripts.scb with the same player name (SidesList::prepareForMP_or_Skirmish). A new faction
therefore needs a side in every map and a player in the scb. Both lists hold at most 16 players, so instead of
growing the shared scb, embed copies the AI scripts and teams into a map's own sides: a map whose skirmish sides
carry scripts never loads the scb, and it may drop sides it does not need to make room. Both are built the way retail built each general from
its base faction: copy the player, its script list and its teams; rename the default team team<source> to
team<target> and give every other team the next free WorldBuilder copy suffix ". N"; apply --rename to whole strings
(object templates in script parameters, team unit types, build lists). Script names stay as they are.
"""

import argparse
import struct
import sys
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "maps"))
from mapfile import (  # noqa: E402
    DICT_ASCII, DICT_UNICODE, Chunk, MapFile, Reader, Writer, parse_map, read_dict, serialize_map, unwrap, write_dict,
)

MAX_PLAYER_COUNT = 16
CHUNK_HEADER = 10
COORD3D = 16

PARAM_TYPES = [
    "INT", "REAL", "SCRIPT", "TEAM", "COUNTER", "FLAG", "COMPARISON", "WAYPOINT", "BOOLEAN", "TRIGGER_AREA",
    "TEXT_STRING", "SIDE", "SOUND", "SCRIPT_SUBROUTINE", "UNIT", "OBJECT_TYPE", "COORD3D", "ANGLE", "TEAM_STATE",
    "RELATION", "AI_MOOD", "DIALOG", "MUSIC", "MOVIE", "WAYPOINT_PATH", "LOCALIZED_TEXT", "BRIDGE", "KIND_OF_PARAM",
    "ATTACK_PRIORITY_SET", "RADAR_EVENT_TYPE", "SPECIAL_POWER", "SCIENCE", "UPGRADE", "COMMANDBUTTON_ABILITY",
    "BOUNDARY", "BUILDABLE", "SURFACES_ALLOWED", "SHAKE_INTENSITY", "COMMAND_BUTTON", "FONT_NAME", "OBJECT_STATUS",
    "COMMANDBUTTON_ALL_ABILITIES", "SKIRMISH_WAYPOINT_PATH", "COLOR", "EMOTICON", "OBJECT_PANEL_FLAG", "FACTION_NAME",
    "OBJECT_TYPE_LIST", "REVEALNAME", "SCIENCE_AVAILABILITY", "LEFT_OR_RIGHT", "PERCENT",
]

DictPairs = List[Tuple[int, int, object]]


@dataclass
class Raw:
    """A chunk this tool has no schema for, kept verbatim."""
    name: str
    version: int
    data: bytes


@dataclass
class Parameter:
    kind: int
    value_int: int = 0
    value_real: bytes = b"\0\0\0\0"
    string: str = ""
    coord: bytes = b""


@dataclass
class Condition:
    version: int
    type: int
    name_key: Optional[int]
    params: List[Parameter]
    trailing: bytes = b""


@dataclass
class OrCondition:
    version: int
    children: List[Union[Condition, Raw]]
    trailing: bytes = b""


@dataclass
class Action:
    name: str
    version: int
    type: int
    name_key: Optional[int]
    params: List[Parameter]
    trailing: bytes = b""


@dataclass
class Script:
    version: int
    name: str
    comment: str
    condition_comment: str
    action_comment: str
    flags: bytes
    delay: Optional[int]
    children: List[Union[OrCondition, Action, Raw]]
    trailing: bytes = b""


@dataclass
class ScriptGroup:
    version: int
    name: str
    active: int
    subroutine: Optional[int]
    children: List[Union[Script, Raw]]
    trailing: bytes = b""


@dataclass
class ScriptList:
    version: int
    children: List[Union[Script, ScriptGroup, Raw]]
    trailing: bytes = b""


@dataclass
class PlayerScripts:
    version: int
    lists: List[Union[ScriptList, Raw]]
    trailing: bytes = b""


@dataclass
class BuildEntry:
    building: str
    template: str
    location: bytes
    angle: bytes
    initially_built: int
    rebuilds: int
    script: str = ""
    health: int = 100
    whiner: int = 0
    unsellable: int = 0
    repairable: int = 0


@dataclass
class Side:
    dict: DictPairs
    build_list: List[BuildEntry] = field(default_factory=list)


@dataclass
class SidesList:
    version: int
    sides: List[Side]
    teams: List[DictPairs]
    children: List[Union[PlayerScripts, Raw]]
    trailing: bytes = b""


@dataclass
class ScriptsPlayers:
    version: int
    with_dicts: int
    names: List[str]
    dicts: List[DictPairs]


Node = Union[PlayerScripts, ScriptList, ScriptGroup, Script, OrCondition, Condition, Action, Raw]


def split(data: bytes, pos: int, names: Dict[int, str]) -> Tuple[List[Raw], bytes]:
    """Split data[pos:] into chunks; like DataChunkInput::parse, fewer than a header's bytes left over end the list."""
    out = []
    while len(data) - pos >= CHUNK_HEADER:
        cid, version, size = struct.unpack_from("<IHi", data, pos)
        pos += CHUNK_HEADER
        if size < 0 or pos + size > len(data):
            raise ValueError(f"chunk {names.get(cid, cid)} overruns its container")
        out.append(Raw(names[cid], version, data[pos:pos + size]))
        pos += size
    return out, data[pos:]


def read_param(r: Reader) -> Parameter:
    kind = r.int()
    if kind == COORD3D:
        return Parameter(kind, coord=r.bytes(12))
    return Parameter(kind, r.int(), r.bytes(4), r.ascii())


def write_param(w: Writer, p: Parameter) -> None:
    w.int(p.kind)
    if p.kind == COORD3D:
        w.bytes(p.coord)
    else:
        w.int(p.value_int)
        w.bytes(p.value_real)
        w.ascii(p.string)


def read_params(r: Reader) -> List[Parameter]:
    return [read_param(r) for _ in range(r.int())]


def parse_condition(raw: Raw) -> Condition:
    r = Reader(raw.data)
    kind = r.int()
    key = r.int() if raw.version >= 4 else None
    params = read_params(r)
    return Condition(raw.version, kind, key, params, r.rest())


def parse_action(raw: Raw) -> Action:
    r = Reader(raw.data)
    kind = r.int()
    key = r.int() if raw.version >= 2 else None
    params = read_params(r)
    return Action(raw.name, raw.version, kind, key, params, r.rest())


def parse_or(raw: Raw, names: Dict[int, str]) -> OrCondition:
    subs, trailing = split(raw.data, 0, names)
    return OrCondition(raw.version, [parse_condition(s) if s.name == "Condition" else s for s in subs], trailing)


def parse_script(raw: Raw, names: Dict[int, str]) -> Script:
    r = Reader(raw.data)
    text = [r.ascii() for _ in range(4)]
    flags = r.bytes(6)
    delay = r.int() if raw.version >= 2 else None
    subs, trailing = split(raw.data, r.pos, names)
    children: List[Union[OrCondition, Action, Raw]] = []
    for s in subs:
        if s.name == "OrCondition":
            children.append(parse_or(s, names))
        elif s.name in ("ScriptAction", "ScriptActionFalse"):
            children.append(parse_action(s))
        else:
            children.append(s)
    return Script(raw.version, *text, flags, delay, children, trailing)


def parse_group(raw: Raw, names: Dict[int, str]) -> ScriptGroup:
    r = Reader(raw.data)
    name = r.ascii()
    active = r.byte()
    subroutine = r.byte() if raw.version == 2 else None
    subs, trailing = split(raw.data, r.pos, names)
    return ScriptGroup(raw.version, name, active, subroutine,
                       [parse_script(s, names) if s.name == "Script" else s for s in subs], trailing)


def parse_script_list(raw: Raw, names: Dict[int, str]) -> ScriptList:
    subs, trailing = split(raw.data, 0, names)
    children: List[Union[Script, ScriptGroup, Raw]] = []
    for s in subs:
        if s.name == "Script":
            children.append(parse_script(s, names))
        elif s.name == "ScriptGroup":
            children.append(parse_group(s, names))
        else:
            children.append(s)
    return ScriptList(raw.version, children, trailing)


def parse_player_scripts(raw: Raw, names: Dict[int, str]) -> PlayerScripts:
    subs, trailing = split(raw.data, 0, names)
    return PlayerScripts(raw.version, [parse_script_list(s, names) if s.name == "ScriptList" else s for s in subs],
                         trailing)


def parse_scripts_players(raw: Raw) -> ScriptsPlayers:
    r = Reader(raw.data)
    with_dicts = r.int() if raw.version >= 2 else 0
    names, dicts = [], []
    for _ in range(r.int()):
        names.append(r.ascii())
        if with_dicts:
            dicts.append(read_dict(r))
    if r.remaining():
        raise ValueError("ScriptsPlayers has trailing data")
    return ScriptsPlayers(raw.version, with_dicts, names, dicts)


def parse_teams(data: bytes) -> List[DictPairs]:
    r = Reader(data)
    teams = []
    while r.remaining():
        teams.append(read_dict(r))
    return teams


def parse_sides(raw: Raw, names: Dict[int, str]) -> SidesList:
    r = Reader(raw.data)
    sides = []
    for _ in range(r.int()):
        side = Side(read_dict(r))
        for _ in range(r.int()):
            entry = BuildEntry(r.ascii(), r.ascii(), r.bytes(12), r.bytes(4), r.byte(), r.int())
            if raw.version >= 3:
                entry.script, entry.health = r.ascii(), r.int()
                entry.whiner, entry.unsellable, entry.repairable = r.byte(), r.byte(), r.byte()
            side.build_list.append(entry)
        sides.append(side)
    teams = [read_dict(r) for _ in range(r.int())] if raw.version >= 2 else []
    subs, trailing = split(raw.data, r.pos, names)
    children = [parse_player_scripts(s, names) if s.name == "PlayerScriptsList" else s for s in subs]
    return SidesList(raw.version, sides, teams, children, trailing)


def chunk_bytes(name: str, version: int, body: bytes, ids: Dict[str, int]) -> bytes:
    return struct.pack("<IHi", ids[name], version, len(body)) + body


def write_params(w: Writer, params: List[Parameter]) -> None:
    w.int(len(params))
    for p in params:
        write_param(w, p)


def encode(node: Node, ids: Dict[str, int]) -> bytes:
    """Serialize a node as a full chunk (header + body), recomputing every size below it."""
    if isinstance(node, Raw):
        return chunk_bytes(node.name, node.version, node.data, ids)
    w = Writer()
    if isinstance(node, PlayerScripts):
        name, kids = "PlayerScriptsList", node.lists
    elif isinstance(node, ScriptList):
        name, kids = "ScriptList", node.children
    elif isinstance(node, ScriptGroup):
        name, kids = "ScriptGroup", node.children
        w.ascii(node.name)
        w.byte(node.active)
        if node.subroutine is not None:
            w.byte(node.subroutine)
    elif isinstance(node, Script):
        name, kids = "Script", node.children
        for text in (node.name, node.comment, node.condition_comment, node.action_comment):
            w.ascii(text)
        w.bytes(node.flags)
        if node.delay is not None:
            w.int(node.delay)
    elif isinstance(node, OrCondition):
        name, kids = "OrCondition", node.children
    else:
        name, kids = ("Condition" if isinstance(node, Condition) else node.name), []
        w.int(node.type)
        if node.name_key is not None:
            w.int(node.name_key)
        write_params(w, node.params)
    data = w.result() + b"".join(encode(k, ids) for k in kids) + node.trailing
    return chunk_bytes(name, node.version, data, ids)


def body(node: Node, ids: Dict[str, int]) -> bytes:
    return encode(node, ids)[CHUNK_HEADER:]


def serialize_scripts_players(sp: ScriptsPlayers) -> bytes:
    w = Writer()
    if sp.version >= 2:
        w.int(sp.with_dicts)
    w.int(len(sp.names))
    for i, name in enumerate(sp.names):
        w.ascii(name)
        if sp.with_dicts:
            write_dict(w, sp.dicts[i])
    return w.result()


def serialize_teams(teams: List[DictPairs]) -> bytes:
    w = Writer()
    for team in teams:
        write_dict(w, team)
    return w.result()


def serialize_sides(sl: SidesList, ids: Dict[str, int]) -> bytes:
    w = Writer()
    w.int(len(sl.sides))
    for side in sl.sides:
        write_dict(w, side.dict)
        w.int(len(side.build_list))
        for e in side.build_list:
            w.ascii(e.building)
            w.ascii(e.template)
            w.bytes(e.location)
            w.bytes(e.angle)
            w.byte(e.initially_built)
            w.int(e.rebuilds)
            if sl.version >= 3:
                w.ascii(e.script)
                w.int(e.health)
                w.byte(e.whiner)
                w.byte(e.unsellable)
                w.byte(e.repairable)
    if sl.version >= 2:
        w.int(len(sl.teams))
        for team in sl.teams:
            write_dict(w, team)
    return w.result() + b"".join(encode(c, ids) for c in sl.children) + sl.trailing


def dict_get(pairs: DictPairs, key: int) -> object:
    for k, _, v in pairs:
        if k == key:
            return v
    return None


def unicode_raw(text: str) -> bytes:
    return struct.pack("<H", len(text)) + text.encode("utf-16-le")


def unicode_text(raw: bytes) -> str:
    return raw[2:].decode("utf-16-le")


class Renamer:
    """Rewrites the strings of a cloned player and counts what changed.

    Retail clones (e.g. SkirmishAmericaAirForceGeneral from SkirmishAmerica) keep script names, give every team a
    WorldBuilder-style ". N" copy suffix except the default team "team<player>", and swap object templates.
    """

    def __init__(self, source: str, target: str, renames: Dict[str, str], team_map: Dict[str, str]):
        self.source = source
        self.target = target
        self.renames = renames
        self.team_map = team_map
        self.counts: Counter = Counter()
        self.untouched: Counter = Counter()

    def string(self, text: str, kind: str) -> str:
        new = text
        if kind in ("TEAM", "team name") and text in self.team_map:
            new = self.team_map[text]
        elif text in self.renames:
            new = self.renames[text]
        elif text == self.source:
            new = self.target
        if new != text:
            self.counts[(kind, text, new)] += 1
        elif self.source in text:
            self.untouched[(kind, text)] += 1
        return new

    def param(self, p: Parameter) -> Parameter:
        if p.kind == COORD3D:
            return p
        kind = PARAM_TYPES[p.kind] if p.kind < len(PARAM_TYPES) else str(p.kind)
        return replace(p, string=self.string(p.string, kind))

    def node(self, node: Node) -> Node:
        if isinstance(node, Raw):
            raise ValueError(f"cannot rename inside unparsed chunk {node.name}")
        if isinstance(node, (Condition, Action)):
            return replace(node, params=[self.param(p) for p in node.params])
        if isinstance(node, PlayerScripts):
            return replace(node, lists=[self.node(n) for n in node.lists])
        return replace(node, children=[self.node(n) for n in node.children])

    def team(self, pairs: DictPairs, name_key: int, owner_key: int) -> DictPairs:
        out = []
        for k, t, v in pairs:
            if t == DICT_ASCII:
                v = self.string(v, "team name" if k == name_key else "team owner" if k == owner_key else "team field")
            out.append((k, t, v))
        return out


def team_map_for(source_teams: List[str], source: str, target: str, existing: List[str]) -> Dict[str, str]:
    """Map the source's team names to the clone's: team<source> -> team<target>, others get the first free ". N"."""
    taken = set(existing)
    default = "team" + source
    others = [n for n in source_teams if n != default]
    n = 1
    while any(f"{name}. {n}" in taken for name in others):
        n += 1
    mapping = {name: f"{name}. {n}" for name in others}
    if default in source_teams:
        mapping[default] = "team" + target
    clashes = sorted(set(mapping.values()) & taken)
    if clashes:
        raise ValueError(f"team names already exist: {', '.join(clashes)}")
    return mapping


def key_ids(mf: MapFile, *keys: str) -> List[int]:
    ids = mf.ids()
    missing = [k for k in keys if k not in ids]
    if missing:
        raise ValueError(f"name table lacks {', '.join(missing)}")
    return [ids[k] for k in keys]


def check_player_room(count: int, what: str) -> List[str]:
    if count > MAX_PLAYER_COUNT:
        raise ValueError(f"{what} would hold {count} players; the engine reads at most {MAX_PLAYER_COUNT}")
    if count == MAX_PLAYER_COUNT:
        # Before GeneralsX, ScriptList::ParseScriptsDataChunk asserted numLists < MAX_PLAYER_COUNT in debug builds.
        return [f"{what} now holds {count} players, the most the engine reads"]
    return []


def clone_player_dict(mf: MapFile, pairs: DictPairs, source: str, target: str, faction: str) -> DictPairs:
    name_key, faction_key = key_ids(mf, "playerName", "playerFaction")
    out = []
    for k, t, v in pairs:
        if k == name_key:
            v = target
        elif k == faction_key:
            v = faction
        elif t == DICT_UNICODE and unicode_text(v) == source:
            v = unicode_raw(target)
        out.append((k, t, v))
    return out


@dataclass
class CloneReport:
    scripts: int = 0
    groups: int = 0
    teams: int = 0
    team_suffix: str = ""
    renamed: Counter = field(default_factory=Counter)
    untouched: Counter = field(default_factory=Counter)
    warnings: List[str] = field(default_factory=list)

    def lines(self) -> List[str]:
        out = [f"cloned {self.groups} groups, {self.scripts} scripts, {self.teams} teams (team suffix '{self.team_suffix}')"]
        by_kind: Counter = Counter()
        for (kind, old, new), n in self.renamed.items():
            if kind not in ("TEAM", "team name", "team owner"):
                out.append(f"  {kind}: {old} -> {new} x{n}")
            by_kind[kind] += n
        out.append(f"  team names {by_kind['team name']}, team owners {by_kind['team owner']}, "
                   f"TEAM parameters {by_kind['TEAM']} renamed")
        for (kind, text), n in self.untouched.items():
            out.append(f"  left as-is ({kind}): {text} x{n}")
        out += [f"  warning: {w}" for w in self.warnings]
        return out


def count_scripts(node: Node) -> Tuple[int, int]:
    if isinstance(node, Script):
        return 1, 0
    if isinstance(node, (ScriptList, ScriptGroup)):
        scripts, groups = 0, int(isinstance(node, ScriptGroup))
        for child in node.children:
            s, g = count_scripts(child)
            scripts, groups = scripts + s, groups + g
        return scripts, groups
    return 0, 0


def clone_teams(teams: List[DictPairs], owner_key: int, name_key: int, source: str, target: str,
                renames: Dict[str, str]) -> Tuple[List[DictPairs], Renamer]:
    owned = [t for t in teams if dict_get(t, owner_key) == source]
    team_map = team_map_for([dict_get(t, name_key) for t in owned], source, target,
                            [dict_get(t, name_key) for t in teams])
    renamer = Renamer(source, target, renames, team_map)
    return [renamer.team(t, name_key, owner_key) for t in owned], renamer


def fill_report(report: Optional[CloneReport], renamer: Renamer, script_list: Optional[Node], teams: int,
                warnings: List[str]) -> None:
    if report is None:
        return
    report.warnings += warnings
    report.scripts, report.groups = count_scripts(script_list) if script_list else (0, 0)
    report.teams = teams
    suffixes = {v[len(k):] for k, v in renamer.team_map.items() if k != "team" + renamer.source}
    report.team_suffix = ", ".join(sorted(suffixes))
    report.renamed.update(renamer.counts)
    report.untouched.update(renamer.untouched)


def clone_player(scb_bytes: bytes, source: str = "SkirmishAmerica", target: str = "SkirmishAmericaNavalGeneral",
                 faction: str = "FactionAmericaNavalGeneral", renames: Optional[Dict[str, str]] = None,
                 report: Optional[CloneReport] = None) -> bytes:
    """Append a copy of source to a SkirmishScripts.scb as target, with its scripts and teams renamed."""
    mf = parse_map(scb_bytes)
    names, ids = mf.names(), mf.ids()
    players_chunk, scripts_chunk, teams_chunk = (mf.get(n) for n in ("ScriptsPlayers", "PlayerScriptsList",
                                                                    "ScriptTeams"))

    players = parse_scripts_players(Raw("ScriptsPlayers", players_chunk.version, players_chunk.data))
    if source not in players.names:
        raise ValueError(f"no player {source} in ScriptsPlayers")
    if target in players.names:
        raise ValueError(f"player {target} already exists")
    index = players.names.index(source)
    warnings = check_player_room(len(players.names) + 1, "ScriptsPlayers")
    scripts = parse_player_scripts(Raw("PlayerScriptsList", scripts_chunk.version, scripts_chunk.data), names)
    if len(scripts.lists) != len(players.names):
        raise ValueError(f"{len(scripts.lists)} script lists for {len(players.names)} players")

    owner_key, name_key = key_ids(mf, "teamOwner", "teamName")
    teams = parse_teams(teams_chunk.data)
    new_teams, renamer = clone_teams(teams, owner_key, name_key, source, target, renames or {})

    players.names.append(target)
    if players.with_dicts:
        players.dicts.append(clone_player_dict(mf, players.dicts[index], source, target, faction))
    scripts.lists.append(renamer.node(scripts.lists[index]))
    teams += new_teams

    mf.replace(Chunk("ScriptsPlayers", players_chunk.version, serialize_scripts_players(players)))
    mf.replace(Chunk("PlayerScriptsList", scripts.version, body(scripts, ids)))
    mf.replace(Chunk("ScriptTeams", teams_chunk.version, serialize_teams(teams)))
    fill_report(report, renamer, scripts.lists[index], len(new_teams), warnings)
    return serialize_map(mf)


def add_side_to_map(map_bytes: bytes, source: str = "SkirmishAmerica", target: str = "SkirmishAmericaNavalGeneral",
                    faction: str = "FactionAmericaNavalGeneral", renames: Optional[Dict[str, str]] = None,
                    report: Optional[CloneReport] = None) -> bytes:
    """Append a copy of a map side, its teams and its script list as target with the given faction."""
    mf = parse_map(map_bytes)
    names, ids = mf.names(), mf.ids()
    chunk = mf.get("SidesList")
    sides = parse_sides(Raw("SidesList", chunk.version, chunk.data), names)
    player_key, owner_key, name_key = key_ids(mf, "playerName", "teamOwner", "teamName")

    side_names = [dict_get(s.dict, player_key) for s in sides.sides]
    if source not in side_names:
        raise ValueError(f"map has no side {source}")
    if target in side_names:
        raise ValueError(f"map already has side {target}")
    index = side_names.index(source)
    warnings = check_player_room(len(sides.sides) + 1, "SidesList")

    new_teams, renamer = clone_teams(sides.teams, owner_key, name_key, source, target, renames or {})
    src = sides.sides[index]
    sides.sides.append(Side(clone_player_dict(mf, src.dict, source, target, faction),
                            [replace(e, template=renamer.string(e.template, "build list")) for e in src.build_list]))
    sides.teams += new_teams
    script_list = None
    for child in sides.children:
        if isinstance(child, PlayerScripts):
            while len(child.lists) < len(sides.sides) - 1:
                child.lists.append(ScriptList(1, []))
            script_list = child.lists[index]
            child.lists.append(renamer.node(script_list))

    mf.replace(Chunk("SidesList", chunk.version, serialize_sides(sides, ids)))
    fill_report(report, renamer, script_list, len(new_teams), warnings)
    return serialize_map(mf)


@dataclass
class CloneSpec:
    source: str
    target: str
    faction: str
    renames: Dict[str, str]
    boats: List[str] = field(default_factory=list)
    boat_caps: Dict[str, int] = field(default_factory=dict)
    boat_script: str = ""
    boat_copies: Dict[str, str] = field(default_factory=dict)


def parse_boats(words: List[str], number: int) -> Tuple[List[str], Dict[str, int]]:
    """<boat> [Max <n>] ... -> boats and their caps."""
    boats, caps = [], {}
    while words:
        boat, *words = words
        if boat == "Max":
            raise ValueError(f"spec:{number}: Max must follow a boat")
        boats.append(boat)
        if words[:1] == ["Max"]:
            if len(words) < 2 or not words[1].isdigit():
                raise ValueError(f"spec:{number}: expected Max <n>")
            caps[boat] = int(words[1])
            words = words[2:]
    return boats, caps


@dataclass
class ModifySpec:
    """An existing skirmish player edited in place: object names renamed, and for every team that uses a unit in
    boat_copies, an extra "<team> Boats" team of the matching boats that hunts with boat_script. With source set,
    the player's scripts and teams are first replaced by a copy of source's."""
    player: str
    renames: Dict[str, str]
    source: str = ""
    boat_copies: Dict[str, str] = field(default_factory=dict)
    boat_caps: Dict[str, int] = field(default_factory=dict)
    boat_script: str = ""


def parse_spec(text: str) -> Tuple[List[str], List[CloneSpec], List[ModifySpec]]:
    """Drop <player> lines, Clone <source> => <target> blocks (Faction = ..., Rename <old> => <new>,
    Boats = <unit> [Max <n>] ..., BoatCopy <unit> => <boat> [Max <n>], BoatScript = <script>, End) and Modify
    <player> blocks (From <player>,
    Rename <old> => <new>, BoatCopy <unit> => <boat> [Max <n>], BoatScript = <script>, End)."""
    drops, clones, modifies, current = [], [], [], None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        word, _, rest = line.partition(" ")
        if current is None and word == "Drop":
            drops.append(rest.strip())
        elif current is None and word == "Clone":
            source, _, target = rest.partition("=>")
            current = CloneSpec(source.strip(), target.strip(), "", {})
        elif current is None and word == "Modify":
            current = ModifySpec(rest.strip(), {})
        elif current is not None and word == "Faction" and isinstance(current, CloneSpec):
            current.faction = rest.lstrip("= ").strip()
        elif current is not None and word == "From" and isinstance(current, ModifySpec):
            current.source = rest.strip()
        elif current is not None and word == "Rename":
            old, _, new = rest.partition("=>")
            current.renames[old.strip()] = new.strip()
        elif current is not None and word == "Boats" and isinstance(current, CloneSpec):
            boats, caps = parse_boats(rest.lstrip("= ").split(), number)
            current.boats += boats
            current.boat_caps.update(caps)
        elif current is not None and word == "BoatCopy":
            unit, _, target = rest.partition("=>")
            boat, *cap = target.split()
            current.boat_copies[unit.strip()] = boat
            if cap:
                if len(cap) != 2 or cap[0] != "Max" or not cap[1].isdigit():
                    raise ValueError(f"spec:{number}: expected BoatCopy <unit> => <boat> [Max <n>]")
                current.boat_caps[boat] = int(cap[1])
        elif current is not None and word == "BoatScript":
            current.boat_script = rest.lstrip("= ").strip()
        elif current is not None and word == "End":
            if isinstance(current, ModifySpec):
                if not current.player:
                    raise ValueError(f"spec:{number}: Modify needs a player")
                if bool(current.boat_copies) != bool(current.boat_script):
                    raise ValueError(f"spec:{number}: BoatCopy and BoatScript go together")
                modifies.append(current)
            else:
                if not (current.source and current.target and current.faction):
                    raise ValueError(f"spec:{number}: Clone needs a source, a target and a Faction")
                if bool(current.boats or current.boat_copies) != bool(current.boat_script):
                    raise ValueError(f"spec:{number}: Boats or BoatCopy and BoatScript go together")
                clones.append(current)
            current = None
        else:
            raise ValueError(f"spec:{number}: unexpected '{line}'")
    if current is not None:
        raise ValueError("spec: block without End")
    return drops, clones, modifies


def script_names(node: Node) -> List[str]:
    if isinstance(node, Script):
        return [node.name]
    if isinstance(node, (ScriptList, ScriptGroup)):
        return [n for c in node.children for n in script_names(c)]
    return []


MAX_TEAM_UNIT_TYPES = 7
MAX_GENERIC_SCRIPTS = 16


BOAT_TEAM_MAX = 2


def team_tools(mf: MapFile, script: str):
    """Helpers over a team's unit slots: used(team, slot) -> unit or None, without(team, slots) zeroes their counts,
    hunting(team, name) drops the generic script hooks and runs script on creation."""
    ids = mf.ids()
    name_key, create_key = key_ids(mf, "teamName", "teamOnCreateScript")
    hooks = {ids[f"teamGenericScriptHook{i}"] for i in range(MAX_GENERIC_SCRIPTS) if f"teamGenericScriptHook{i}" in ids}
    slot_keys = [tuple(ids.get(f"{k}{i}") for k in ("teamUnitType", "teamUnitMinCount", "teamUnitMaxCount"))
                 for i in range(1, MAX_TEAM_UNIT_TYPES + 1)]

    def used(pairs: DictPairs, slot) -> Optional[str]:
        kind, low, high = slot
        unit = dict_get(pairs, kind)
        if unit and unit != "<none>" and ((dict_get(pairs, low) or 0) > 0 or (dict_get(pairs, high) or 0) > 0):
            return unit
        return None

    def without(pairs: DictPairs, slots) -> DictPairs:
        counts = {k for s in slots for k in s[1:]}
        return [(k, kind, 0 if k in counts else v) for k, kind, v in pairs]

    def hunting(pairs: DictPairs, name: Optional[str] = None) -> DictPairs:
        out = [(k, kind, script if k == create_key else name if name and k == name_key else v)
               for k, kind, v in pairs if k not in hooks]
        if dict_get(out, create_key) is None:
            out.append((create_key, DICT_ASCII, script))
        return out

    return used, without, hunting, slot_keys, name_key


def boat_team_maker(mf: MapFile, script: str, caps: Optional[Dict[str, int]] = None):
    """make(team, boat_slots, swaps, name): the team cut down to boat_slots, each unit swapped through swaps and
    capped at caps[boat] (default BOAT_TEAM_MAX), hunting with script. A named team is an extra team beside the
    source and ranks one point below it, since equal priorities are a coin toss in AIPlayer::selectTeamToBuild."""
    used, without, hunting, slot_keys, _ = team_tools(mf, script)
    (priority_key,) = key_ids(mf, "teamProductionPriority")

    def make(pairs: DictPairs, boat_slots, swaps: Optional[Dict[str, str]] = None,
             name: Optional[str] = None) -> DictPairs:
        land_slots = [s for s in slot_keys if used(pairs, s) and s not in boat_slots]
        boat_of = {s: (swaps or {}).get(used(pairs, s), used(pairs, s)) for s in boat_slots}
        kinds = {s[0]: boat for s, boat in boat_of.items()}
        limits = {k: (caps or {}).get(boat, BOAT_TEAM_MAX) for s, boat in boat_of.items() for k in s[1:]}
        cut = [(k, kind, kinds[k] if k in kinds else min(v, limits[k]) if k in limits else
                v - 1 if name and k == priority_key else v)
               for k, kind, v in without(pairs, land_slots)]
        return hunting(cut, name)

    return make


def boat_team_copies(teams: List[DictPairs], mf: MapFile, swaps: Dict[str, str], script: str,
                     caps: Optional[Dict[str, int]] = None) -> List[DictPairs]:
    """For each attack wave using a unit in swaps, a "<team> Boats" team with just those slots, each unit swapped for
    its boat (see boat_team_maker). The AI only picks a team when it owns a factory for every unit
    (AIPlayer::isPossibleToBuildTeam), so on maps without a shipyard these teams are never built.
    Boats back the land army up rather than replace it, so only "Wave" teams are copied."""
    used, _, _, slot_keys, name_key = team_tools(mf, script)
    make = boat_team_maker(mf, script, caps)
    copies = []
    for pairs in teams:
        if "Wave" not in dict_get(pairs, name_key):
            continue
        boat_slots = [s for s in slot_keys if used(pairs, s) in swaps]
        if boat_slots:
            copies.append(make(pairs, boat_slots, swaps, f"{dict_get(pairs, name_key)} Boats"))
    return copies


def rebase_player(script_list: Node, teams: List[DictPairs], source: str, target: str, owner_key: int,
                  name_key: int) -> Tuple[Node, List[DictPairs]]:
    """source's script list and teams, made target's; teams are all teams, target's own ones left out."""
    owned, renamer = clone_teams(teams, owner_key, name_key, source, target, {})
    return renamer.node(script_list), owned


def modify_player(script_list: Node, teams: List[DictPairs], mf: MapFile, spec: ModifySpec,
                  owner_key: int, name_key: int) -> Tuple[Node, List[DictPairs]]:
    """Apply a Modify block to one player's script list and its own teams; returns them, boat copies appended."""
    renamer = Renamer(spec.player, spec.player, spec.renames, {})
    script_list = renamer.node(script_list)
    teams = [renamer.team(t, name_key, owner_key) for t in teams]
    if spec.boat_copies:
        if spec.boat_script not in script_names(script_list):
            raise ValueError(f"{spec.player} has no script '{spec.boat_script}'")
        teams = teams + boat_team_copies(teams, mf, spec.boat_copies, spec.boat_script, spec.boat_caps)
    return script_list, teams


def modify_scb(scb_bytes: bytes, modifies: List[ModifySpec]) -> bytes:
    """SkirmishScripts.scb with Modify blocks applied to its players."""
    mf = parse_map(scb_bytes)
    names, ids = mf.names(), mf.ids()
    players_chunk, scripts_chunk, teams_chunk = (mf.get(n) for n in ("ScriptsPlayers", "PlayerScriptsList",
                                                                    "ScriptTeams"))
    players = parse_scripts_players(Raw("ScriptsPlayers", players_chunk.version, players_chunk.data))
    scripts = parse_player_scripts(Raw("PlayerScriptsList", scripts_chunk.version, scripts_chunk.data), names)
    owner_key, name_key = key_ids(mf, "teamOwner", "teamName")
    teams = parse_teams(teams_chunk.data)
    for spec in modifies:
        if spec.player not in players.names:
            raise ValueError(f"no player {spec.player} in ScriptsPlayers")
        index = players.names.index(spec.player)
        others = [t for t in teams if dict_get(t, owner_key) != spec.player]
        if spec.source:
            if spec.source not in players.names:
                raise ValueError(f"no player {spec.source} in ScriptsPlayers")
            script_list, owned = rebase_player(scripts.lists[players.names.index(spec.source)], others, spec.source,
                                               spec.player, owner_key, name_key)
        else:
            script_list, owned = scripts.lists[index], [t for t in teams if dict_get(t, owner_key) == spec.player]
        scripts.lists[index], new_owned = modify_player(script_list, owned, mf, spec, owner_key, name_key)
        teams = others + new_owned
    if len({dict_get(t, name_key) for t in teams}) != len(teams):
        raise ValueError("team names repeat after modifying")
    mf.replace(Chunk("PlayerScriptsList", scripts.version, body(scripts, ids)))
    mf.replace(Chunk("ScriptTeams", teams_chunk.version, serialize_teams(teams)))
    out = serialize_map(mf)
    if roundtrip(out) != out:
        raise ValueError("internal error: modified scb does not re-parse to the same bytes")
    return out


def naval_teams(teams: List[DictPairs], mf: MapFile, boats: List[str], script: str,
                caps: Optional[Dict[str, int]] = None) -> Tuple[List[DictPairs], int, int, int]:
    """Give boats teams of their own. Retail team scripts guard and attack land areas and follow land paths, so boats
    renamed into them sit at the shipyard. Only attack waves keep their boats (see boat_team_maker): a wave of only
    boats hunts with script, a mixed wave keeps its other units and its boat slots move to a new "<team> Boats" team.
    Guard, alert, expander and anti-air teams lose their boat slots, and are dropped if nothing else is left: as
    hunters they sailed off one or two at a time and died without a kill (AA tanks became boats that cannot hit air).
    Returns the teams and how many waves were boat-only, how many were split and how many other teams were dropped."""
    used, without, _, slot_keys, name_key = team_tools(mf, script)
    make = boat_team_maker(mf, script, caps)
    result, pure, split, dropped = [], 0, 0, 0
    for pairs in teams:
        boat_slots = [s for s in slot_keys if used(pairs, s) in boats]
        land_slots = [s for s in slot_keys if used(pairs, s) and used(pairs, s) not in boats]
        wave = "Wave" in dict_get(pairs, name_key)
        if not boat_slots:
            result.append(pairs)
        elif not wave:
            if land_slots:
                result.append(without(pairs, boat_slots))
            else:
                dropped += 1
        elif not land_slots:
            result.append(make(pairs, boat_slots))
            pure += 1
        else:
            result.append(without(pairs, boat_slots))
            result.append(make(pairs, boat_slots, name=f"{dict_get(pairs, name_key)} Boats"))
            split += 1
    return result, pure, split, dropped


class KeyMap:
    """Moves name-table ids (dict keys, condition and action names) from one file's table into another's."""

    def __init__(self, src: MapFile, dst: MapFile):
        self.names = src.names()
        self.dst = dst
        self.ids = dst.ids()

    def key(self, cid: int) -> int:
        name = self.names[cid]
        if name not in self.ids:
            self.ids[name] = max(self.ids.values(), default=0) + 1
            self.dst.table.append((name, self.ids[name]))
        return self.ids[name]

    def pairs(self, pairs: DictPairs) -> DictPairs:
        return [(self.key(k), t, v) for k, t, v in pairs]

    def node(self, node: Node) -> Node:
        if isinstance(node, Raw):
            raise ValueError(f"cannot move unparsed chunk {node.name} between files")
        self.chunk_name(node.name if isinstance(node, Action) else type(node).__name__)
        if isinstance(node, (Condition, Action)):
            if node.name_key is None:
                return node
            # DataChunkOutput::writeNameKey stores (name-table id << 8) | DICT_ASCIISTRING.
            return replace(node, name_key=(self.key(node.name_key >> 8) << 8) | (node.name_key & 0xFF))
        if isinstance(node, PlayerScripts):
            return replace(node, lists=[self.node(n) for n in node.lists])
        return replace(node, children=[self.node(n) for n in node.children])

    def chunk_name(self, kind: str) -> None:
        name = "PlayerScriptsList" if kind == "PlayerScripts" else kind
        if name not in self.ids:
            self.ids[name] = max(self.ids.values(), default=0) + 1
            self.dst.table.append((name, self.ids[name]))


def embed_skirmish_ai(map_bytes: bytes, scb_bytes: bytes, drops: List[str], clones: List[CloneSpec],
                      modifies: Optional[List[ModifySpec]] = None) -> bytes:
    """Give a map its own skirmish AI: drop some skirmish sides, add cloned ones, and copy every skirmish side's
    scripts and teams out of SkirmishScripts.scb into the map. A map whose skirmish sides carry scripts is not given
    the shared scb (SidesList::prepareForMP_or_Skirmish), so new factions fit here without growing the scb."""
    mf, sb = parse_map(map_bytes), parse_map(scb_bytes)
    names, sb_names = mf.names(), sb.names()
    chunk = mf.get("SidesList")
    sides = parse_sides(Raw("SidesList", chunk.version, chunk.data), names)
    player_key, owner_key, name_key = key_ids(mf, "playerName", "teamOwner", "teamName")
    players = parse_scripts_players(Raw("ScriptsPlayers", sb.get("ScriptsPlayers").version,
                                        sb.get("ScriptsPlayers").data))
    sb_scripts = parse_player_scripts(Raw("PlayerScriptsList", sb.get("PlayerScriptsList").version,
                                          sb.get("PlayerScriptsList").data), sb_names)
    sb_owner, sb_name = key_ids(sb, "teamOwner", "teamName")
    sb_teams = parse_teams(sb.get("ScriptTeams").data)
    keys = KeyMap(sb, mf)

    holder = next((c for c in sides.children if isinstance(c, PlayerScripts)), None)
    if holder is None:
        keys.chunk_name("PlayerScripts")
        holder = PlayerScripts(1, [])
        sides.children.append(holder)
    lists = holder.lists + [ScriptList(1, []) for _ in range(len(sides.sides) - len(holder.lists))]
    side_names = [dict_get(s.dict, player_key) for s in sides.sides]
    # A map embedded before is embedded again from scratch: dropped sides are already gone, clones are redone.
    for drop in [d for d in drops if d in side_names] + [c.target for c in clones if c.target in side_names]:
        i = side_names.index(drop)
        del sides.sides[i], lists[i], side_names[i]
    for c in clones:
        if c.source not in side_names:
            raise ValueError(f"cannot clone {c.source} into {c.target} on this map")
        src = sides.sides[side_names.index(c.source)]
        sides.sides.append(Side(clone_player_dict(mf, src.dict, c.source, c.target, c.faction),
                                [replace(e, template=c.renames.get(e.template, e.template)) for e in src.build_list]))
        side_names.append(c.target)
        lists.append(ScriptList(1, []))
    warnings = check_player_room(len(sides.sides), "SidesList")

    skirmish = {n for n in side_names if n in players.names or any(c.target == n for c in clones)}
    teams = [t for t in sides.teams if dict_get(t, owner_key) not in skirmish | set(drops)]
    for i, name in enumerate(side_names):
        if name not in skirmish:
            continue
        clone = next((c for c in clones if c.target == name), None)
        source = clone.source if clone else name
        script_list = sb_scripts.lists[players.names.index(source)]
        owned = [t for t in sb_teams if dict_get(t, sb_owner) == source]
        modify = next((m for m in modifies or [] if m.player == name), None)
        if modify and modify.source and not clone:
            if modify.source not in players.names:
                raise ValueError(f"no player {modify.source} in the scb")
            script_list, owned = rebase_player(sb_scripts.lists[players.names.index(modify.source)],
                                               [t for t in sb_teams if dict_get(t, sb_owner) != name], modify.source,
                                               name, sb_owner, sb_name)
        if modify and not clone:
            script_list, owned = modify_player(script_list, owned, sb, modify, sb_owner, sb_name)
            sides.sides[i] = replace(sides.sides[i], build_list=[
                replace(e, template=modify.renames.get(e.template, e.template)) for e in sides.sides[i].build_list])
        if clone:
            owned, renamer = clone_teams(sb_teams, sb_owner, sb_name, source, name, clone.renames)
            script_list = renamer.node(script_list)
            if clone.boat_script and clone.boat_script not in script_names(script_list):
                raise ValueError(f"{source} has no script '{clone.boat_script}'")
            if clone.boats:
                if clone.boat_script not in script_names(script_list):
                    raise ValueError(f"{source} has no script '{clone.boat_script}'")
                owned, pure, split, dropped = naval_teams(owned, sb, clone.boats, clone.boat_script, clone.boat_caps)
                print(f"{name}: {pure} boat-only waves hunt with '{clone.boat_script}', {split} mixed waves split, "
                      f"{dropped} other boat-only teams dropped", file=sys.stderr)
            if clone.boat_copies:
                copies = boat_team_copies(owned, sb, clone.boat_copies, clone.boat_script, clone.boat_caps)
                owned = owned + copies
                print(f"{name}: {len(copies)} attack waves get a boat copy", file=sys.stderr)
        lists[i] = keys.node(script_list)
        teams += [keys.pairs(t) for t in owned]
    sides.teams = teams
    holder.lists = lists
    if len({dict_get(t, name_key) for t in teams}) != len(teams):
        raise ValueError("team names repeat after embedding")
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)
    mf.replace(Chunk("SidesList", chunk.version, serialize_sides(sides, mf.ids())))
    return serialize_map(mf)


def roundtrip(raw: bytes) -> bytes:
    """Parse every chunk this tool understands and serialize it again."""
    mf = parse_map(raw)
    names, ids = mf.names(), mf.ids()
    for chunk in list(mf.chunks):
        rc = Raw(chunk.name, chunk.version, chunk.data)
        if chunk.name == "PlayerScriptsList":
            data = body(parse_player_scripts(rc, names), ids)
        elif chunk.name == "ScriptsPlayers":
            data = serialize_scripts_players(parse_scripts_players(rc))
        elif chunk.name == "ScriptTeams":
            data = serialize_teams(parse_teams(chunk.data))
        elif chunk.name == "SidesList":
            data = serialize_sides(parse_sides(rc, names), ids)
        else:
            continue
        mf.replace(Chunk(chunk.name, chunk.version, data))
    return serialize_map(mf)


def parse_pair(text: str) -> Tuple[str, str]:
    old, sep, new = text.partition("=")
    if not sep or not old or not new:
        raise argparse.ArgumentTypeError(f"expected OLD=NEW, got '{text}'")
    return old, new


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="mode", required=True)
    for mode in ("scb", "map"):
        p = sub.add_parser(mode)
        p.add_argument("--in", dest="src", type=Path, required=True)
        p.add_argument("--out", type=Path, required=True)
        p.add_argument("--clone", type=parse_pair, required=True, metavar="SOURCE=TARGET")
        p.add_argument("--faction", required=True, help="PlayerTemplate name of the new side")
        p.add_argument("--rename", type=parse_pair, action="append", default=[], metavar="OLD=NEW")
    embed = sub.add_parser("embed", help="copy skirmish AI from an scb into a map, with drops and clones from a spec")
    embed.add_argument("--in", dest="src", type=Path, required=True)
    embed.add_argument("--out", type=Path, required=True)
    embed.add_argument("--scb", type=Path, required=True, help="retail Data/Scripts/SkirmishScripts.scb")
    embed.add_argument("--spec", type=Path, required=True, help="Drop/Clone spec, e.g. assets/mods/naval/skirmish_ai.txt")
    check = sub.add_parser("check", help="verify parse + serialize reproduces each file")
    check.add_argument("files", type=Path, nargs="+")
    args = ap.parse_args()

    if args.mode == "check":
        bad = 0
        for path in args.files:
            raw = path.read_bytes()
            ok = roundtrip(raw) == unwrap(raw)
            bad += not ok
            print(f"{'ok  ' if ok else 'FAIL'} {path}")
        return 1 if bad else 0

    if args.out.resolve() == args.src.resolve():
        ap.error("--out must differ from --in")
    if args.mode == "embed":
        drops, clones, modifies = parse_spec(args.spec.read_text())
        try:
            out = embed_skirmish_ai(args.src.read_bytes(), args.scb.read_bytes(), drops, clones, modifies)
        except ValueError as e:
            raise SystemExit(f"error: {e}")
        if roundtrip(out) != out:
            raise SystemExit("internal error: output does not re-parse to the same bytes")
        args.out.write_bytes(out)
        print(f"{args.out}: dropped {', '.join(drops) or 'nothing'}; cloned "
              + ", ".join(f"{c.source} -> {c.target}" for c in clones))
        return 0
    source, target = args.clone
    report = CloneReport()
    clone = clone_player if args.mode == "scb" else add_side_to_map
    try:
        out = clone(args.src.read_bytes(), source, target, args.faction, dict(args.rename), report)
    except ValueError as e:
        raise SystemExit(f"error: {e}")
    if roundtrip(out) != out:
        raise SystemExit("internal error: output does not re-parse to the same bytes")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(out)
    print(f"{args.out}: {source} -> {target} ({args.faction})")
    for line in report.lines():
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())

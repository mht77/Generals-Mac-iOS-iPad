# Naval generals and river maps

Goal: rivers on the L/XL maps, plus one new general per side (USA, China, GLA) that brings a navy and a mix of
existing units from other generals. Existing generals and factions stay untouched. The faction work ships as an
optional mod loaded with `-mod`, so retail data, replays and online play are unaffected.

## Phases and gates

1. **River maps.** Extend the map tooling to carve a flat river (bed at water level - 7, banks under the cliff
   slope limit of 9.8 per cell), add a water polygon, recompute cliff bits for touched cells, and place 3-4
   bridge pairs copied from retail layouts (Heartland Shield, Final Crusade, Flooded Plains). The course must keep
   base-radius clearance from all starts and supply sources. Output goes to new map names, e.g. "Death Valley L
   River", so the existing maps stay as they are.
   Gate: the map loads, ground units cross only on bridges, and the AI still reaches every base.
   Status: Twilight Flame L River installed and played once. Second pass after that test:
   - Harbors (`--harbor`): the four bases beside the W-E river (P1, P8, P4, P5) sit on plateaus whose banks are too
     steep for a shipyard. Each gets a 220-wide corridor from the plateau down a 3-4/cell ramp to a flat pad at
     water + 3 that meets the river; 250-760 legal shipyard placements per base, reachable from that base.
   - Bridge ends are raised to water + 38 (`--bridge-clearance`). Retail bridge models hang arches and piers below
     the deck: the Kandahar arch crown is 10.6 below the end height, the deck 4.4 above. The crown now clears a PT
     boat (top about water + 23); piers still stand in the water every 64 units, as on every retail bridge model.
   - Arms: tips taper to 40 % of the carve width over their last 300 units (`taper=`), the NW arm reaches about
     100 further before the corner ramp, the SE arm about 300 further after moving AI waypoint 43 (`--move`).
   - The map carries its own skirmish AI (`skirmish_ai.py embed`, spec `assets/mods/naval/skirmish_ai.txt`): the
     GLA Stealth General's AI side is dropped and the three naval generals' sides are added, 16 of 16 slots.

   ```bash
   cd scripts/tooling/maps
   python3 add_river.py --map-file "<Maps>/Twilight Flame L/Twilight Flame L.map" --name "Twilight Flame L River" \
    --course "0.0000,0.5190 0.0437,0.5131 0.0656,0.5087 0.0875,0.5029 0.1312,0.4883 0.1749,0.4738 0.2187,0.4650 0.2624,0.4606 0.3499,0.4723 0.3936,0.4592 0.4373,0.4300 0.4810,0.4155 0.5248,0.4242 0.5685,0.4402 0.6122,0.4665 0.6560,0.4781 0.6997,0.4708 0.7434,0.4621 0.7872,0.4592 0.8309,0.4650 0.8746,0.4796 0.9184,0.4956 0.9621,0.5000 1.0000,0.5029" \
    --course "0.3717,0.4810 0.4373,0.5394 0.4810,0.5569 0.5248,0.5510 0.5685,0.5321 0.6122,0.5029" \
    --course "0.2940,0.6783 0.3047,0.6676 0.3236,0.6487 0.3499,0.6195 0.3819,0.5831 0.4082,0.5539 0.4257,0.5394 half=60 ramp=110 max=150 taper=300" \
    --course "0.6880,0.3397 0.6735,0.3542 0.6560,0.3717 0.6268,0.4009 0.6006,0.4300 0.5802,0.4446 half=60 ramp=110 max=150 taper=300" \
    --bridge 0.2507,0.4606 --bridge 0.3499,0.4723 --bridge 0.6429,0.4767 --bridge 0.7478,0.4621 \
    --bridge 0.3644,0.6020 --bridge 0.6230,0.4040 \
    --harbor 0.0908,0.4191 --harbor 0.1129,0.5694 --harbor 0.9009,0.4148 --harbor 0.8856,0.5665 --harbor-half-width 110 --harbor-pad 260 --bridge-clearance 38 --move "Waypoint 43=0.7026,0.3673"
   python3 ../mods/skirmish_ai.py embed --in <out map> --out <map with AI> \
     --scb ~/GeneralsX/GeneralsZH/Data/Scripts/SkirmishScripts.scb --spec ../../../assets/mods/naval/skirmish_ai.txt
   ```
   Death Valley L River: two channels loop around the tech hospital in the central valley (island, four bridges
   on the retail AI crossings), four arms reach into the inner basins, and a channel runs from each end of the loop
   along the centre line to the map edge, split around each basin's repair bay (island, two bridges) and bridged
   once in each oil field. The centre-line bunkers and supply docks moved to the banks in mirrored pairs.

   ```bash
   python3 add_river.py --map-file "<Maps>/Death Valley L/Death Valley L.map" --name "Death Valley L River" \
    --course "0.400,0.500 0.430,0.518 0.465,0.535 0.506,0.540 0.545,0.535 0.580,0.518 0.610,0.500 half=60 ramp=40" \
    --course "0.400,0.500 0.430,0.482 0.465,0.465 0.506,0.460 0.545,0.465 0.580,0.482 0.610,0.500 half=60 ramp=40" \
    --course "0.365,0.405 0.365,0.435 0.375,0.465 0.390,0.488 0.405,0.500 half=60 ramp=60 max=150 taper=300" \
    --course "0.365,0.595 0.365,0.565 0.375,0.535 0.390,0.512 0.405,0.500 half=60 ramp=60 max=150 taper=300" \
    --course "0.645,0.405 0.645,0.435 0.635,0.465 0.620,0.488 0.605,0.500 half=60 ramp=60 max=150 taper=300" \
    --course "0.645,0.595 0.645,0.565 0.635,0.535 0.620,0.512 0.605,0.500 half=60 ramp=60 max=150 taper=300" \
    --bridge 0.470,0.535 --bridge 0.540,0.535 --bridge 0.470,0.465 --bridge 0.540,0.465 \
    --bridge-clearance 38 --bridge-search 1 \
    --move "Waypoint 65=0.4505,0.5610" --move "Waypoint 52=0.490,0.562" --move "Waypoint 50=0.5439,0.5645" \
    --move "Waypoint 42=0.543,0.562" --move "Waypoint 36=0.4671,0.4352" --move "Waypoint 24=0.4857,0.4903" \
    --move "Waypoint 14=0.5298,0.4914" --move "Waypoint 16=0.5330,0.4855" \
    --course "0.506,0.540 0.506,0.575 0.506,0.610 half=50 ramp=40" \
    --course "0.506,0.610 0.482,0.640 0.462,0.685 0.480,0.730 0.506,0.755 half=60 ramp=50" \
    --course "0.506,0.610 0.530,0.640 0.550,0.685 0.532,0.730 0.506,0.755 half=60 ramp=50" \
    --course "0.506,0.755 0.506,0.800 0.507,0.880 0.506,1.000 half=80 ramp=90" \
    --course "0.506,0.460 0.507,0.425 0.508,0.390 half=50 ramp=40" \
    --course "0.508,0.390 0.484,0.360 0.464,0.315 0.482,0.270 0.508,0.245 half=60 ramp=50" \
    --course "0.508,0.390 0.532,0.360 0.554,0.315 0.534,0.270 0.508,0.245 half=60 ramp=50" \
    --course "0.508,0.245 0.508,0.200 0.509,0.120 0.508,0.000 half=80 ramp=90" \
    --bridge 0.466,0.655 --bridge 0.546,0.655 --bridge 0.506,0.848 \
    --bridge 0.468,0.345 --bridge 0.550,0.345 --bridge 0.508,0.128 \
    --move "Player6 Garrison3=0.430,0.735" --move "Player7 Garrison3=0.582,0.735" \
    --move "Player3 Garrison3=0.432,0.262" --move "Player2 Garrison3=0.584,0.262" \
    --move "SupplyDock@0.485,0.811=0.455,0.808" --move "SupplyDock@0.522,0.811=0.557,0.808" \
    --move "SupplyDock@0.494,0.148=0.458,0.168" --move "SupplyDock@0.532,0.149=0.558,0.168"
   ```

   Then `skirmish_ai.py embed` as above.
2. **Mod skeleton and boat test.** `-mod <absolute path to a .big>` layers the archive over the game data.
   INI folders (Object, PlayerTemplate, CommandSet, CommandButton, ControlBarScheme, AIData, ...) load every file in
   them in sorted order, so the mod only adds `ZZ_*.ini` files; only SkirmishScripts.scb would need a full copy.
   New strings go into `Data\Patch.str`, the GeneralsX overlay searched for labels generals.csf lacks.
   Gate: a player-built boat leaves the shipyard and paths along the river.
   Status: sources in `assets/mods/naval/`, built by `scripts/tooling/mods/build_mod.py` into
   `GeneralsXNaval.big` in the user data folder. A headless start loads and parses every mod file. Content: USA
   Naval General (retail USA plus a renamed command center/dozer chain), a test shipyard using War Factory art that
   creates units 110 past its front edge, and a buildable PT boat. No skirmish AI scripts yet. Waiting on the
   in-game boat test.
3. **Shipyard placement.** The engine rejects water cells under a footprint and any footprint whose height range
   exceeds AllowedHeightVariationForBuilding (10), so nothing can stand on a sloped shore. New object field
   `BuildOnShore = Yes`: the footprint may overhang water and skips the flatness rule, but the centre must be on
   land and the DefaultProductionExitUpdate create and rally points in water. Retail objects never set it. (A new
   KindOf was tried first: 117 bits collides with another BitFlags size's `s_bitNameList` specialization.) Status: player placement done (BuildAssistant.cpp); AI placement still to do, so the AI build list has no shipyard.
   Art: `models/NVShipyard.txt` composes a boat shed (CBHangar1), a gantry crane and two wooden piers from retail
   meshes; boats are created in the slip between the piers (X 150).
4. **Naval units.** Status: USA has PT boat, amphibious transport (8 slots) and a battleship from the campaign
   model at Scale 0.7 (W3DModelDraw applies Scale twice, so it draws at 0.49, about 170 long; its superstructure
   clips through bridge decks), all with faster locomotors than retail
   (retail boats turn 30 degrees a second). Submarine stand-in and carrier still to do. Original list: PT boat, amphibious transport, a mobile battleship built from the campaign model (real armor,
   death FX, cost, balance), and a stealth-based submarine stand-in. The carrier stays a fixed, capturable map
   structure because its flight deck logic assumes it doesn't move.
5. **Three naval generals.** Status: USA, China and GLA naval generals exist. China: Gattling gunboat, amphibious
   transport, Inferno boat (tugboat hull, range 375). GLA: raider (junk, machine gun), transport, rocket boat (trawler). All
   three share the NVShipyard art. Icons for the shipyard and boats are rendered from their models (`icons.txt`,
   `render_icons.py`, a 2048 atlas described as 512 so icons carry 4x texels); the battleship keeps retail's. The command centers use copies of the Air Force, Tank and Toxin generals' models with an anchor emblem (`reskins.txt`). Captured reinforcement pads give the base faction's vehicle; for that the mod carries a full copy of retail `TechBuildings.ini`, regenerated from INIZH.big on every build, so it goes stale only if a game patch changes that file. Light vehicles plus two tanks: each has its own factory without artillery, heavy tanks or heavy support (USA: Humvee,
   Ambulance, Sentry Drone, with the battleship instead of tanks; China: Battlemaster, Gattling Tank, Troop Crawler,
   Listening Outpost; GLA: Scorpion, Marauder after its rank 1 promotion, Technical, Radar Van, Combat Bike, Battle
   Bus). The battleship gun reaches 450, above every retail artillery piece (Nuke Cannon and Tomahawk 350).
   The copied command centers and factories set `EquivalentTo` so retail prerequisites naming the originals accept
   them; rank 1 promotions and AI skill sets drop the sciences for units these factories cannot build. Original plan: PlayerTemplate, prefixed unit copies, command sets, sciences, upgrades, strings,
   control bar scheme. Each borrows units from the other generals of its side.
6. **AI.** Status: an AI player binds to a map side whose PlayerTemplate has its Side (Player::init), and that
   side gets scripts and teams from SkirmishScripts.scb by player name. Both lists hold at most 16 players
   (MAX_PLAYER_COUNT) and retail fills 14, so the shared scb cannot take three new generals. Instead each river map
   embeds its own copy (`skirmish_ai.py embed`): a map whose skirmish sides carry scripts never loads the scb. The
   river maps drop the GLA Stealth General's AI side (humans can still play it there; other maps are unchanged) and
   add SkirmishAmericaNavalGeneral, SkirmishChinaNavalGeneral and SkirmishGLANavalGeneral, cloned from the base
   faction with the command center and dozer/worker renamed. Their scripts swap the factory for the naval
   general's factory and every tank or artillery unit it lacks for a boat (China's Battlemaster and Gattling and
   GLA's Scorpion stay) (`skirmish_ai.txt` renames), and
   their build lists add the shipyard as an automatic entry. AIPlayer::buildStructureWithDozer searches outward from
   the build-list spot for the nearest shore site and facing (pathfinder cells pre-filter, then the full check).
   Retail's automatic build-list check looks at the wrong plan and so rarely builds automatic entries; it is kept
   for replay compatibility and corrected only for BuildOnShore buildings.
   Boats get teams of their own (`Boats`/`BoatScript` in the spec): boat-only teams hunt on creation, mixed teams
   hand their boat slots to a new "<team> Boats" team. Their objects set `HuntFromWater = Yes`, so AIHuntState only
   accepts victims (buildings included) with reachable water within weapon range.
   Random (GameLogic populateRandomSideAndColor) now reads the map's sides first and only picks generals the map has
   a skirmish player for, so the naval generals come up only on river maps and Stealth's AI never there. Retail
   maps list every retail general, so their picks are unchanged. Scripts.cpp's debug assert rejected a full 16-list buffer; fixed. Original plan: AIData.ini SideInfo and SkirmishBuildList per new general, plus a cloned `Skirmish<Side>` player in
   SkirmishScripts.scb with teams remapped to the new units. Naval teams follow river waypoint paths that the map
   tooling lays down in phase 1.
7. **Elite factions.** Status: in the mod, plain USA/China/GLA become Elite factions (`elite.ini`, PlayerTemplate overlay
   `ZZ_EliteFactions.ini`): the best unit, building and power of each kind across that side's generals, plus the side's
   shipyard and boats. Sides stay America/China/GLA. `EquivalentTo` takes several names so `Elite_` buildings satisfy
   every general's prerequisites. AI: `Modify` blocks in `skirmish_ai.txt` rename the plain AI's objects and add boat
   copies of some teams; `build_mod.py` packs the result as `Data\Scripts\SkirmishScripts.scb`, which the engine prefers
   over the loose retail file when `-mod` is set. River maps re-embedded with the same blocks. Not play-tested.

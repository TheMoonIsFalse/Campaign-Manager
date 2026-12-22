"""What each kind of campaign record holds. Forms, search, exports and backups
all read this table. Adding a field here also needs a migration in db.py."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    type: str = "long"          # text | long | date | choice | location | faction
    choices: tuple = ()


@dataclass(frozen=True)
class Kind:
    key: str
    table: str
    label: str
    plural: str
    fields: tuple
    order: str = "name COLLATE NOCASE"
    player_label: str = "What the players know"


def _f(name, label, type="long", *choices):
    return Field(name, label, type, choices)


KINDS = {k.key: k for k in [
    Kind("session", "sessions", "Session", "Sessions", (
        _f("date", "Date played", "date"),
        _f("prep", "Prep notes"), _f("opening_scene", "Opening scene"), _f("choices", "Likely player choices"),
        _f("secrets", "Secrets and reveals"), _f("fallbacks", "Fallbacks if things go sideways"),
        _f("recap", "DM recap"), _f("events", "Events"), _f("player_actions", "Player actions"),
        _f("discoveries", "Discoveries"), _f("consequences", "Consequences"),
        _f("hooks", "Unresolved hooks"), _f("next_prep", "Prep for next time"),
    ), "date IS NULL, date DESC, id DESC", "Player recap"),
    Kind("note", "notes", "Note", "Notes", (_f("body", "Text"),)),
    Kind("npc", "npcs", "NPC", "NPCs", (
        _f("role", "Role", "text"), _f("location_id", "Location", "location"),
        _f("faction_id", "Faction", "faction"), _f("attitude", "Attitude", "text"),
        _f("status", "Status", "choice", "Alive", "Dead", "Missing", "Unknown"),
        _f("last_seen", "Last seen", "text"), _f("description", "Description"), _f("secrets", "Secrets"),
    )),
    Kind("location", "locations", "Location", "Locations", (
        _f("region", "Region", "text"), _f("mood", "Mood", "text"), _f("description", "Description"),
        _f("threats", "Threats"), _f("open_hooks", "Open hooks"), _f("secrets", "Secrets"),
    )),
    Kind("faction", "factions", "Faction", "Factions", (
        _f("goals", "Goals"), _f("resources", "Resources"), _f("allies", "Allies"),
        _f("enemies", "Enemies"), _f("current_moves", "Current moves"), _f("secrets", "Secrets"),
    )),
    Kind("thread", "threads", "Plot hook", "Plot hooks", (
        _f("status", "Status", "choice", "Open", "Active", "On hold", "Resolved"),
        _f("last_update", "Last update", "text"), _f("description", "Description"),
        _f("next_beat", "Next possible beat"),
    )),
    Kind("threat", "threats", "Threat", "Threats", (
        _f("status", "Status", "choice", "Active", "Looming", "Defeated"),
        _f("description", "Description"), _f("goal", "Goal"), _f("next_move", "Next move"),
        _f("secrets", "Secrets"),
    )),
    Kind("item", "items", "Item", "Items", (
        _f("holder", "Who has it", "text"), _f("status", "Status", "text"),
        _f("description", "Description"), _f("secrets", "Secrets"),
    )),
    Kind("event", "timeline_events", "Timeline event", "Timeline", (
        _f("event_date", "In-game date", "text"), _f("sort_order", "Order on the timeline (number)", "number"),
        _f("description", "What happened"),
    ), "sort_order, id"),
    Kind("encounter", "encounters", "Encounter", "Encounters", (
        _f("objectives", "Objectives"), _f("terrain", "Terrain"), _f("monsters", "Monsters and mechanics"),
        _f("phases", "Phases"), _f("rewards", "Rewards"), _f("notes", "Notes"),
    )),
    Kind("handout", "handouts", "Handout", "Handouts", (
        _f("handout_type", "Type", "choice", "Letter", "Clue", "Rumor", "Other"),
        _f("notes", "DM notes"),
    ), player_label="Handout text (this is what players see)"),
]}

CAMPAIGN_FIELDS = (
    _f("status", "Status", "choice", "Active", "Planning", "On hold", "Finished"),
    _f("rules_system", "Rules system", "text"), _f("tone", "Tone", "text"),
    _f("party", "Active party"), _f("summary", "Summary"),
)
COMMON = ("name", "tags", "player_text", "player_visible", "source_note")

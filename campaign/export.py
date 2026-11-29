"""Media-free campaign export.

Port of the Anki-RWKV fork's `write_campaign_package` (rslib/src/import_export/
campaign.rs), written against stock Anki's Python API. The user's collection
is only read. Selected rows are copied into a fresh collection, so excluded
text cannot survive in sort caches, unused SQLite pages, or unrelated profile
or add-on configuration. This module imports nothing from aqt.

Fork-only parts have no equivalent in stock Anki and are skipped:
`populate_rwkv_history_reset` on cards and the deck flag
`rwkv_respect_subdeck_minimums` (stock Anki has no such flag; `other` is
cleared as in the fork).
"""

from __future__ import annotations

import json
import os
import re
from hashlib import sha1
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Set, Tuple
from uuid import uuid4

from anki.collection import Collection
from anki.deck_config_pb2 import DeckConfig
from anki.decks_pb2 import Deck
from anki.notetypes_pb2 import Notetype

from .sharing import Sharing, sharing_key

if TYPE_CHECKING:
    from anki.dbproxy import DBProxy

COLLECTION_ID = "donationCampaignCollectionId"
_UUID4 = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
# Rows copied per query, so a large collection is never held in memory at once.
BATCH_SIZE = 2000
# The only card data key with user-written content (v3 custom scheduling data).
CUSTOM_DATA_KEY = "cd"
# Rust's field_checksum(""): the first 4 bytes of sha1("") as a big-endian u32.
EMPTY_FIELD_CHECKSUM = int.from_bytes(sha1(b"").digest()[:4], "big")

# The cards of the selected home decks and note types.
_SELECTED_CARDS = """from cards c join notes n on n.id = c.nid
    where (case when c.odid != 0 then c.odid else c.did end)
        in (select value from json_each(?))
    and n.mid in (select value from json_each(?))"""
_CARD_COLUMNS = (
    "id, nid, did, ord, mod, usn, type, queue, due, ivl, factor, reps, lapses,"
    " left, odue, odid, flags, data"
)
_CARD_SELECT = ", ".join("c." + column.strip() for column in _CARD_COLUMNS.split(","))
_NOTE_COLUMNS = "id, guid, mid, mod, usn, tags, flds, sfld, csum, flags, data"
_REVLOG_COLUMNS = "id, cid, usn, ease, ivl, lastIvl, factor, time, type"


def collection_id(col: Collection) -> str:
    """The random donor ID, shared with the fork through the synced config."""
    value = col.get_config(COLLECTION_ID)
    if isinstance(value, str) and _UUID4.fullmatch(value):
        return value
    value = str(uuid4())
    col.set_config(COLLECTION_ID, value)
    return value


def _parse(message_type: Any, value: Sequence[int]) -> Any:
    # The database proxy passes blobs as JSON lists of byte values.
    return message_type.FromString(bytes(value))


def _blob(message: Any) -> List[int]:
    return list(message.SerializeToString())


def _ids(values: Any) -> str:
    return json.dumps(sorted(values))


def _placeholders(columns: str) -> str:
    return ", ".join("?" for _ in columns.split(","))


def preset_scheduling_other(other: bytes) -> bytes:
    """Keep only the scheduling flags read straight from a preset's `other` JSON.

    Ported as-is from the fork. Stock Anki keeps fork preset fields in `other`
    too; they are dropped here, as everything but these flags."""
    try:
        source = json.loads(other)
    except ValueError:
        return b""
    if not isinstance(source, dict):
        return b""
    kept: Dict[str, Any] = {
        key: source[key]
        for key in (
            "fsrs7IncludeSameDayOptimize",
            "fsrs7IncludeSameDayEvaluate",
            "fsrs7EnableSchedulingPenalties",
        )
        if isinstance(source.get(key), bool)
    }
    deck_options = source.get("jschoreels.deckoptions")
    if isinstance(deck_options, dict):
        options = {
            key: deck_options[key]
            for key in ("intraday_learning_mix", "intraday_learning_before_reviews")
            if isinstance(deck_options.get(key), (bool, int, float))
        }
        if options:
            kept["jschoreels.deckoptions"] = options
    if not kept:
        return b""
    return json.dumps(kept, separators=(",", ":")).encode()


def anonymize_decks(decks: List[List[Any]]) -> None:
    """Replace user-written deck text in [id, name, mtime, usn, common, kind] rows.

    Each name component becomes `Deck <id>` of the deck at that level, so the
    hierarchy survives without the names."""
    ids = {row[1]: row[0] for row in decks}
    for row in decks:
        prefix = ""
        components = []
        for level, component in enumerate(row[1].split("\x1f")):
            if level > 0:
                prefix += "\x1f"
            prefix += component
            if prefix in ids:
                components.append(f"Deck {ids[prefix]}")
            else:
                components.append(f"Deck {row[0]}-{level}")
        row[1] = "\x1f".join(components)
        common = _parse(Deck.Common, row[4])
        common.other = b""
        row[4] = _blob(common)
        kind = _parse(Deck.KindContainer, row[5])
        if kind.WhichOneof("kind") == "normal":
            kind.normal.description = ""
        elif kind.WhichOneof("kind") == "filtered":
            for term in kind.filtered.search_terms:
                term.search = ""
        row[5] = _blob(kind)


def _without_custom_data(data: str) -> str:
    """Remove card custom data and leave the rest of the card data as stored."""
    if not data:
        return data
    try:
        parsed = json.loads(data)
    except ValueError:
        # Anki reads invalid card data as empty.
        return "{}"
    if not isinstance(parsed, dict):
        return "{}"
    if CUSTOM_DATA_KEY not in parsed:
        return data
    del parsed[CUSTOM_DATA_KEY]
    return json.dumps(parsed, separators=(",", ":"))


def _field_key(field_row: Sequence[Any], config: Notetype.Field.Config) -> str:
    # Field and template ids appeared in Anki 23.10 and may be unset.
    field_id = config.id if config.HasField("id") else None
    return sharing_key(field_id, field_row[2])


class _CampaignCopy:
    def __init__(
        self,
        source: DBProxy,
        snapshot: DBProxy,
        choices: Sharing,
        deck_ids: Sequence[int],
    ) -> None:
        self.source = source
        self.snapshot = snapshot
        self.choices = {
            int(mid): choice for mid, choice in choices.items() if choice["include"]
        }
        self.args = (_ids(deck_ids), _ids(self.choices))
        # Per note type: (sort field index, whether each field is shared).
        self.fields_by_type: Dict[int, Tuple[int, List[bool]]] = {}

    def run(self) -> None:
        self.copy_notetypes()
        decks = self.gather_decks()
        anonymize_decks(decks)
        self.insert("decks", "id, name, mtime_secs, usn, common, kind", decks)
        self.copy_deck_configs(decks)
        self.copy_cards_notes_and_revlog()

    def insert(self, table: str, columns: str, rows: List[Sequence[Any]]) -> None:
        if rows:
            self.snapshot.executemany(
                f"insert or replace into {table} ({columns})"
                f" values ({_placeholders(columns)})",
                rows,
            )

    def copy_notetypes(self) -> None:
        mids = self.source.list(
            f"select distinct n.mid {_SELECTED_CARDS} order by n.mid", *self.args
        )
        for mid in mids:
            choice = self.choices[mid]
            (row,) = self.source.all(
                "select id, name, mtime_secs, usn, config from notetypes where id = ?",
                mid,
            )
            notetype = list(row)
            config = _parse(Notetype.Config, notetype[4])
            fields = [
                list(field)
                for field in self.source.all(
                    "select ntid, ord, name, config from fields"
                    " where ntid = ? order by ord",
                    mid,
                )
            ]
            shared = []
            for field in fields:
                field_config = _parse(Notetype.Field.Config, field[3])
                is_shared = _field_key(field, field_config) in choice["flds"]
                shared.append(is_shared)
                field_config.description = ""
                if not is_shared:
                    field_config.other = b""
                field[3] = _blob(field_config)
            self.fields_by_type[mid] = (config.sort_field_idx, shared)
            templates = [
                list(template)
                for template in self.source.all(
                    "select ntid, ord, name, mtime_secs, usn, config from templates"
                    " where ntid = ? order by ord",
                    mid,
                )
            ]
            has_template = False
            for template in templates:
                template_config = _parse(Notetype.Template.Config, template[5])
                template_id = (
                    template_config.id if template_config.HasField("id") else None
                )
                if sharing_key(template_id, template[2]) in choice["tmpls"]:
                    has_template = True
                else:
                    template[5] = _blob(Notetype.Template.Config())
            if not has_template:
                config.css = ""
                config.latex_pre = ""
                config.latex_post = ""
            config.other = b""
            notetype[4] = _blob(config)
            self.insert("notetypes", "id, name, mtime_secs, usn, config", [notetype])
            self.insert("fields", "ntid, ord, name, config", fields)
            self.insert(
                "templates", "ntid, ord, name, mtime_secs, usn, config", templates
            )

    def gather_decks(self) -> List[List[Any]]:
        """Current and original decks of the selected cards, and their parents."""
        deck_ids = self.source.list(
            f"select c.did {_SELECTED_CARDS}"
            f" union select c.odid {_SELECTED_CARDS} and c.odid != 0",
            *self.args,
            *self.args,
        )
        columns = "select id, name, mtime_secs, usn, common, kind from decks"
        decks = [
            list(row)
            for row in self.source.all(
                f"{columns} where id in (select value from json_each(?))",
                _ids(deck_ids),
            )
        ]
        names: Set[str] = {row[1] for row in decks}
        parents: List[List[Any]] = []

        def add_parents(name: str) -> None:
            if "\x1f" not in name:
                return
            parent_name = name.rsplit("\x1f", 1)[0]
            if parent_name in names:
                return
            names.add(parent_name)
            parent = self.source.first(f"{columns} where name = ?", parent_name)
            if parent is not None:
                parents.append(list(parent))
                add_parents(parent_name)

        for row in decks:
            add_parents(row[1])
        return decks + parents

    def copy_deck_configs(self, decks: List[List[Any]]) -> None:
        config_ids: List[int] = []
        for row in decks:
            kind = _parse(Deck.KindContainer, row[5])
            if kind.WhichOneof("kind") == "normal":
                if kind.normal.config_id not in config_ids:
                    config_ids.append(kind.normal.config_id)
        configs = []
        for config_id in config_ids:
            row = self.source.first(
                "select id, name, mtime_secs, usn, config from deck_config"
                " where id = ?",
                config_id,
            )
            if row is None:
                raise LookupError(f"Missing deck preset {config_id}")
            config = list(row)
            inner = _parse(DeckConfig.Config, config[4])
            config[1] = f"Preset {config[0]}"
            # Optimizer searches usually name decks or tags.
            if "param_search" in DeckConfig.Config.DESCRIPTOR.fields_by_name:
                inner.param_search = ""
            inner.other = preset_scheduling_other(inner.other)
            config[4] = _blob(inner)
            configs.append(config)
        self.insert("deck_config", "id, name, mtime_secs, usn, config", configs)

    def copy_cards_notes_and_revlog(self) -> None:
        copied_notes: Set[int] = set()
        last_card = -(2**63)
        while True:
            cards = [
                list(card)
                for card in self.source.all(
                    f"select {_CARD_SELECT} {_SELECTED_CARDS}"
                    " and c.id > ? order by c.id limit ?",
                    *self.args,
                    last_card,
                    BATCH_SIZE,
                )
            ]
            if not cards:
                return
            last_card = cards[-1][0]
            note_ids = {card[1] for card in cards} - copied_notes
            copied_notes.update(note_ids)
            self.copy_notes(note_ids)
            for card in cards:
                card[17] = _without_custom_data(card[17])
            self.insert("cards", _CARD_COLUMNS, cards)
            revlog = self.source.all(
                f"select {_REVLOG_COLUMNS} from revlog"
                " where cid in (select value from json_each(?))",
                _ids(card[0] for card in cards),
            )
            self.insert("revlog", _REVLOG_COLUMNS, revlog)

    def copy_notes(self, note_ids: Set[int]) -> None:
        if not note_ids:
            return
        notes = []
        for row in self.source.all(
            f"select {_NOTE_COLUMNS} from notes"
            " where id in (select value from json_each(?))",
            _ids(note_ids),
        ):
            note = list(row)
            sort_idx, shared = self.fields_by_type[note[2]]
            fields = note[6].split("\x1f")
            # Keep the stored sort field and checksum, and replace only the
            # cleared ones with those of an empty field.
            sort_field, checksum = note[7], note[8]
            for index, value in enumerate(fields):
                if not (index < len(shared) and shared[index]) and value:
                    fields[index] = ""
                    if index == 0:
                        checksum = EMPTY_FIELD_CHECKSUM
                    if index == sort_idx:
                        sort_field = ""
            note[5] = ""
            note[6] = "\x1f".join(fields)
            note[7], note[8] = sort_field, checksum
            # Anki writes note flags and data as 0 and "" (unused columns).
            note[9], note[10] = 0, ""
            notes.append(note)
        self.insert("notes", _NOTE_COLUMNS, notes)


def _prepare_snapshot(snapshot: Collection) -> None:
    db = snapshot.db
    assert db is not None
    # The snapshot is discarded if the export fails, so it needs no crash
    # safety. This is only a speed-up, so failures are ignored.
    for pragma in ("pragma journal_mode = memory", "pragma synchronous = off"):
        try:
            db.execute(pragma)
        except Exception:
            pass
    # A new collection starts with the stock note types. Only the selected
    # ones may be exported. The default deck and preset are required.
    for table in ("notetypes", "fields", "templates"):
        db.execute(f"delete from {table}")


def export_campaign(
    col: Collection,
    path: str,
    choices: Sharing,
    deck_ids: List[int],
    collection_id: str,
) -> None:
    """Write the selected part of `col` to a media-free .colpkg at `path`."""
    source = col.db
    assert source is not None
    creation_offset: Optional[int] = col.get_config("creationOffset", None)
    creation_stamp = source.scalar("select crt from col")
    with TemporaryDirectory(prefix="anki-campaign-") as directory:
        snapshot = Collection(os.path.join(directory, "collection.anki2"))
        try:
            _prepare_snapshot(snapshot)
            copy = _CampaignCopy(source, snapshot.db, choices, deck_ids)
            snapshot.db.transact(copy.run)
            snapshot.db.execute("update col set crt = ?", creation_stamp)
            if creation_offset is None:
                snapshot.remove_config("creationOffset")
            else:
                snapshot.set_config("creationOffset", creation_offset)
            snapshot.set_config(COLLECTION_ID, collection_id)
            snapshot.export_collection_package(path, include_media=False, legacy=False)
        finally:
            snapshot.close()

"""Campaign export and sharing choices against a real Anki collection.

Ports the export tests of the Anki-RWKV fork (rslib/src/import_export/
campaign.rs) and the sharing logic tests of qt/tests/test_donation_campaign.py.
Skipped when the anki package is not installed.

Run from the repository root: python -m unittest discover -s tests -v
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID
from zipfile import ZipFile

try:
    from anki._backend import RustBackend
    from anki.collection import Collection
    from anki.deck_config_pb2 import DeckConfig
    from anki.decks_pb2 import Deck
except ImportError:
    raise unittest.SkipTest("anki is not installed")

from campaign import export
from campaign.export import (
    COLLECTION_ID,
    EMPTY_FIELD_CHECKSUM,
    collection_id,
    existing_collection_id,
    export_campaign,
)
from campaign.sharing import (
    LAST_REVIEW,
    SHARED_DECKS,
    SHARING,
    current_choices,
    current_deck_ids,
    describe_sharing,
    review_counts,
    save_sharing,
    set_included,
    sharing_key,
    unconfigured_notetypes,
)


# The preset optimizer search: weight_search in Anki 23.12 to 24.06,
# param_search from 24.11, none in 23.10.
SEARCH_FIELDS = [
    name
    for name in ("weight_search", "param_search")
    if name in DeckConfig.Config.DESCRIPTOR.fields_by_name
]


def _decompress(data):
    """The zstd-compressed collection, or None without a zstd module."""
    try:
        import zstandard
    except ImportError:
        try:
            from compression import zstd
        except ImportError:
            return None
        return zstd.decompress(data)
    with zstandard.ZstdDecompressor().stream_reader(data) as reader:
        return reader.read()


def key(item):
    return sharing_key(item.get("id"), item["name"])


def blob(value):
    return bytes(value)


def varint(value):
    out = bytearray()
    while True:
        byte, value = value & 0x7F, value >> 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def unknown_field(marker):
    """A length-delimited protobuf field no Anki message defines (number 999)."""
    data = marker.encode()
    return varint(999 << 3 | 2) + varint(len(data)) + data


class CampaignExportCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="campaign-test-")
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.source = Collection(str(self.tmp / "source.anki2"))
        self.copies = []

    def tearDown(self):
        for col in [self.source, *self.copies]:
            col.close()

    def export(self, choices, deck_ids):
        package = self.tmp / f"campaign-{len(self.copies)}.colpkg"
        export_campaign(self.source, str(package), choices, deck_ids, "test-donor")
        return package

    def open_copy(self, package):
        """Check the private markers are absent, then open the exported copy."""
        folder = Path(tempfile.mkdtemp(dir=self.tmp))
        with ZipFile(package) as archive:
            names = archive.namelist()
            compressed = archive.read("collection.anki21b")
        # No media files travel with the collection.
        self.assertFalse(any(name.isdigit() for name in names))
        raw = _decompress(compressed)
        RustBackend().import_collection_package(
            col_path=str(folder / "copy.anki2"),
            backup_path=str(package),
            media_folder=str(folder / "media"),
            media_db=str(folder / "media.db"),
        )
        if raw is None:
            # Without zstd, check the file Anki imported instead.
            raw = (folder / "copy.anki2").read_bytes()
        copy = Collection(str(folder / "copy.anki2"))
        self.copies.append(copy)
        return copy, raw

    def assert_absent(self, raw, markers):
        for marker in markers:
            self.assertFalse(marker.encode() in raw, marker)

    def card_row(self, col, cid):
        return col.db.first("select * from cards where id = ?", cid)

    def note_row(self, col, nid):
        return col.db.first("select * from notes where id = ?", nid)

    def test_writes_only_selected_content_and_preserves_review_history(self):
        col = self.source
        nt = col.models.by_name("Basic")
        nt["tmpls"][0]["qfmt"] = "private-layout-8672 {{Front}}"
        nt["tmpls"][0]["bafmt"] = "private-browser-8672"
        nt["css"] = "/* private-style-8672 */"
        # The kept field is the sort field, the cleared one feeds the checksum.
        nt["sortf"] = 1
        col.models.update_dict(nt)
        nt = col.models.get(nt["id"])
        note = col.new_note(nt)
        note.fields = ["private-sort-field-8672", "shared definition"]
        col.add_note(note, 1)
        (cid,) = note.card_ids()
        col.db.execute(
            "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
            " values (123456, ?, 0, 3, 0, 0, 0, 0, 0)",
            cid,
        )
        source_card = self.card_row(col, cid)
        source_note = self.note_row(col, note.id)
        source_templates = col.db.all(
            "select * from templates where ntid = ?", nt["id"]
        )

        package = self.export(
            {
                str(nt["id"]): {
                    "include": True,
                    "flds": [key(nt["flds"][1])],
                    "tmpls": [],
                }
            },
            [1],
        )
        copy, raw = self.open_copy(package)
        self.assert_absent(
            raw,
            [
                "private-sort-field-8672",
                "private-layout-8672",
                "private-browser-8672",
                "private-style-8672",
            ],
        )
        copied = copy.db.first(
            "select flds, sfld, csum from notes where id = ?", note.id
        )
        self.assertEqual(copied[0], "\x1fshared definition")
        self.assertEqual(copied[1], "shared definition")
        self.assertEqual(copied[2], EMPTY_FIELD_CHECKSUM)
        self.assertEqual(EMPTY_FIELD_CHECKSUM, int("da39a3ee", 16))
        self.assertEqual(copy.db.all("select * from cards"), [source_card])
        self.assertEqual(
            copy.db.all("select * from revlog"),
            col.db.all("select * from revlog where cid = ?", cid),
        )
        # Only the selected note type travels, without the stock ones.
        self.assertEqual(copy.db.list("select id from notetypes"), [nt["id"]])
        self.assertEqual(copy.get_config(COLLECTION_ID), "test-donor")
        self.assertEqual(
            copy.db.scalar("select crt from col"), col.db.scalar("select crt from col")
        )
        self.assertEqual(
            copy.get_config("creationOffset", None),
            col.get_config("creationOffset", None),
        )
        # The source collection is unchanged.
        self.assertEqual(self.note_row(col, note.id), source_note)
        self.assertEqual(
            col.db.all("select * from templates where ntid = ?", nt["id"]),
            source_templates,
        )

    def test_strips_user_text_but_keeps_deck_structure_and_presets(self):
        col = self.source
        nt = col.models.by_name("Basic")
        nt["flds"][1]["description"] = "private-description-8672"
        # Unknown keys are kept in the protobuf `other` member.
        nt["flds"][0]["addonPath"] = "/private-fieldother-8672"
        nt["tmpls"][0]["addonPath"] = "/private-tmplother-8672"
        nt["addonPath"] = "/private-ntother-8672"
        col.models.update_dict(nt)
        nt = col.models.get(nt["id"])
        models = col.models
        excluded = models.new("private-notetype-8672")
        models.add_field(excluded, models.new_field("private-fieldname-8672"))
        models.add_field(excluded, models.new_field("Back"))
        template = models.new_template("private-template-8672")
        template["qfmt"] = "{{private-fieldname-8672}}"
        template["afmt"] = "{{Back}}"
        models.add_template(excluded, template)
        models.add_dict(excluded)

        preset_id = col.decks.add_config_returning_id("private-preset-8672")
        row = col.db.first("select config from deck_config where id = ?", preset_id)
        inner = DeckConfig.Config.FromString(blob(row[0]))
        inner.desired_retention = 0.83
        inner.new_per_day = 7
        for name in SEARCH_FIELDS:
            setattr(inner, name, "private-paramsearch-8672")
        inner.other = json.dumps(
            {
                "jschoreels.deckoptions": {"intraday_learning_mix": 1},
                "fsrsEvaluationSearch": "private-evalsearch-8672",
            }
        ).encode()
        col.db.execute(
            "update deck_config set config = ? where id = ?",
            list(inner.SerializeToString()),
            preset_id,
        )
        child = col.decks.id("private-parent-8672::private-child-8672")
        child_deck = col.decks.get(child)
        child_deck["conf"] = preset_id
        child_deck["desc"] = "private-deckdesc-8672"
        col.decks.save(child_deck)
        parent = col.decks.id("private-parent-8672")
        filtered_config = col.sched.get_or_create_filtered_deck(deck_id=0).config
        filtered_config.search_terms[0].search = "private-search-8672"
        filtered = 1_700_000_000_000
        col.db.execute(
            "insert into decks (id, name, mtime_secs, usn, common, kind)"
            " values (?, 'private-filtered-8672', 0, 0, ?, ?)",
            filtered,
            list(Deck.Common().SerializeToString()),
            list(Deck.KindContainer(filtered=filtered_config).SerializeToString()),
        )

        note = col.new_note(nt)
        note.fields = ["front", "back"]
        note.tags = ["private-tag-8672"]
        col.add_note(note, child)
        (cid,) = note.card_ids()

        def mark(table, column, where, key, marker):
            """Append a protobuf field no Anki message defines to a stored blob."""
            value = blob(
                col.db.scalar(f"select {column} from {table} where {where}", key)
            )
            col.db.execute(
                f"update {table} set {column} = ? where {where}",
                list(value + unknown_field(marker)),
                key,
            )

        mark("decks", "common", "id = ?", child, "private-common-8672")
        mark("decks", "kind", "id = ?", child, "private-kind-8672")
        mark("notetypes", "config", "id = ?", nt["id"], "private-ntconfig-8672")
        field = "ntid = ? and ord = 1"
        mark("fields", "config", field, nt["id"], "private-fieldconfig-8672")
        template = "ntid = ? and ord = 0"
        mark("templates", "config", template, nt["id"], "private-tmplconfig-8672")
        mark("deck_config", "config", "id = ?", preset_id, "private-unknown-8672")
        data = json.loads(col.db.scalar("select data from cards where id = ?", cid))
        kept = dict(data)
        data["cd"] = json.dumps({"x": "private-custom-8672"})
        data["private-key-8672"] = "private-value-8672"
        col.db.execute(
            "update cards set did = ?, odid = ?, data = ? where id = ?",
            filtered,
            child,
            json.dumps(data),
            cid,
        )
        source_card = list(self.card_row(col, cid))
        source_note = self.note_row(col, note.id)

        package = self.export(
            {
                str(nt["id"]): {
                    "include": True,
                    "flds": [key(field) for field in nt["flds"]],
                    # Selected, so its config is copied rather than reset.
                    "tmpls": [key(template) for template in nt["tmpls"]],
                }
            },
            [child],
        )
        copy, raw = self.open_copy(package)
        self.assert_absent(
            raw,
            [
                "private-common-8672",
                "private-kind-8672",
                "private-ntconfig-8672",
                "private-fieldconfig-8672",
                "private-tmplconfig-8672",
                "private-fieldother-8672",
                "private-tmplother-8672",
                "private-ntother-8672",
                "private-unknown-8672",
                "private-key-8672",
                "private-value-8672",
                "private-description-8672",
                "private-notetype-8672",
                "private-fieldname-8672",
                "private-template-8672",
                "private-preset-8672",
                "private-paramsearch-8672",
                "private-evalsearch-8672",
                "private-parent-8672",
                "private-child-8672",
                "private-deckdesc-8672",
                "private-filtered-8672",
                "private-search-8672",
                "private-tag-8672",
                "private-custom-8672",
            ],
        )

        copied_child = copy.decks.get(child)
        self.assertEqual(copy.decks.name(child), f"Deck {parent}::Deck {child}")
        self.assertEqual(copied_child["conf"], preset_id)
        self.assertEqual(copied_child["desc"], "")
        self.assertEqual(
            sorted(copy.db.list("select id from decks")),
            sorted([1, parent, child, filtered]),
        )
        kind = Deck.KindContainer.FromString(
            blob(copy.db.scalar("select kind from decks where id = ?", filtered))
        )
        terms = kind.filtered.search_terms
        self.assertEqual(len(terms), 2)
        self.assertEqual(terms[0].limit, 100)
        self.assertTrue(all(not term.search for term in terms))

        copied_preset = copy.db.first(
            "select name, config from deck_config where id = ?", preset_id
        )
        self.assertEqual(copied_preset[0], f"Preset {preset_id}")
        copied_inner = DeckConfig.Config.FromString(blob(copied_preset[1]))
        self.assertEqual(copied_inner.other, b"")
        expected = DeckConfig.Config()
        expected.CopyFrom(inner)
        for name in SEARCH_FIELDS:
            setattr(expected, name, "")
        expected.other = b""
        self.assertEqual(copied_inner, expected)

        self.assertEqual(copy.db.list("select id from notetypes"), [nt["id"]])
        copied_nt = copy.models.get(nt["id"])
        self.assertEqual(copied_nt["name"], nt["name"])
        self.assertEqual(copied_nt["flds"][1]["name"], nt["flds"][1]["name"])
        self.assertEqual(copied_nt["flds"][1]["description"], "")
        self.assertEqual(copied_nt["tmpls"][0]["qfmt"], nt["tmpls"][0]["qfmt"])
        copied_note = copy.get_note(note.id)
        self.assertEqual(copied_note.tags, [])
        self.assertEqual(copied_note.fields, ["front", "back"])
        stored = self.note_row(col, note.id)
        copied_row = self.note_row(copy, note.id)
        self.assertEqual(copied_row[7:9], stored[7:9])
        # Only the custom data and unknown keys leave the card.
        source_card[17] = json.dumps(kept, separators=(",", ":"))
        self.assertEqual(list(self.card_row(copy, cid)), source_card)
        self.assertEqual(self.note_row(col, note.id), source_note)

    def test_card_data_keeps_only_stock_keys(self):
        self.assertEqual(
            export._card_data('{"pos":3,"s":1.5,"cd":"{}"}'), '{"pos":3,"s":1.5}'
        )
        self.assertEqual(
            export._card_data('{"pos": 3, "lrt": 12}'), '{"pos":3,"lrt":12}'
        )
        for invalid in ("", "not json", "[1]", "3"):
            self.assertEqual(export._card_data(invalid), "{}")
        # Values of another type than Anki reads are dropped.
        self.assertEqual(
            export._card_data(
                '{"s":"private","d":{"x":1},"pos":true,"lrt":1.5,"dr":0.9,"decay":1}'
            ),
            '{"dr":0.9,"decay":1}',
        )

    def test_excluded_fields_clear_stale_sort_field_and_checksum(self):
        col = self.source
        nt = col.models.by_name("Basic")
        note = col.new_note(nt)
        note.fields = ["", "back"]
        col.add_note(note, 1)
        # A cache left from older text of an empty field.
        col.db.execute(
            "update notes set sfld = 'private-sortcache-8672', csum = 1 where id = ?",
            note.id,
        )
        choices = {str(nt["id"]): {"include": True, "flds": [], "tmpls": []}}
        copy, raw = self.open_copy(self.export(choices, [1]))
        self.assert_absent(raw, ["private-sortcache-8672"])
        self.assertEqual(
            copy.db.first("select flds, sfld, csum from notes"),
            ["\x1f", "", EMPTY_FIELD_CHECKSUM],
        )

    def test_replaces_user_supplied_guid(self):
        col = self.source
        nt = col.models.by_name("Basic")
        note = col.new_note(nt)
        note.fields = ["front", "back"]
        # The CSV importer keeps a GUID column as given.
        note.guid = "private-guid-8672@example.com"
        col.add_note(note, 1)
        self.assertEqual(col.get_note(note.id).guid, note.guid)
        choices = {str(nt["id"]): {"include": True, "flds": [], "tmpls": []}}
        copy, raw = self.open_copy(self.export(choices, [1]))
        self.assert_absent(raw, ["private-guid-8672"])
        self.assertEqual(copy.get_note(note.id).guid, str(note.id))

    def test_recomputes_stale_sort_field_and_checksum_of_shared_fields(self):
        col = self.source
        nt = col.models.by_name("Basic")
        note = col.new_note(nt)
        note.fields = [
            '<b>shared</b> front <img src="front-8672.jpg">',
            "private-back-8672",
        ]
        col.add_note(note, 1)
        # What Anki computes from the shared sort field, Front.
        expected = col.db.first("select sfld, csum from notes where id = ?", note.id)
        self.assertEqual(expected[0], "shared front  front-8672.jpg ")
        # A stale cache holding the excluded Back text.
        col.db.execute(
            "update notes set sfld = 'private-back-8672', csum = 1 where id = ?",
            note.id,
        )
        choices = {
            str(nt["id"]): {"include": True, "flds": [key(nt["flds"][0])], "tmpls": []}
        }
        copy, raw = self.open_copy(self.export(choices, [1]))
        self.assert_absent(raw, ["private-back-8672"])
        self.assertEqual(
            copy.db.first("select flds, sfld, csum from notes"),
            [note.fields[0] + "\x1f", *expected],
        )

    def test_card_data_with_duplicate_keys_drops_earlier_values(self):
        col = self.source
        note = col.new_note(col.models.by_name("Basic"))
        note.fields = ["front", "back"]
        col.add_note(note, 1)
        (cid,) = note.card_ids()
        col.db.execute(
            "update cards set data = ? where id = ?",
            '{"s":"private-dupkey-8672","s":2}',
            cid,
        )
        choices = current_choices(col.models.all(), None)
        copy, raw = self.open_copy(self.export(choices, [1]))
        self.assert_absent(raw, ["private-dupkey-8672"])
        self.assertEqual(
            copy.db.scalar("select data from cards where id = ?", cid), '{"s":2}'
        )

    def test_export_matches_deck_and_type_review_counts(self):
        col = self.source
        child = col.decks.id("Default::Private")
        second = col.decks.id("Second")

        def reviewed_cards(deck, model, front):
            note = col.new_note(col.models.by_name(model))
            note.fields = [front, "back"]
            col.add_note(note, deck)
            for card in note.cards():
                card.start_timer()
                col.sched.answerCard(card, 3)
            return note.card_ids()

        (basic,) = reviewed_cards(1, "Basic", "included")
        forward, reverse = reviewed_cards(
            second, "Basic (and reversed card)", "split siblings"
        )
        col.set_deck([reverse], child)
        reviewed_cards(child, "Basic", "excluded deck")
        reviewed_cards(1, "Basic (type in the answer)", "excluded type")
        basic_card = col.get_card(basic)
        basic_card.start_timer()
        col.sched.answerCard(basic_card, 3)
        # A scheduling-only entry travels with the history but is not counted.
        col.sched.set_due_date([basic], "5")

        groups = review_counts(col)

        def count(decks, types):
            return sum(n for deck, mid, n in groups if deck in decks and mid in types)

        all_decks = {deck.id for deck in col.decks.all_names_and_ids()}
        all_types = {model["id"] for model in col.models.all()}
        typed = col.models.by_name("Basic (type in the answer)")["id"]
        self.assertEqual(count(all_decks, all_types), 6)
        self.assertEqual(count(all_decks - {child}, all_types), 4)
        self.assertEqual(count(all_decks - {child}, all_types - {typed}), 3)

        # The export holds exactly the counted cards, with their whole history.
        choices = current_choices(col.models.all(), None)
        choices[str(typed)]["include"] = False
        # One row per page, so each page starts after the previous one.
        with patch.object(export, "BATCH_SIZE", 1):
            package = self.export(choices, sorted(all_decks - {child}))
        copy, _ = self.open_copy(package)
        self.assertEqual(set(copy.find_cards("")), {basic, forward})
        self.assertEqual(
            sorted(copy.db.list("select cid from revlog")),
            sorted([basic, basic, basic, forward]),
        )


class CollectionIdTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="campaign-id-")
        self.addCleanup(directory.cleanup)
        self.tmp = directory.name
        self.col = Collection(os.path.join(self.tmp, "collection.anki2"))

    def tearDown(self):
        self.col.close()

    def test_creates_keeps_and_replaces_ids(self):
        value = collection_id(self.col)
        self.assertEqual(UUID(value).version, 4)
        self.assertEqual(self.col.get_config(COLLECTION_ID), value)
        self.assertEqual(collection_id(self.col), value)
        synced = "f8098c7e-e2cd-461d-a57f-a9155a404e4d"
        self.col.set_config(COLLECTION_ID, synced)
        self.assertEqual(collection_id(self.col), synced)
        for invalid in (
            "test-donor",
            synced.upper(),
            # A version 1 UUID.
            "f8098c7e-e2cd-161d-a57f-a9155a404e4d",
            42,
            None,
        ):
            self.col.set_config(COLLECTION_ID, invalid)
            value = collection_id(self.col)
            self.assertEqual(UUID(value).version, 4)
            self.assertEqual(self.col.get_config(COLLECTION_ID), value)

    def test_existing_id_is_only_read(self):
        self.assertIsNone(existing_collection_id(self.col))
        self.assertIsNone(self.col.get_config(COLLECTION_ID, None))
        for invalid in ("test-donor", 42, None):
            self.col.set_config(COLLECTION_ID, invalid)
            self.assertIsNone(existing_collection_id(self.col))
            self.assertEqual(self.col.get_config(COLLECTION_ID), invalid)
        valid = "f8098c7e-e2cd-461d-a57f-a9155a404e4d"
        self.col.set_config(COLLECTION_ID, valid)
        self.assertEqual(existing_collection_id(self.col), valid)


class SharingChoiceTests(unittest.TestCase):
    def test_saved_note_types_without_include_stay_included(self):
        model = {
            "id": 7,
            "flds": [{"id": 1, "name": "Front"}, {"id": 2, "name": "Back"}],
            "tmpls": [{"id": 3, "name": "Card 1"}],
        }
        saved = {"7": {"flds": ["id:1:Front"], "tmpls": []}}
        self.assertEqual(
            current_choices([model], saved),
            {"7": {"include": True, "flds": ["id:1:Front"], "tmpls": []}},
        )
        self.assertIs(current_choices([model], {})["7"]["include"], False)
        self.assertEqual(
            current_choices([model], None)["7"],
            {
                "include": True,
                "flds": ["id:1:Front", "id:2:Back"],
                "tmpls": ["id:3:Card 1"],
            },
        )

    def test_new_fields_start_unchecked_and_keys_without_ids_use_names(self):
        model = {
            "id": 7,
            "flds": [{"id": None, "name": "Front"}, {"id": 2, "name": "Later"}],
            "tmpls": [{"name": "Card 1"}],
        }
        saved = {"7": {"include": False, "flds": ["name:Front"], "tmpls": []}}
        self.assertEqual(
            current_choices([model], saved),
            {"7": {"include": False, "flds": ["name:Front"], "tmpls": []}},
        )
        self.assertEqual(current_choices([model], None)["7"]["tmpls"], ["name:Card 1"])

    def test_history_only_choice_survives_toggling_and_reloading(self):
        model = {
            "id": 7,
            "flds": [{"id": 1, "name": "Front"}],
            "tmpls": [{"id": 3, "name": "Card 1"}],
        }
        new = {"id": 8, "flds": [{"id": 4, "name": "Text"}], "tmpls": []}
        saved = {"7": {"include": True, "flds": [], "tmpls": []}}
        choices = current_choices([model, new], saved)
        self.assertEqual(choices["7"], saved["7"])
        unconfigured = unconfigured_notetypes([model, new], saved)
        self.assertEqual(unconfigured, {"8"})
        for include in (False, True):
            set_included(model, choices["7"], include, unconfigured)
        self.assertEqual(choices["7"], saved["7"])
        # A new type gets everything when first included, and keeps an
        # emptied choice after that.
        set_included(new, choices["8"], True, unconfigured)
        self.assertEqual(choices["8"]["flds"], ["id:4:Text"])
        choices["8"]["flds"] = []
        for include in (False, True):
            set_included(new, choices["8"], include, unconfigured)
        self.assertEqual(choices["8"], {"include": True, "flds": [], "tmpls": []})

    def test_changed_selection_resets_the_upload_checkpoint(self):
        model = {"id": 7, "flds": [{"id": 1, "name": "Front"}], "tmpls": []}
        decks = [SimpleNamespace(id=1), SimpleNamespace(id=5)]
        profile = {LAST_REVIEW: 99, SHARED_DECKS: [1]}
        choices = current_choices([model], None)
        save_sharing(profile, [model], decks, choices, {1})
        self.assertEqual(profile[LAST_REVIEW], 99)
        self.assertEqual(profile[SHARING], choices)
        # A deck with older reviews leaves the newest review ID unchanged.
        save_sharing(profile, [model], decks, choices, {1, 5})
        self.assertNotIn(LAST_REVIEW, profile)
        self.assertEqual(profile[SHARED_DECKS], [1, 5])
        profile[LAST_REVIEW] = 99
        save_sharing(
            profile, [model], decks, {"7": {**choices["7"], "flds": []}}, {1, 5}
        )
        self.assertNotIn(LAST_REVIEW, profile)

    def test_current_deck_ids(self):
        decks = [SimpleNamespace(id=1), SimpleNamespace(id=5)]
        self.assertEqual(current_deck_ids(decks, None), {1, 5})
        self.assertEqual(current_deck_ids(decks, [5, 9]), {5})
        self.assertEqual(current_deck_ids(decks, []), set())


class DescribeSharingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="campaign-describe-")
        self.addCleanup(directory.cleanup)
        self.tmp = directory.name
        self.col = Collection(os.path.join(self.tmp, "collection.anki2"))

    def tearDown(self):
        self.col.close()

    @staticmethod
    def t(key, **kwargs):
        return f"{key}{sorted(kwargs.items())}"

    def describe(self, profile):
        return describe_sharing(self.col, profile, self.t)

    def test_summaries(self):
        models = self.col.models.all()
        decks = self.t("campaign-deck-count", selected=1, total=1) + " "
        self.assertEqual(
            self.describe({}),
            decks + self.t("campaign-sharing-all-other", notetype_count=len(models)),
        )
        self.assertEqual(self.describe({SHARING: {}}), self.t("campaign-sharing-empty"))
        # Fields of excluded note types do not count.
        choices = current_choices(models, None)
        basic = self.col.models.by_name("Basic")
        choices[str(basic["id"])]["flds"] = choices[str(basic["id"])]["flds"][:1]
        cloze = self.col.models.by_name("Cloze")
        choices[str(cloze["id"])]["include"] = False
        included = [m for m in models if m["id"] != cloze["id"]]
        self.assertEqual(
            self.describe({SHARING: choices}),
            decks
            + self.t(
                "campaign-sharing-some-other",
                selected=sum(len(m["flds"]) for m in included) - 1,
                total=sum(len(m["flds"]) for m in included),
                included_count=len(included),
                notetype_count=len(models),
            ),
        )


if __name__ == "__main__":
    unittest.main()

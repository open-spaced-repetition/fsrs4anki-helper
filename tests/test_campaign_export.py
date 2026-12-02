"""Campaign export and sharing choices against a real Anki collection.

The export is Anki's research dataset, filtered by the donor's selection. The
sharing logic tests are adapted from the Anki-RWKV fork's
qt/tests/test_donation_campaign.py. Skipped when the anki package is not
installed.

Run from the repository root: python -m unittest discover -s tests -v
"""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

try:
    from anki.collection import Collection
    from anki.decks_pb2 import Deck
    from anki.stats_pb2 import Dataset
except ImportError:
    raise unittest.SkipTest("anki is not installed")

from campaign.export import (
    COLLECTION_ID,
    collection_id,
    existing_collection_id,
    export_campaign,
)
from campaign.sharing import (
    LAST_REVIEW,
    SHARED_DECKS,
    SHARING,
    current_deck_ids,
    describe_sharing,
    included_notetypes,
    review_counts,
    save_sharing,
)


class CampaignExportCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="campaign-test-")
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.source = Collection(str(self.tmp / "source.anki2"))
        self.exports = 0

    def tearDown(self):
        self.source.close()

    def export(self, notetype_ids, deck_ids):
        """The exported Dataset and its bytes, each export in its own folder."""
        self.exports += 1
        folder = self.tmp / f"export-{self.exports}"
        folder.mkdir()
        path = folder / "campaign.revlog"
        export_campaign(self.source, str(path), notetype_ids, deck_ids)
        # Only the filtered file is left.
        self.assertEqual(os.listdir(folder), ["campaign.revlog"])
        raw = path.read_bytes()
        return Dataset.FromString(raw), raw

    def full_dataset(self):
        """Anki's unfiltered research export of the source collection."""
        path = self.tmp / "full.revlog"
        self.source.export_dataset_for_research(str(path))
        return Dataset.FromString(path.read_bytes())

    def add_reviewed(self, model, deck, fields=None, answers=1):
        col = self.source
        notetype = col.models.by_name(model)
        note = col.new_note(notetype)
        note.fields = fields or [f"field {index}" for index in range(len(note.fields))]
        col.add_note(note, deck)
        for _ in range(answers):
            for card in note.cards():
                card.start_timer()
                col.sched.answerCard(card, 3)
        return note

    def test_keeps_only_selected_cards_with_their_history_and_decks(self):
        col = self.source
        basic = col.models.by_name("Basic")["id"]
        parent = col.decks.id("Parent")
        child = col.decks.id("Parent::Child")
        grandchild = col.decks.id("Parent::Child::Grandchild")
        sibling = col.decks.id("Parent::Sibling")
        other = col.decks.id("Other")

        (kept,) = self.add_reviewed("Basic", grandchild, answers=2).card_ids()
        (in_child,) = self.add_reviewed("Basic", child).card_ids()
        (in_sibling,) = self.add_reviewed("Basic", sibling).card_ids()
        (in_other,) = self.add_reviewed("Basic", other).card_ids()
        (other_type,) = self.add_reviewed(
            "Basic (type in the answer)", grandchild
        ).card_ids()
        (filtered_card,) = self.add_reviewed("Basic", grandchild).card_ids()
        deleted_note = self.add_reviewed("Basic", grandchild)
        (deleted,) = deleted_note.card_ids()
        col.remove_notes([deleted_note.id])

        # A card studied in a filtered deck counts under its home deck.
        filtered_config = col.sched.get_or_create_filtered_deck(deck_id=0).config
        filtered = 1_700_000_000_000
        col.db.execute(
            "insert into decks (id, name, mtime_secs, usn, common, kind)"
            " values (?, 'Filtered', 0, 0, ?, ?)",
            filtered,
            list(Deck.Common().SerializeToString()),
            list(Deck.KindContainer(filtered=filtered_config).SerializeToString()),
        )
        col.db.execute(
            "update cards set did = ?, odid = ? where id = ?",
            filtered,
            grandchild,
            filtered_card,
        )

        full = self.full_dataset()
        # The unfiltered export holds everything, including the history of
        # the deleted card.
        self.assertIn(deleted, {entry.cid for entry in full.revlogs})
        self.assertTrue(
            {in_sibling, in_other, other_type} <= {card.id for card in full.cards}
        )

        dataset, _ = self.export({basic}, [child, grandchild])
        selected = {kept, in_child, filtered_card}
        self.assertEqual(
            list(dataset.cards), [card for card in full.cards if card.id in selected]
        )
        self.assertEqual(
            list(dataset.revlogs),
            [entry for entry in full.revlogs if entry.cid in selected],
        )
        self.assertEqual(
            sorted(entry.cid for entry in dataset.revlogs),
            sorted([kept, kept, in_child, filtered_card]),
        )
        home = {card.id: card.deck_id for card in dataset.cards}
        self.assertEqual(home[filtered_card], grandchild)
        # The selected decks and their ancestors, never unselected siblings.
        self.assertEqual(
            list(dataset.decks),
            [deck for deck in full.decks if deck.id in {parent, child, grandchild}],
        )
        decks = {deck.id: deck.parent_id for deck in dataset.decks}
        self.assertEqual(decks, {parent: 0, child: parent, grandchild: child})
        self.assertEqual(dataset.next_day_at, full.next_day_at)
        self.assertEqual(dataset.next_day_at, col.sched.day_cutoff)

        # Ancestors are kept even when only a subdeck is selected.
        dataset, _ = self.export({basic}, [grandchild])
        self.assertEqual(
            {deck.id for deck in dataset.decks}, {parent, child, grandchild}
        )
        self.assertEqual({card.id for card in dataset.cards}, {kept, filtered_card})
        # Nothing selected leaves an empty dataset.
        dataset, _ = self.export(set(), [grandchild])
        self.assertEqual(
            (len(dataset.cards), len(dataset.revlogs), len(dataset.decks)),
            (0, 0, 0),
        )
        self.assertEqual(dataset.next_day_at, full.next_day_at)

    def test_contains_no_note_text_or_names(self):
        col = self.source
        nt = col.models.by_name("Basic")
        nt["name"] = "private-notetype-8672"
        col.models.update_dict(nt)
        deck = col.decks.id("private-parent-8672::private-child-8672")
        note = self.add_reviewed(
            "private-notetype-8672",
            deck,
            ["private-front-8672", "private-back-8672"],
        )
        note.tags = ["private-tag-8672"]
        col.update_note(note)
        dataset, raw = self.export({nt["id"]}, [deck])
        self.assertEqual(len(dataset.revlogs), 1)
        for marker in (
            "private-notetype-8672",
            "private-parent-8672",
            "private-child-8672",
            "private-front-8672",
            "private-back-8672",
            "private-tag-8672",
        ):
            self.assertNotIn(marker.encode(), raw, marker)

    def test_export_matches_deck_and_type_review_counts(self):
        col = self.source
        child = col.decks.id("Default::Private")
        second = col.decks.id("Second")
        (basic,) = self.add_reviewed("Basic", 1, ["included", "back"]).card_ids()
        forward, reverse = self.add_reviewed(
            "Basic (and reversed card)", second, ["split siblings", "back"]
        ).card_ids()
        col.set_deck([reverse], child)
        self.add_reviewed("Basic", child, ["excluded deck", "back"])
        self.add_reviewed("Basic (type in the answer)", 1, ["excluded type", "back"])
        basic_card = col.get_card(basic)
        basic_card.start_timer()
        col.sched.answerCard(basic_card, 3)
        # A due date change is not a graded review and is not counted.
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
        for decks, types in (
            (all_decks, all_types),
            (all_decks - {child}, all_types),
            (all_decks - {child}, all_types - {typed}),
        ):
            with self.subTest(decks=len(decks), types=len(types)):
                dataset, _ = self.export(types, sorted(decks))
                graded = [
                    entry
                    for entry in dataset.revlogs
                    if 1 <= entry.button_chosen <= 4 and 0 <= entry.review_kind <= 3
                ]
                self.assertEqual(len(graded), count(decks, types))
        self.assertEqual({card.id for card in dataset.cards}, {basic, forward})
        # Whatever history Anki's research export holds for those cards.
        self.assertEqual(
            list(dataset.revlogs),
            [
                entry
                for entry in self.full_dataset().revlogs
                if entry.cid in (basic, forward)
            ],
        )

    def test_removes_the_full_export_after_a_failure(self):
        folder = self.tmp / "failed"
        folder.mkdir()
        path = folder / "campaign.revlog"

        def write_then_fail(target):
            Path(target).write_bytes(b"partial")
            raise RuntimeError("export failed")

        with patch.object(
            self.source, "export_dataset_for_research", side_effect=write_then_fail
        ):
            with self.assertRaises(RuntimeError):
                export_campaign(self.source, str(path), set(), [1])
        self.assertEqual(os.listdir(folder), [])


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
    MODELS = [{"id": 7}, {"id": 8}, {"id": 9}]
    DECKS = [SimpleNamespace(id=1), SimpleNamespace(id=5)]

    def test_nothing_saved_includes_every_note_type(self):
        self.assertEqual(included_notetypes(self.MODELS, None), {7, 8, 9})

    def test_note_types_missing_from_a_saved_selection_are_excluded(self):
        self.assertEqual(included_notetypes(self.MODELS, {}), set())
        saved = {"7": {"include": True}, "8": {"include": False}}
        self.assertEqual(included_notetypes(self.MODELS, saved), {7})

    def test_saved_note_types_without_include_stay_included(self):
        self.assertEqual(included_notetypes(self.MODELS, {"8": {}}), {8})

    def test_reads_the_older_format_with_field_and_template_choices(self):
        # Written by earlier versions and by the Anki-RWKV fork.
        saved = {
            "7": {"include": True, "flds": ["id:1:Front"], "tmpls": []},
            "8": {"include": False, "flds": ["id:2:Text"], "tmpls": ["id:3:Card 1"]},
            "9": {"flds": [], "tmpls": []},
        }
        self.assertEqual(included_notetypes(self.MODELS, saved), {7, 9})

    def test_saves_only_whether_each_note_type_is_included(self):
        profile = {}
        save_sharing(profile, self.MODELS, self.DECKS, {7, 9}, {5})
        self.assertEqual(
            profile[SHARING],
            {"7": {"include": True}, "8": {"include": False}, "9": {"include": True}},
        )
        self.assertEqual(profile[SHARED_DECKS], [5])

    def test_changed_selection_resets_the_upload_checkpoint(self):
        profile = {LAST_REVIEW: 99, SHARED_DECKS: [1]}
        save_sharing(profile, self.MODELS, self.DECKS, {7, 8, 9}, {1})
        self.assertEqual(profile[LAST_REVIEW], 99)
        # A deck with older reviews leaves the newest review ID unchanged.
        save_sharing(profile, self.MODELS, self.DECKS, {7, 8, 9}, {1, 5})
        self.assertNotIn(LAST_REVIEW, profile)
        self.assertEqual(profile[SHARED_DECKS], [1, 5])
        profile[LAST_REVIEW] = 99
        save_sharing(profile, self.MODELS, self.DECKS, {7, 8}, {1, 5})
        self.assertNotIn(LAST_REVIEW, profile)

    def test_rewriting_the_same_selection_keeps_the_checkpoint(self):
        # An older saved selection with field and template choices, and a
        # note type created since, which stays excluded.
        profile = {
            LAST_REVIEW: 99,
            SHARED_DECKS: [1],
            SHARING: {
                "7": {"include": True, "flds": ["id:1:Front"], "tmpls": []},
                "8": {"flds": [], "tmpls": []},
            },
        }
        save_sharing(profile, self.MODELS, self.DECKS, {7, 8}, {1})
        self.assertEqual(profile[LAST_REVIEW], 99)
        self.assertEqual(
            profile[SHARING],
            {"7": {"include": True}, "8": {"include": True}, "9": {"include": False}},
        )
        save_sharing(profile, self.MODELS, self.DECKS, {7, 8}, {1})
        self.assertEqual(profile[LAST_REVIEW], 99)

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
        decks = self.t("campaign-deck-count", selected=1, total=1)
        history = self.t("campaign-history-only")
        self.assertEqual(
            self.describe({}),
            " ".join(
                [
                    decks,
                    self.t(
                        "campaign-notetype-count",
                        selected=len(models),
                        total=len(models),
                    ),
                    history,
                ]
            ),
        )
        self.assertEqual(self.describe({SHARING: {}}), self.t("campaign-sharing-empty"))
        self.assertEqual(
            self.describe({SHARED_DECKS: []}), self.t("campaign-sharing-empty")
        )
        cloze = self.col.models.by_name("Cloze")
        saved = {str(m["id"]): {"include": m["id"] != cloze["id"]} for m in models}
        self.assertEqual(
            self.describe({SHARING: saved}),
            " ".join(
                [
                    decks,
                    self.t(
                        "campaign-notetype-count",
                        selected=len(models) - 1,
                        total=len(models),
                    ),
                    history,
                ]
            ),
        )


if __name__ == "__main__":
    unittest.main()

"""Campaign export: Anki's research dataset, filtered by the donor's selection.

The file is the `anki.stats_pb2.Dataset` that Anki writes with
`Collection.export_dataset_for_research` (Anki 24.11 and later): graded and
manual review log entries (grade, interval, previous interval, ease, answer
time, review kind), and for cards their ID, note ID and home deck (and, from
Anki 26.11, their note type ID and card template number), and for decks their
ID, parent deck and preset ID, plus the time the next day starts.
It holds no note text, templates, names, tags, card scheduling state or media.

Only cards whose home deck is selected and whose note type is included are
kept, with their review log entries and the decks they use and those decks'
parents. The donor ID is not written into the file; it is sent with the
upload. This module imports nothing from aqt.
"""

from __future__ import annotations

import json
import os
import re
from typing import Dict, Iterable, List, Optional, Set
from uuid import uuid4

from anki.collection import Collection
from anki.stats_pb2 import Dataset

from .sharing import CAMPAIGN_CARDS

COLLECTION_ID = "donationCampaignCollectionId"
_UUID4 = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)


def existing_collection_id(col: Collection) -> Optional[str]:
    """The donor ID if the collection already has a valid one; never creates it."""
    value = col.get_config(COLLECTION_ID)
    if isinstance(value, str) and _UUID4.fullmatch(value):
        return value
    return None


def collection_id(col: Collection) -> str:
    """The random donor ID, shared with the fork through the synced config."""
    value = existing_collection_id(col)
    if value is not None:
        return value
    value = str(uuid4())
    col.set_config(COLLECTION_ID, value)
    return value


def _selected_cards(
    col: Collection, notetype_ids: Iterable[int], deck_ids: Iterable[int]
) -> Set[int]:
    # The same selection as the review counts shown to the donor. The dataset
    # from Anki before 26.11 has no note type per card, so it is read here.
    return set(
        col.db.list(
            f"""select cid from ({CAMPAIGN_CARDS})
            where home_deck_id in (select value from json_each(?))
            and mid in (select value from json_each(?))""",
            json.dumps(sorted(deck_ids)),
            json.dumps(sorted(notetype_ids)),
        )
    )


def filter_dataset(dataset: Dataset, card_ids: Set[int]) -> Dataset:
    """The cards in `card_ids`, their review log, the decks they are in and
    those decks' ancestors, in the original order."""
    filtered = Dataset(next_day_at=dataset.next_day_at)
    filtered.cards.extend(card for card in dataset.cards if card.id in card_ids)
    kept = {card.id for card in filtered.cards}
    filtered.revlogs.extend(entry for entry in dataset.revlogs if entry.cid in kept)
    parents: Dict[int, int] = {deck.id: deck.parent_id for deck in dataset.decks}
    deck_ids: Set[int] = set()
    for card in filtered.cards:
        deck_id = card.deck_id
        # A parent ID of 0 marks a top-level deck.
        while deck_id and deck_id not in deck_ids:
            deck_ids.add(deck_id)
            deck_id = parents.get(deck_id, 0)
    filtered.decks.extend(deck for deck in dataset.decks if deck.id in deck_ids)
    return filtered


def export_campaign(
    col: Collection,
    path: str,
    notetype_ids: Iterable[int],
    deck_ids: List[int],
) -> None:
    card_ids = _selected_cards(col, notetype_ids, deck_ids)
    # Anki writes the whole collection's dataset; it never leaves this
    # directory unfiltered.
    full = path + ".full"
    try:
        col.export_dataset_for_research(full)
        with open(full, "rb") as file:
            dataset = Dataset.FromString(file.read())
    finally:
        if os.path.exists(full):
            os.remove(full)
    with open(path, "wb") as file:
        file.write(filter_dataset(dataset, card_ids).SerializeToString())

"""Sharing choices for campaign donations.

Ported from the Anki-RWKV fork (qt/aqt/donation_sharing.py and the review
counts of rslib/src/import_export/campaign.rs). The selection is stored in the
same profile keys as the fork. Only decks and note types are chosen: the
export never contains note text, so there are no field or template choices.
This module imports nothing from aqt, so tests can use it with only anki
installed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Set

if TYPE_CHECKING:
    from anki.collection import Collection
    from anki.decks import DeckNameId

SHARING = "donationCampaignSharing"
SHARED_DECKS = "donationCampaignDeckIds"
LAST_REVIEW = "donationCampaignLastReview"
# Keep in sync with the campaign's publication wording. The version a
# donor saw is separate from permission to publish, which lives server-side.
CONSENT_TEXT_VERSION = "dx-consent-v5"
CONSENT_ACCEPTED = "donationCampaignConsentText"
NOTICE_SEEN = "donationCampaignPublicNotice"


def needs_public_notice(profile: Dict[str, Any], campaign_id: Optional[str]) -> bool:
    """A local notice for returning donors, independent of upload reminders."""
    return (
        (campaign_id is not None or LAST_REVIEW in profile)
        and profile.get(NOTICE_SEEN) != CONSENT_TEXT_VERSION
        and profile.get(CONSENT_ACCEPTED) != CONSENT_TEXT_VERSION
    )


# Filtered study does not change a card's home deck.
CAMPAIGN_CARDS = """select c.id as cid, c.nid, n.mid,
    case when c.odid != 0 then c.odid else c.did end as home_deck_id
    from cards c join notes n on n.id = c.nid"""

# Each saved note type entry is {"include": bool}. The Anki-RWKV fork reads
# the same key and also stored "flds" and "tmpls" (shared field and template
# keys); entries without them mean nothing but history is shared, which is
# all this add-on exports.
SavedSharing = Dict[str, Dict[str, Any]]


def included_notetypes(
    models: List[Dict[str, Any]], saved: Optional[SavedSharing]
) -> Set[int]:
    """IDs of the note types whose cards are shared.

    Without a saved selection all are included. Once one is saved, new note
    types start excluded. Saved types without "include" predate that key and
    were shared, so they stay included."""
    if saved is None:
        return {model["id"] for model in models}
    return {
        model["id"]
        for model in models
        if str(model["id"]) in saved
        and bool(saved[str(model["id"])].get("include", True))
    }


def stored_sharing(
    models: List[Dict[str, Any]], notetype_ids: Set[int]
) -> SavedSharing:
    """The profile value for a selection, with an entry for every note type."""
    return {
        str(model["id"]): {"include": model["id"] in notetype_ids} for model in models
    }


def save_sharing(
    profile: Dict[str, Any],
    models: List[Dict[str, Any]],
    decks: Sequence[DeckNameId],
    notetype_ids: Set[int],
    deck_ids: Set[int],
) -> None:
    """Store the selection. A changed selection resets the upload checkpoint:
    newly shared history can be older than the last uploaded review."""
    previous = (
        included_notetypes(models, profile.get(SHARING)),
        current_deck_ids(decks, profile.get(SHARED_DECKS)),
    )
    if (set(notetype_ids), set(deck_ids)) != previous:
        profile.pop(LAST_REVIEW, None)
    profile[SHARED_DECKS] = sorted(deck_ids)
    profile[SHARING] = stored_sharing(models, notetype_ids)


def current_deck_ids(
    decks: Sequence[DeckNameId], saved: Optional[List[int]]
) -> Set[int]:
    available = {deck.id for deck in decks}
    return available if saved is None else available.intersection(saved)


def describe_sharing(
    col: Collection, profile: Dict[str, Any], t: Callable[..., str]
) -> str:
    """Summarise the saved selection. `t` is the add-on's translation function."""
    decks = col.decks.all_names_and_ids(include_filtered=False)
    selected_decks = current_deck_ids(decks, profile.get(SHARED_DECKS))
    models = col.models.all()
    included = included_notetypes(models, profile.get(SHARING))
    if not included or not selected_decks:
        return t("campaign-sharing-empty")
    return " ".join(
        [
            t("campaign-deck-count", selected=len(selected_decks), total=len(decks)),
            t("campaign-notetype-count", selected=len(included), total=len(models)),
        ]
    )


def review_counts(col: Collection) -> List[Sequence[int]]:
    """Graded reviews as (home deck id, note type id, count) rows.

    The campaign counts graded answers. Ungraded entries that Anki's research
    export keeps (such as manual rescheduling) do not count as reviews."""
    return col.db.all(
        f"""select home_deck_id, mid, count(*) from ({CAMPAIGN_CARDS}) c
        join revlog r on r.cid = c.cid
        where r.ease between 1 and 4 and r.type in (0,1,2,3)
        group by home_deck_id, mid"""
    )

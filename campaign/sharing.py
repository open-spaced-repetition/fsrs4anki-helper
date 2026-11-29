"""Sharing choices for campaign donations.

Ported from the Anki-RWKV fork (qt/aqt/donation_sharing.py and the review
counts of rslib/src/import_export/campaign.rs). The choices are stored in the
same profile keys as the fork, with the same meaning. This module imports
nothing from aqt, so tests can use it with only anki installed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Set

if TYPE_CHECKING:
    from anki.collection import Collection
    from anki.decks import DeckNameId

SHARING = "donationCampaignSharing"
SHARED_DECKS = "donationCampaignDeckIds"

# Filtered study does not change a card's home deck.
CAMPAIGN_CARDS = """select c.id as cid, c.nid, n.mid,
    case when c.odid != 0 then c.odid else c.did end as home_deck_id
    from cards c join notes n on n.id = c.nid"""

# {"include": bool, "flds": [key, ...], "tmpls": [key, ...]} per note type id.
NotetypeChoice = Dict[str, Any]
Sharing = Dict[str, NotetypeChoice]


def sharing_key(id: Optional[int], name: str) -> str:
    if id is not None:
        return f"id:{id}:{name}"
    return f"name:{name}"


def item_key(item: Dict[str, Any]) -> str:
    """The key of a field or template of a note type dict."""
    return sharing_key(item.get("id"), item["name"])


def all_keys(model: Dict[str, Any], group: str) -> List[str]:
    return [item_key(item) for item in model[group]]


def current_choices(
    models: List[Dict[str, Any]], saved: Optional[Dict[str, Dict[str, Any]]]
) -> Sharing:
    # New note types, fields and templates start unchecked once the user has
    # saved a selection. Saved types without "include" predate that key and
    # were shared, so they stay included.
    choices: Sharing = {}
    for model in models:
        mid = str(model["id"])
        if saved is None:
            choices[mid] = {
                "include": True,
                "flds": all_keys(model, "flds"),
                "tmpls": all_keys(model, "tmpls"),
            }
            continue
        remembered = saved.get(mid)
        if remembered is None:
            choices[mid] = {"include": False, "flds": [], "tmpls": []}
            continue
        flds, tmpls = (
            [key for key in all_keys(model, group) if key in remembered.get(group, [])]
            for group in ("flds", "tmpls")
        )
        choices[mid] = {
            "include": bool(remembered.get("include", True)),
            "flds": flds,
            "tmpls": tmpls,
        }
    return choices


def current_deck_ids(
    decks: Sequence[DeckNameId], saved: Optional[List[int]]
) -> Set[int]:
    available = {deck.id for deck in decks}
    return available if saved is None else available.intersection(saved)


def describe_sharing(
    col: Collection, profile: Dict[str, Any], t: Callable[..., str]
) -> str:
    """Summarise the saved choices. `t` is the add-on's translation function."""
    decks = col.decks.all_names_and_ids(include_filtered=False)
    selected_decks = current_deck_ids(decks, profile.get(SHARED_DECKS))
    models = col.models.all()
    choices = current_choices(models, profile.get(SHARING))
    included = [m for m in models if choices[str(m["id"])]["include"]]
    selected = sum(len(choices[str(m["id"])]["flds"]) for m in included)
    total = sum(len(m["flds"]) for m in included)
    if not included or not selected_decks:
        return t("campaign-sharing-empty")
    plural = "one" if len(models) == 1 else "other"
    if not selected:
        fields = t("campaign-sharing-nothing")
    elif selected == total and len(included) == len(models):
        fields = t(f"campaign-sharing-all-{plural}", notetype_count=len(models))
    else:
        fields = t(
            f"campaign-sharing-some-{plural}",
            selected=selected,
            total=total,
            included_count=len(included),
            notetype_count=len(models),
        )
    return (
        t("campaign-deck-count", selected=len(selected_decks), total=len(decks))
        + " "
        + fields
    )


def review_counts(col: Collection) -> List[Sequence[int]]:
    """Graded reviews as (home deck id, note type id, count) rows.

    The campaign counts graded answers. Scheduling-only entries travel with the
    matching card's history but do not count as reviews."""
    return col.db.all(
        f"""select home_deck_id, mid, count(*) from ({CAMPAIGN_CARDS}) c
        join revlog r on r.cid = c.cid
        where r.ease between 1 and 4 and r.type in (0,1,2,3)
        group by home_deck_id, mid"""
    )

"""Anki-RWKV data campaign: collection donations for users of stock Anki.

Ported from the Anki-RWKV fork of Anki, which ships the same campaign. Both
use the same profile keys and the same synced collection ID, so a collection
donated from either keeps one donor ID. When the running Anki already provides
the campaign, another add-on has claimed it, or Anki is older than 24.11
(no research dataset export), this add-on registers nothing.

Only `setup()` touches aqt here, so tests can import the aqt-free modules
(`sharing`, `export`, `upload`) without a running Anki.
"""

from __future__ import annotations

import importlib.util
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aqt.qt import QAction, QMenu

logger = logging.getLogger(__name__)

# Set on the main window by whichever code runs the campaign, so another
# add-on carrying the same port can stand down.
OWNER_ATTRIBUTE = "donation_campaign_owner"
FORK_MODULE = "aqt.donation_campaign"


def setup(owner: str, helper_menu: QMenu, after: QAction) -> None:
    from aqt import gui_hooks, mw

    current = getattr(mw, OWNER_ATTRIBUTE, None)
    if current is not None:
        logger.info("Donation campaign already provided by %s", current)
        return
    if importlib.util.find_spec(FORK_MODULE) is not None:
        logger.info("Donation campaign provided by this Anki build")
        return
    from anki.collection import Collection

    # The upload is Anki's research dataset export, added in Anki 24.11.
    if not hasattr(Collection, "export_dataset_for_research"):
        logger.info("Donation campaign needs Anki 24.11 or later")
        return
    setattr(mw, OWNER_ATTRIBUTE, owner)
    logger.info("Donation campaign provided by the %s add-on", owner)

    from . import dialogs, transfer

    dialogs.setup_menu(mw, helper_menu, after)
    gui_hooks.profile_did_open.append(lambda: dialogs.on_profile_open(mw))
    gui_hooks.sync_did_finish.append(dialogs.on_sync_finished)
    gui_hooks.profile_will_close.append(dialogs.on_profile_close)
    gui_hooks.profile_will_close.append(transfer.cancel_active)

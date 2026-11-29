"""Anki-RWKV data campaign: collection donations for users of stock Anki.

Ported from the Anki-RWKV fork of Anki, which ships the same campaign. Both
use the same profile keys and the same synced collection ID, so a collection
donated from either keeps one donor ID. When the running Anki already provides
the campaign, or another add-on has claimed it, this add-on registers nothing.

Only `setup()` touches aqt here, so tests can import the aqt-free modules
(`sharing`, `export`, `upload`) without a running Anki.
"""

from __future__ import annotations

import importlib.util
import logging
from concurrent.futures import Future
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aqt.qt import QAction, QMenu

logger = logging.getLogger(__name__)

# Set on the main window by whichever code runs the campaign, so another
# add-on carrying the same port can stand down.
OWNER_ATTRIBUTE = "donation_campaign_owner"
FORK_MODULE = "aqt.donation_campaign"


def setup(owner: str, helper_menu: QMenu, after: QAction) -> None:
    """Run the campaign unless Anki or another add-on already does.

    Only then are the Support menu and a submenu of `helper_menu`, placed
    after the `after` action, added."""
    from aqt import gui_hooks, mw

    current = getattr(mw, OWNER_ATTRIBUTE, None)
    if current is not None:
        logger.info("Donation campaign already provided by %s", current)
        return
    if importlib.util.find_spec(FORK_MODULE) is not None:
        logger.info("Donation campaign provided by this Anki build")
        return
    setattr(mw, OWNER_ATTRIBUTE, owner)
    logger.info("Donation campaign provided by the %s add-on", owner)

    from . import dialogs, transfer

    dialogs.setup_support_menu(mw)
    dialogs.setup_helper_menu(mw, helper_menu, after)
    gui_hooks.profile_will_close.append(transfer.cancel_active)
    gui_hooks.profile_did_open.append(lambda: _on_profile_open(mw))


def _on_profile_open(mw) -> None:
    from aqt import gui_hooks

    from .dialogs import check_campaign

    # Same guards as the fork's loadProfile. Add-ons do not run in safe mode.
    if getattr(mw, "safeMode", False) or getattr(mw, "restoring_backup", False):
        return
    # The invitation waits for the startup sync, as in the fork.
    profile_ready: Future = Future()
    check_campaign(mw, profile_ready=profile_ready)
    if not mw.can_auto_sync():
        profile_ready.set_result(None)
        return

    def synced() -> None:
        gui_hooks.sync_did_finish.remove(synced)
        if not profile_ready.done():
            profile_ready.set_result(None)

    gui_hooks.sync_did_finish.append(synced)

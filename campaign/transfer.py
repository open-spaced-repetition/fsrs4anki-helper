"""Export, upload and bookkeeping for campaign donations.

Ported from the Anki-RWKV fork (qt/aqt/donation_transfer.py). Manual uploads
show one TransferDialog from export to receipt. Scheduled monthly uploads run
without any dialog and fail quietly until several attempts in a row have
failed.
"""

from __future__ import annotations

import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Callable, Optional

from anki.utils import int_time
from aqt.errors import show_exception
from aqt.operations import QueryOp
from aqt.qt import (
    QDateTime,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QProgressBar,
    QVBoxLayout,
    qconnect,
)
from aqt.utils import show_info, tooltip

from ..i18n import t
from .dialogs import (
    AUTO_UPLOAD,
    RELAY_CONSENT,
    REMINDER,
    CampaignDialog,
)
from .export import collection_id, export_campaign
from .sharing import (
    CONSENT_ACCEPTED,
    CONSENT_TEXT_VERSION,
    LAST_REVIEW,
    SHARED_DECKS,
    SHARING,
    current_deck_ids,
    included_notetypes,
    stored_sharing,
)
from .upload import CampaignUpload, broker_headers

if TYPE_CHECKING:
    from aqt.main import AnkiQt

UPLOAD_BROKER = (
    "https://anki-rwkv-donations.jonathan-schoreels.workers.dev/v1/upload-link"
)
MAX_DIRECT_BYTES = 150_000_000
FAILED_UPLOADS = "donationCampaignFailedUploads"
# Scheduled uploads report a failure only once this many fail in a row.
FAILURES_BEFORE_NOTICE = 3

logger = logging.getLogger(__name__)
_active: Optional[Transfer] = None


def busy() -> bool:
    return _active is not None


def cancel_active() -> None:
    """Closing the profile or quitting must not leave an upload running."""
    if _active is not None:
        _active.cancel()


def _addon_version(mw: AnkiQt) -> Optional[str]:
    """The installed release, for the campaign's upload log only. The manifest
    has no human_version, so this is usually `mod`, the time of the AnkiWeb
    release (or of a manual install). A source checkout may have neither."""
    manager = mw.addonManager
    meta = manager.addonMeta(manager.addonFromModule(__name__))
    version = meta.get("human_version")
    if isinstance(version, str) and version:
        return version
    mod = meta.get("mod")
    return f"mod-{mod}" if type(mod) is int else None


def _next_month() -> int:
    return QDateTime.currentDateTime().addMonths(1).toSecsSinceEpoch()


def prepare(
    mw: AnkiQt,
    *,
    automatic: bool,
    scheduled: bool = False,
    public_sharing: Optional[bool] = None,
) -> None:
    if _active is not None:
        if not scheduled:
            tooltip(t("campaign-upload-in-progress"), parent=mw)
        return
    profile = mw.pm.profile
    newest = mw.col.db.scalar("select max(id) from revlog") or 0
    if scheduled and profile.get(LAST_REVIEW) == newest:
        # Nothing new to learn from since the last donation.
        logger.info("Skipping the monthly campaign upload: no new reviews")
        profile[REMINDER] = _next_month()
        mw.pm.save()
        return
    Transfer(
        mw,
        newest,
        automatic=automatic,
        scheduled=scheduled,
        public_sharing=public_sharing,
    ).start()


class TransferDialog(QDialog):
    """Progress of a manual upload, from export to receipt."""

    def __init__(self, mw: AnkiQt) -> None:
        super().__init__(mw)
        self.setWindowTitle(f"{t('fsrs-helper')}: {t('campaign-title')}")
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        self.label = QLabel(t("campaign-preparing"))
        self.label.setWordWrap(True)
        layout.addWidget(self.label)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        # Some native styles omit the progress bar's text. Show it in the label.
        self.bar.setTextVisible(False)
        layout.addWidget(self.bar)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        qconnect(self.buttons.rejected, self.reject)
        layout.addWidget(self.buttons)

    def show_progress(self, percent: int) -> None:
        self.bar.setRange(0, 100)
        self.bar.setValue(percent)
        self.label.setText(
            t("campaign-waiting-for-receipt")
            if percent == 100
            else t("campaign-uploading", percent=percent)
        )


class Transfer:
    def __init__(
        self,
        mw: AnkiQt,
        newest_review: int,
        *,
        automatic: bool,
        scheduled: bool,
        public_sharing: Optional[bool],
    ) -> None:
        self.mw = mw
        self.profile = mw.pm.profile
        self.newest_review = newest_review
        self.automatic = automatic
        self.scheduled = scheduled
        self.public_sharing = None if scheduled else public_sharing
        self.directory = TemporaryDirectory(prefix="anki-donation-")
        self.path = Path(self.directory.name) / "campaign.revlog"
        self.exporting = False
        self.needs_consent = False
        self.upload: Optional[CampaignUpload] = None
        self.dialog: Optional[TransferDialog] = None

    def start(self) -> None:
        global _active
        _active = self
        profile = self.profile
        # Defer another attempt if export fails or the app quits mid-transfer.
        if profile.get(REMINDER, 0) is not None:
            profile[REMINDER] = int_time() + 86_400
        models = self.mw.col.models.all()
        self.notetype_ids = included_notetypes(models, profile.get(SHARING))
        self.deck_ids = sorted(
            current_deck_ids(
                self.mw.col.decks.all_names_and_ids(include_filtered=False),
                profile.get(SHARED_DECKS),
            )
        )
        profile[SHARED_DECKS] = self.deck_ids
        profile[SHARING] = stored_sharing(models, self.notetype_ids)
        self.mw.pm.save()
        self.collection_id = collection_id(self.mw.col)
        if not self.scheduled:
            self.dialog = TransferDialog(self.mw)
            # Cancelling keeps the one-day reminder set above, like "Later".
            qconnect(self.dialog.rejected, self.cancel)
            self.dialog.open()
        self.exporting = True
        path, notetype_ids, deck_ids = str(self.path), self.notetype_ids, self.deck_ids
        # No progress window: manual uploads show their own dialog, and
        # scheduled uploads stay in the background. The export still holds
        # the collection.
        QueryOp(
            parent=self.mw,
            op=lambda col: export_campaign(col, path, notetype_ids, deck_ids),
            success=lambda _: self._exported(),
        ).failure(self._export_failed).run_in_background()

    def _same_selection(self) -> bool:
        """Whether the saved selection is still the one exported. Call only
        while this transfer's profile is open."""
        models = self.mw.col.models.all()
        # A note type deleted meanwhile does not change the selection.
        exported = self.notetype_ids & {model["id"] for model in models}
        return self.profile.get(SHARED_DECKS) == self.deck_ids and (
            included_notetypes(models, self.profile.get(SHARING)) == exported
        )

    def _remove_directory(self) -> None:
        # The archive is removed once neither the export nor the upload thread
        # uses it. Waiting for the thread would block the UI on the network.
        if self.exporting:
            return
        if self.upload is not None and not self.upload.released.is_set():
            return
        # Removes the directory only the first time.
        self.directory.cleanup()

    def _close(self) -> None:
        global _active
        if _active is self:
            _active = None
        if self.upload is not None:
            self.upload.cancel()
        if self.dialog is not None:
            dialog, self.dialog = self.dialog, None
            if dialog.isVisible():
                dialog.accept()
            dialog.deleteLater()
        self._remove_directory()

    def cancel(self) -> None:
        if _active is self:
            # A running export cannot be interrupted. Its callback removes the
            # directory once the export ends.
            self._close()

    def _export_failed(self, exc: Exception) -> None:
        self.exporting = False
        if _active is not self:
            self._remove_directory()
            return
        logger.warning("Campaign export failed (%s)", type(exc).__name__)
        self._finish(False)
        if not self.scheduled and self.mw.pm.profile is self.profile:
            show_exception(parent=self.mw, exception=exc)

    def _exported(self) -> None:
        self.exporting = False
        profile = self.profile
        if (
            _active is not self
            or self.mw.pm.profile is not profile
            or not self._same_selection()
            or (self.scheduled and profile.get(AUTO_UPLOAD) is not True)
            or (
                self.scheduled and profile.get(CONSENT_ACCEPTED) != CONSENT_TEXT_VERSION
            )
        ):
            self._close()
            return
        self.needs_consent = (
            self.scheduled
            and self.path.stat().st_size > MAX_DIRECT_BYTES
            and not profile.get(RELAY_CONSENT)
        )
        if self.needs_consent:
            # Asked once, so this one dialog may interrupt a background upload.
            consent = CampaignDialog(
                self.mw, t("campaign-large-monthly-consent"), t("campaign-upload")
            ).ask()
            if not consent or _active is not self:
                self._close()
                return
        dialog = self.dialog

        # The upload thread reports through the UI thread.
        def on_main(callback: Callable[..., None]) -> Callable[..., None]:
            return lambda *args: self.mw.taskman.run_on_main(lambda: callback(*args))

        self.upload = CampaignUpload(
            self.path,
            UPLOAD_BROKER,
            broker_headers(
                self.collection_id,
                _addon_version(self.mw),
                self.public_sharing,
                CONSENT_TEXT_VERSION,
            ),
            MAX_DIRECT_BYTES,
            on_progress=on_main(lambda percent: self._progress(dialog, percent)),
            on_done=on_main(self._finish),
            on_released=on_main(self._remove_directory),
        )
        if dialog is not None:
            dialog.show_progress(0)
        self.upload.start()

    def _progress(self, dialog: Optional[TransferDialog], percent: int) -> None:
        if dialog is not None and self.dialog is dialog:
            dialog.show_progress(percent)

    def _finish(self, success: bool) -> None:
        if _active is not self:
            return
        self._close()
        profile = self.profile
        if self.mw.pm.profile is not profile:
            return
        if success:
            if self.automatic and not self.scheduled:
                profile[AUTO_UPLOAD] = True
                profile[RELAY_CONSENT] = True
            elif self.needs_consent:
                profile[RELAY_CONSENT] = True
            if self.automatic or profile.get(REMINDER, 0) is not None:
                profile[REMINDER] = _next_month()
            # A selection changed during the upload reset the checkpoint.
            if self._same_selection():
                profile[LAST_REVIEW] = self.newest_review
            profile.pop(FAILED_UPLOADS, None)
            self.mw.pm.save()
            if self.scheduled:
                tooltip(t("campaign-thanks"), period=8000, parent=self.mw)
            else:
                show_info(t("campaign-thanks"), parent=self.mw)
            return
        if not self.scheduled:
            if self.upload is not None:
                show_info(t("campaign-upload-failed"), parent=self.mw)
            return
        # The reminder set in start() retries tomorrow.
        failures = profile.get(FAILED_UPLOADS, 0) + 1
        logger.warning("Scheduled campaign upload failed (%d in a row)", failures)
        if failures < FAILURES_BEFORE_NOTICE:
            profile[FAILED_UPLOADS] = failures
            self.mw.pm.save()
            return
        profile.pop(FAILED_UPLOADS, None)
        self.mw.pm.save()
        show_info(t("campaign-upload-failed"), parent=self.mw)

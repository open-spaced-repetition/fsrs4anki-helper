"""Campaign invitation, sharing preferences and the campaign menu.

Ported from the Anki-RWKV fork (qt/aqt/donation_campaign.py and
qt/aqt/donation_sharing.py), with the same profile keys and behaviour.
"""

from __future__ import annotations

import re
from concurrent.futures import Future
from dataclasses import dataclass
from html import escape
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Tuple

from anki.httpclient import HttpClient
from anki.utils import int_time
from aqt import gui_hooks
from aqt.qt import (
    QAction,
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QLocale,
    QMenu,
    QPushButton,
    Qt,
    QToolButton,
    QVBoxLayout,
    QWidget,
    qconnect,
    sip,
)
from aqt.utils import openLink, show_info, tooltip, tr
from requests.exceptions import RequestException

from ..i18n import t
from .export import existing_collection_id
from .sharing import (
    SHARED_DECKS,
    SHARING,
    current_choices,
    current_deck_ids,
    describe_sharing,
    item_key,
    review_counts,
    save_sharing,
    set_included,
    unconfigured_notetypes,
)
from .upload import ignore_netrc

if TYPE_CHECKING:
    from aqt.main import AnkiQt

CAMPAIGN_PAGE = "https://jschoreels.github.io/anki-rwkv/donations.html"
STATUS_URL = "https://jschoreels.github.io/anki-rwkv/data/donations.json"
AUTO_UPLOAD = "donationCampaignAutomaticUpload"
# Opt-in: unset means the donor has not allowed republishing.
PUBLIC_SHARING = "donationCampaignPublicSharing"
# Sent with every upload so the campaign knows which wording the donor saw.
# Bump whenever the checkbox label or its help text changes.
CONSENT_TEXT_VERSION = "dx-consent-v1"
RELAY_CONSENT = "donationCampaignLargeUploadConsent"
REMINDER = "donationCampaignReminder"


class DropboxRequestParser(HTMLParser):
    url: Optional[str] = None

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        url = dict(attrs).get("href")
        if tag == "a" and url:
            if re.fullmatch(r"https://www\.dropbox\.com/request/[A-Za-z0-9]+/?", url):
                self.url = url


@dataclass(frozen=True)
class Campaign:
    request_url: str
    totals: Optional[Tuple[int, int]]


def load_campaign() -> Optional[Campaign]:
    with HttpClient() as client:
        client.timeout = 5
        ignore_netrc(client.session)
        parser = DropboxRequestParser()
        try:
            with client.get(CAMPAIGN_PAGE) as page:
                page.raise_for_status()
                parser.feed(page.text)
        except RequestException:
            return None
        if not parser.url:
            return None
        totals = None
        try:
            with client.get(STATUS_URL) as status:
                status.raise_for_status()
                data = status.json()["donations"]
                donors, reviews = data["donors_with_reviews"], data["reviews_unique"]
                if type(donors) is int and type(reviews) is int:
                    totals = (donors, reviews)
        except (RequestException, ValueError, KeyError, TypeError):
            pass  # The file request still works when the optional totals are unavailable.
        return Campaign(parser.url, totals)


# The profile the campaign runs for, from profile_did_open until
# profile_will_close, and the startup sync it waits for.
_open_profile: Optional[Dict[str, Any]] = None
_startup_sync: Optional[Future] = None


def on_profile_open(mw: AnkiQt) -> None:
    global _open_profile, _startup_sync
    _open_profile = mw.pm.profile
    # Same guard as the fork's loadProfile.
    if mw.restoring_backup:
        return
    # The invitation waits for the startup sync, as in the fork.
    ready: Future = Future()
    if mw.can_auto_sync():
        _startup_sync = ready
    else:
        ready.set_result(None)
    check_campaign(mw, profile_ready=ready)


def on_sync_finished() -> None:
    global _startup_sync
    if _startup_sync is not None:
        ready, _startup_sync = _startup_sync, None
        ready.set_result(None)


def on_profile_close() -> None:
    # A campaign check finishing during quit or a profile switch shows nothing.
    global _open_profile, _startup_sync
    _open_profile = None
    _startup_sync = None


def setup_menu(mw: AnkiQt, helper_menu: QMenu, after: QAction) -> None:
    menu = QMenu(t("campaign-helper-submenu"), helper_menu)
    actions = helper_menu.actions()
    following = actions.index(after) + 1
    if following < len(actions):
        helper_menu.insertMenu(actions[following], menu)
    else:
        helper_menu.addMenu(menu)
    upload = menu.addAction(t("campaign-upload"))
    sharing = menu.addAction(t("campaign-preferences"))
    details = menu.addAction(t("campaign-details"))
    stop = menu.addAction(t("campaign-stop-monthly"))
    qconnect(sharing.triggered, lambda: SharingDialog(mw, mw).exec())

    def update() -> None:
        profile = mw.pm.profile
        available = profile is not None and bool(mw.col)
        upload.setEnabled(available)
        sharing.setEnabled(available)
        stop.setEnabled(profile is not None and profile.get(AUTO_UPLOAD) is True)

    def stop_monthly() -> None:
        # Only enabled while a profile is open.
        mw.pm.profile.pop(AUTO_UPLOAD, None)
        mw.pm.profile.pop(RELAY_CONSENT, None)
        mw.pm.save()

    qconnect(menu.aboutToShow, update)
    qconnect(upload.triggered, lambda: check_campaign(mw, manual=True))
    qconnect(details.triggered, lambda: openLink(CAMPAIGN_PAGE))
    qconnect(stop.triggered, stop_monthly)


def check_campaign(
    mw: AnkiQt, *, profile_ready: Optional[Future] = None, manual: bool = False
) -> None:
    # transfer imports this module, so it is imported late.
    from . import transfer

    profile = mw.pm.profile
    if profile is None:
        return
    if manual and transfer.busy():
        tooltip(t("campaign-upload-in-progress"), parent=mw)
        return
    due = profile.get(REMINDER, 0)
    if not manual and (due is None or due > int_time()):
        return

    def loaded(result: Future) -> None:
        campaign = result.result()
        if campaign is None:
            if manual and mw.pm.profile is profile:
                show_info(t("campaign-unavailable"), parent=mw)
            return

        def prompt() -> None:
            if _open_profile is not profile or profile.get(REMINDER, 0) != due:
                return
            scheduled = not manual and profile.get(AUTO_UPLOAD) is True
            if not mw.isEnabled() or not (manual or mw.state == "deckBrowser"):
                # A background upload stays due until the deck browser is
                # shown again; an invitation waits for the next startup.
                if scheduled:
                    _when_deck_browser_shown(mw, prompt)
                return
            if scheduled:
                transfer.prepare(mw, automatic=True, scheduled=True)
            else:
                _invite(mw, campaign)

        if profile_ready is None:
            mw.progress.single_shot(0, prompt)
        else:
            # Both completions run on the UI thread.
            profile_ready.add_done_callback(
                lambda _: mw.progress.single_shot(0, prompt)
            )

    # A network check must not block the reviewer or collection operations.
    if manual:
        mw.taskman.with_progress(
            load_campaign, loaded, parent=mw, immediate=True, uses_collection=False
        )
    else:
        mw.taskman.run_in_background(load_campaign, loaded, uses_collection=False)


def _when_deck_browser_shown(mw: AnkiQt, callback: Callable[[], None]) -> None:
    def on_state(new_state: str, _old_state: str) -> None:
        if new_state == "deckBrowser":
            # Removing a hook while Anki runs the hook list skips the next one.
            def run() -> None:
                gui_hooks.state_did_change.remove(on_state)
                callback()

            mw.progress.single_shot(0, run)

    gui_hooks.state_did_change.append(on_state)


class CampaignDialog(QDialog):
    STOP_REMINDERS = 2

    def __init__(self, mw: AnkiQt, body: str, action: str) -> None:
        super().__init__(mw)
        self.mw = mw
        self.setWindowTitle(t("campaign-title"))
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.content = QVBoxLayout(self)
        self.instructions = QLabel(body)
        self.instructions.setWordWrap(True)
        self.instructions.setOpenExternalLinks(True)
        self.content.addWidget(self.instructions)
        self.buttons = QDialogButtonBox(self)
        role = QDialogButtonBox.ButtonRole
        self.proceed = self.buttons.addButton(action, role.AcceptRole)
        stop = self.buttons.addButton(t("campaign-stop"), role.ActionRole)
        later = self.buttons.addButton(t("campaign-later"), role.RejectRole)
        later.setDefault(True)
        qconnect(self.buttons.accepted, self.accept)
        qconnect(self.buttons.rejected, self.reject)
        qconnect(stop.clicked, lambda: self.done(self.STOP_REMINDERS))

    def ask(self) -> bool:
        self.content.addWidget(self.buttons)
        profile = self.mw.pm.profile
        result = self.exec()
        if self.mw.pm.profile is not profile:
            return False
        if result == QDialog.DialogCode.Accepted:
            return True
        if result == self.STOP_REMINDERS:
            profile.pop(AUTO_UPLOAD, None)
            profile[REMINDER] = None
        elif profile.get(REMINDER, 0) is not None:
            profile[REMINDER] = int_time() + 86_400
        self.mw.pm.save()
        return False


def _link(url: str, label: str) -> str:
    return f'<a href="{escape(url, quote=True)}">{escape(label)}</a>'


def _invite(mw: AnkiQt, campaign: Campaign) -> None:
    paragraphs = [escape(t("campaign-invitation"))]
    if campaign.totals is not None:
        donors, reviews = campaign.totals
        paragraphs.append(
            escape(
                t(
                    "campaign-status",
                    donors_formatted=QLocale().toString(donors),
                    reviews_formatted=QLocale().toString(reviews),
                )
            )
        )
    paragraphs.append(_link(CAMPAIGN_PAGE, t("campaign-details")))
    dialog = CampaignDialog(
        mw,
        f"<h2>{escape(t('campaign-heading'))}</h2><p>"
        + "</p><p>".join(paragraphs)
        + "</p>",
        t("campaign-upload"),
    )
    dialog.setMinimumWidth(540)
    dialog.content.setContentsMargins(22, 18, 22, 16)
    dialog.content.setSpacing(12)

    group = QFrame()
    group.setObjectName("campaignSharing")
    group.setStyleSheet(
        "QFrame#campaignSharing { background: palette(alternate-base); border: 1px solid palette(mid); border-radius: 8px; }"
    )
    details = QVBoxLayout(group)
    details.setContentsMargins(14, 12, 14, 12)
    details.setSpacing(8)
    heading = QLabel(f"<b>{escape(t('campaign-sharing'))}</b>")
    details.addWidget(heading)
    summary = QLabel(t("campaign-summary"))
    summary.setWordWrap(True)
    details.addWidget(summary)
    sharing = QLabel()
    sharing.setObjectName("campaignSharingState")
    sharing.setTextFormat(Qt.TextFormat.PlainText)
    sharing.setWordWrap(True)
    details.addWidget(sharing)

    def show_sharing() -> None:
        sharing.setText(describe_sharing(mw.col, mw.pm.profile, t))

    def edit_sharing() -> None:
        if SharingDialog(mw, dialog).exec() == QDialog.DialogCode.Accepted:
            show_sharing()

    show_sharing()
    preferences = QPushButton(t("campaign-preferences"))
    details.addWidget(preferences, 0, Qt.AlignmentFlag.AlignLeft)
    qconnect(preferences.clicked, edit_sharing)
    transfer_button = QToolButton()
    transfer_button.setText(t("campaign-transfer"))
    transfer_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
    transfer_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    transfer_button.setStyleSheet(
        "QToolButton { background: transparent; border: 1px solid transparent; border-radius: 3px; }"
        "QToolButton:focus { border-color: palette(highlight); }"
    )
    transfer_button.setArrowType(Qt.ArrowType.RightArrow)
    transfer_button.setCheckable(True)
    details.addWidget(transfer_button, 0, Qt.AlignmentFlag.AlignLeft)
    disclosure = QLabel(t("campaign-consent"))
    disclosure.setWordWrap(True)
    disclosure.hide()

    def toggle_transfer(expanded: bool) -> None:
        transfer_button.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        )
        disclosure.setVisible(expanded)
        dialog.adjustSize()

    qconnect(transfer_button.toggled, toggle_transfer)
    details.addWidget(disclosure)
    dialog.content.addWidget(group)
    monthly = QCheckBox(t("campaign-monthly"))
    dialog.content.addWidget(monthly)
    help_text = QLabel(t("campaign-monthly-help"))
    help_text.setWordWrap(True)
    help_text.setContentsMargins(22, 0, 0, 0)
    dialog.content.addWidget(help_text)
    automatic = mw.pm.profile.get(AUTO_UPLOAD) is True
    monthly.setChecked(automatic)

    def choose(checked: bool) -> None:
        nonlocal automatic
        automatic = checked

    qconnect(monthly.toggled, choose)
    public = QCheckBox(t("campaign-public"))
    public.setObjectName("campaignPublicSharing")
    dialog.content.addWidget(public)
    public_help = QLabel(t("campaign-public-help"))
    public_help.setWordWrap(True)
    public_help.setContentsMargins(22, 0, 0, 0)
    dialog.content.addWidget(public_help)
    # Only shows an ID the collection already has; opening this never creates one.
    campaign_id = existing_collection_id(mw.col)
    if campaign_id is not None:
        id_row = QWidget()
        id_row.setObjectName("campaignIdRow")
        id_layout = QVBoxLayout(id_row)
        id_layout.setContentsMargins(22, 0, 0, 0)
        id_line = QHBoxLayout()
        id_label = QLabel(t("campaign-id", id=campaign_id))
        id_label.setObjectName("campaignIdLabel")
        id_label.setTextFormat(Qt.TextFormat.PlainText)
        id_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        id_line.addWidget(id_label)
        id_copy = QPushButton(t("campaign-id-copy"))
        id_copy.setObjectName("campaignIdCopy")
        id_copy.setAutoDefault(False)
        qconnect(
            id_copy.clicked, lambda: QApplication.clipboard().setText(campaign_id)
        )
        id_line.addWidget(id_copy)
        id_line.addStretch()
        id_layout.addLayout(id_line)
        id_help = QLabel(t("campaign-id-help"))
        id_help.setObjectName("campaignIdHelp")
        id_help.setWordWrap(True)
        id_layout.addWidget(id_help)
        dialog.content.addWidget(id_row)
    public_sharing = mw.pm.profile.get(PUBLIC_SHARING) is True
    public.setChecked(public_sharing)

    def choose_public(checked: bool) -> None:
        nonlocal public_sharing
        public_sharing = checked

    qconnect(public.toggled, choose_public)
    if dialog.ask():
        if not automatic:
            mw.pm.profile.pop(AUTO_UPLOAD, None)
            mw.pm.profile.pop(RELAY_CONSENT, None)
        # Stored before the upload, which sends the saved choice.
        if public_sharing:
            mw.pm.profile[PUBLIC_SHARING] = True
        else:
            mw.pm.profile.pop(PUBLIC_SHARING, None)
        from . import transfer

        transfer.prepare(mw, automatic=automatic)


class SharingDialog(QDialog):
    def __init__(self, mw: AnkiQt, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.mw = mw
        self.profile = mw.pm.profile
        self.models = sorted(mw.col.models.all(), key=lambda m: m["name"].casefold())
        saved = self.profile.get(SHARING)
        self.choices = current_choices(self.models, saved)
        self.unconfigured = unconfigured_notetypes(self.models, saved)
        self.setWindowTitle(t("campaign-preferences"))
        self.resize(760, 540)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(14)
        columns = QHBoxLayout()
        columns.setSpacing(18)
        layout.addLayout(columns, 1)
        sidebar = QVBoxLayout()
        columns.addLayout(sidebar, 1)
        sidebar.setSpacing(8)
        decks = self.deck_list = mw.col.decks.all_names_and_ids(include_filtered=False)
        selected_decks = current_deck_ids(decks, self.profile.get(SHARED_DECKS))
        self.review_groups: Optional[Sequence[Sequence[int]]] = None
        deck_label = tr.actions_decks()
        sidebar.addWidget(QLabel(deck_label))
        self.decks = QListWidget()
        self.decks.setAccessibleName(deck_label)
        for deck in decks:
            entry = QListWidgetItem(deck.name)
            entry.setData(Qt.ItemDataRole.UserRole, deck.id)
            entry.setCheckState(self._state(deck.id in selected_decks))
            self.decks.addItem(entry)
        sidebar.addWidget(self.decks)
        deck_buttons = QHBoxLayout()
        sidebar.addLayout(deck_buttons)
        include_decks = self._button(
            t("campaign-include-all"), deck_label, deck_buttons
        )
        exclude_decks = self._button(
            t("campaign-exclude-all"), deck_label, deck_buttons
        )
        qconnect(include_decks.clicked, lambda: self.set_all_decks(True))
        qconnect(exclude_decks.clicked, lambda: self.set_all_decks(False))
        qconnect(self.decks.itemChanged, self.update_review_count)
        sidebar.addWidget(QLabel(t("campaign-note-types")))
        self.types = QListWidget()
        self.types.setAccessibleName(t("campaign-note-types"))
        for model in self.models:
            entry = QListWidgetItem(model["name"])
            entry.setFlags(entry.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            entry.setCheckState(self._state(self.choices[str(model["id"])]["include"]))
            self.types.addItem(entry)
        sidebar.addWidget(self.types)
        type_buttons = QHBoxLayout()
        sidebar.addLayout(type_buttons)
        self.include_types = self._button(
            t("campaign-include-all"), t("campaign-note-types"), type_buttons
        )
        self.exclude_types = self._button(
            t("campaign-exclude-all"), t("campaign-note-types"), type_buttons
        )

        detail = QVBoxLayout()
        columns.addLayout(detail, 2)
        detail.setSpacing(7)
        self.heading = QLabel()
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        font = self.heading.font()
        font.setPointSizeF(font.pointSizeF() * 1.4)
        font.setBold(True)
        self.heading.setFont(font)
        detail.addWidget(self.heading)

        def section(title: str, hint: str) -> None:
            label = QLabel(title)
            font = label.font()
            font.setBold(True)
            label.setFont(font)
            detail.addWidget(label)
            description = QLabel(hint)
            description.setWordWrap(True)
            detail.addWidget(description)

        detail.addSpacing(6)
        section(t("campaign-templates"), t("campaign-template-help"))
        self.templates = QListWidget()
        self.templates.setAccessibleName(t("campaign-templates"))
        detail.addWidget(self.templates, 1)
        detail.addSpacing(7)
        section(t("campaign-fields"), t("campaign-field-help"))
        controls = QHBoxLayout()
        detail.addLayout(controls)
        self.search = QLineEdit()
        self.search.setPlaceholderText(t("campaign-find"))
        self.search.setClearButtonEnabled(True)
        controls.addWidget(self.search)
        self.include_fields = self._button(
            t("campaign-include-all"), t("campaign-fields"), controls
        )
        self.exclude_fields = self._button(
            t("campaign-exclude-all"), t("campaign-fields"), controls
        )
        self.fields = QListWidget()
        self.fields.setAccessibleName(t("campaign-fields"))
        detail.addWidget(self.fields, 3)
        self.count = QLabel()
        detail.addWidget(self.count)

        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(divider)
        self.reviews = QLabel(t("campaign-counting-reviews"))
        layout.addWidget(self.reviews)
        footer = QLabel(t("campaign-saved"))
        footer.setWordWrap(True)
        layout.addWidget(footer)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        save = buttons.addButton(
            t("campaign-save"), QDialogButtonBox.ButtonRole.AcceptRole
        )
        save.setDefault(True)
        layout.addWidget(buttons)
        qconnect(buttons.accepted, self.accept)
        qconnect(buttons.rejected, self.reject)
        qconnect(self.types.currentRowChanged, self.show_type)
        qconnect(self.search.textChanged, self.filter_fields)
        qconnect(self.types.itemChanged, self.toggle_type)
        qconnect(self.include_types.clicked, lambda: self.set_all_types(True))
        qconnect(self.exclude_types.clicked, lambda: self.set_all_types(False))
        qconnect(self.include_fields.clicked, lambda: self.set_visible_fields(True))
        qconnect(self.exclude_fields.clicked, lambda: self.set_visible_fields(False))
        qconnect(
            self.fields.itemChanged, lambda _: self.update_choice("flds", self.fields)
        )
        qconnect(
            self.templates.itemChanged,
            lambda _: self.update_choice("tmpls", self.templates),
        )
        self.types.setCurrentRow(0)
        self.types.setFocus()
        col = mw.col
        mw.taskman.run_in_background(lambda: review_counts(col), self.on_review_counts)

    def on_review_counts(self, future: Future) -> None:
        if not sip.isdeleted(self):
            self.review_groups = future.result()
            self.update_review_count()

    @staticmethod
    def _state(checked: bool) -> Qt.CheckState:
        return Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked

    def _button(self, text: str, target: str, layout: QHBoxLayout) -> QPushButton:
        button = QPushButton(text)
        button.setAccessibleName(f"{text}: {target}")
        button.setAutoDefault(False)
        layout.addWidget(button)
        return button

    def show_type(self, row: int) -> None:
        if row < 0:
            return
        model = self.models[row]
        choice = self.choices[str(model["id"])]
        self.heading.setText(model["name"])
        self.search.clear()
        for group, widget in (("flds", self.fields), ("tmpls", self.templates)):
            widget.blockSignals(True)
            widget.clear()
            selected = choice[group]
            for item in model[group]:
                key = item_key(item)
                entry = QListWidgetItem(item["name"])
                entry.setData(Qt.ItemDataRole.UserRole, key)
                entry.setCheckState(self._state(key in selected))
                widget.addItem(entry)
            widget.blockSignals(False)
        # Excluded types keep their remembered choices for when they are
        # included again, but cannot be edited meanwhile.
        for control in (
            self.templates,
            self.search,
            self.include_fields,
            self.exclude_fields,
            self.fields,
            self.count,
        ):
            control.setEnabled(choice["include"])
        rows = min(3, self.templates.count())
        if rows:
            margins = self.templates.contentsMargins()
            self.templates.setFixedHeight(
                rows * self.templates.sizeHintForRow(0)
                + margins.top()
                + margins.bottom()
                + 4
            )
        self.update_count()

    def filter_fields(self, text: str) -> None:
        for index in range(self.fields.count()):
            item = self.fields.item(index)
            item.setHidden(text.casefold() not in item.text().casefold())

    def update_review_count(self, *_: Any) -> None:
        if self.review_groups is None:
            return
        selected_decks = self.checked_deck_ids()
        selected_types = {
            int(mid) for mid, choice in self.choices.items() if choice["include"]
        }
        total = sum(
            reviews
            for home_deck_id, notetype_id, reviews in self.review_groups
            if home_deck_id in selected_decks and notetype_id in selected_types
        )
        self.reviews.setText(t("campaign-reviews-included", reviews=total))

    def checked_deck_ids(self) -> set:
        checked = set()
        for row in range(self.decks.count()):
            item = self.decks.item(row)
            if item.checkState() == Qt.CheckState.Checked:
                checked.add(item.data(Qt.ItemDataRole.UserRole))
        return checked

    def set_all_decks(self, checked: bool) -> None:
        self.decks.blockSignals(True)
        for row in range(self.decks.count()):
            self.decks.item(row).setCheckState(self._state(checked))
        self.decks.blockSignals(False)
        self.update_review_count()

    def set_include(self, row: int, include: bool) -> None:
        model = self.models[row]
        set_included(model, self.choices[str(model["id"])], include, self.unconfigured)

    def toggle_type(self, item: QListWidgetItem) -> None:
        row = self.types.row(item)
        self.set_include(row, item.checkState() == Qt.CheckState.Checked)
        self.update_review_count()
        if row == self.types.currentRow():
            self.show_type(row)

    def set_all_types(self, include: bool) -> None:
        self.types.blockSignals(True)
        for row in range(self.types.count()):
            self.set_include(row, include)
            self.types.item(row).setCheckState(self._state(include))
        self.types.blockSignals(False)
        self.update_review_count()
        self.show_type(self.types.currentRow())

    def set_visible_fields(self, checked: bool) -> None:
        self.fields.blockSignals(True)
        for index in range(self.fields.count()):
            item = self.fields.item(index)
            if not item.isHidden():
                item.setCheckState(self._state(checked))
        self.fields.blockSignals(False)
        self.update_choice("flds", self.fields)

    def update_choice(self, group: str, widget: QListWidget) -> None:
        mid = str(self.models[self.types.currentRow()]["id"])
        selected = []
        for index in range(widget.count()):
            item = widget.item(index)
            if item.checkState() == Qt.CheckState.Checked:
                selected.append(item.data(Qt.ItemDataRole.UserRole))
        self.choices[mid][group] = selected
        self.update_count()

    def update_count(self) -> None:
        mid = str(self.models[self.types.currentRow()]["id"])
        self.count.setText(
            t(
                "campaign-selected",
                selected=len(self.choices[mid]["flds"]),
                total=self.fields.count(),
            )
        )

    def accept(self) -> None:
        if self.mw.pm.profile is self.profile:
            save_sharing(
                self.profile,
                self.models,
                self.deck_list,
                self.choices,
                self.checked_deck_ids(),
            )
            self.mw.pm.save()
        super().accept()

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
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
)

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
    QListWidget,
    QListWidgetItem,
    QLocale,
    QMenu,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSize,
    QStyle,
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
    CONSENT_ACCEPTED,
    CONSENT_TEXT_VERSION,
    NOTICE_SEEN,
    SHARED_DECKS,
    SHARING,
    current_deck_ids,
    describe_sharing,
    included_notetypes,
    needs_public_notice,
    review_counts,
    save_sharing,
)
from .upload import ignore_netrc

if TYPE_CHECKING:
    from aqt.main import AnkiQt

CAMPAIGN_PAGE = "https://jschoreels.github.io/anki-rwkv/donations.html"
STATUS_URL = "https://jschoreels.github.io/anki-rwkv/data/donations.json"
AUTO_UPLOAD = "donationCampaignAutomaticUpload"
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
        # A due invitation already explains the change. Otherwise show a
        # local notice after sync, without contacting the upload service.
        if profile_ready is not None:
            profile_ready.add_done_callback(
                lambda _: mw.progress.single_shot(0, lambda: _notice(mw, profile))
            )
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
            # An automatic upload waits until the donor has seen the current
            # wording in the invitation, whatever they answered. This covers
            # the 26.11.30 donors, who were told uploads stay private, and
            # any later change of the publication wording.
            scheduled = (
                not manual
                and profile.get(AUTO_UPLOAD) is True
                and profile.get(CONSENT_ACCEPTED) == CONSENT_TEXT_VERSION
            )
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


def _notice(mw: AnkiQt, profile: Dict[str, Any]) -> None:
    if (
        _open_profile is not profile
        or mw.pm.profile is not profile
        or not mw.isEnabled()
        or mw.state != "deckBrowser"
        or not needs_public_notice(profile, existing_collection_id(mw.col))
    ):
        return
    profile[NOTICE_SEEN] = CONSENT_TEXT_VERSION
    mw.pm.save()
    show_info(
        t(
            "campaign-public-notice",
            menu=t("campaign-helper-submenu"),
            upload=t("campaign-upload"),
        ),
        parent=mw,
    )


def _when_deck_browser_shown(mw: AnkiQt, callback: Callable[[], None]) -> None:
    def on_state(new_state: str, _old_state: str) -> None:
        if new_state == "deckBrowser":
            # Removing a hook while Anki runs the hook list skips the next one.
            def run() -> None:
                gui_hooks.state_did_change.remove(on_state)
                callback()

            mw.progress.single_shot(0, run)

    gui_hooks.state_did_change.append(on_state)


class _ScrollArea(QScrollArea):
    def sizeHint(self) -> QSize:
        # QScrollArea caps its hint at a few dozen lines; the dialog's natural
        # width comes from the content's own hint instead.
        widget = self.widget()
        return widget.sizeHint() if widget is not None else super().sizeHint()


class CampaignDialog(QDialog):
    STOP_REMINDERS = 2

    def __init__(self, mw: AnkiQt, body: str, action: str) -> None:
        super().__init__(mw)
        self.mw = mw
        self.setWindowTitle(f"{t('fsrs-helper')}: {t('campaign-title')}")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        # The content scrolls on short screens; the buttons stay below it.
        outer = QVBoxLayout(self)
        margins = outer.contentsMargins()
        spacing = outer.spacing()
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = _ScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        # Else it takes the initial focus that QDialog gives the default button.
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        inner = QWidget()
        inner.setAutoFillBackground(False)
        # Callers lay out and space the content through this layout, which
        # starts with the margins and spacing the dialog's own layout has.
        self.content = QVBoxLayout(inner)
        self.content.setContentsMargins(margins)
        self.content.setSpacing(spacing)
        self.scroll.setWidget(inner)
        outer.addWidget(self.scroll)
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

    def add_details(self, title: str, *widgets: QWidget) -> QToolButton:
        button = QToolButton()
        button.setText(title)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        button.setStyleSheet(
            "QToolButton { background: transparent; border: 1px solid transparent; border-radius: 3px; }"
            "QToolButton:focus { border-color: palette(highlight); }"
        )
        button.setArrowType(Qt.ArrowType.RightArrow)
        button.setCheckable(True)
        self.content.addWidget(button, 0, Qt.AlignmentFlag.AlignLeft)
        for widget in widgets:
            widget.hide()
            self.content.addWidget(widget)

        def toggle(expanded: bool) -> None:
            button.setArrowType(
                Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
            )
            for widget in widgets:
                widget.setVisible(expanded)
            self.fit_to_content()

        qconnect(button.toggled, toggle)
        return button

    def _max_height(self) -> int:
        return self.screen().availableGeometry().height() * 9 // 10

    def fit_to_content(self) -> None:
        # adjustSize alone leaves word-wrapped labels in nested layouts short
        # of the height they need at the final width, cutting off their last
        # line, so size the content by its height for that width. Changes
        # inside the scroll area don't reach the outer layout's cached hint
        # on their own.
        self.scroll.updateGeometry()
        self.adjustSize()
        width = max(self.width(), self.content.minimumSize().width())
        # The buttons, their spacing and the bottom margin.
        below = self.layout().sizeHint().height() - self.scroll.sizeHint().height()
        height = self.content.totalHeightForWidth(width) + below
        if height > self._max_height():
            height = self._max_height()
            bar = self.scroll.verticalScrollBar()
            transient = QStyle.StyleHint.SH_ScrollBar_Transient
            if not bar.style().styleHint(transient, None, bar):
                # Widen by a scroll bar that takes room, so the content
                # keeps its width; an overlay one (macOS) takes none.
                width += bar.sizeHint().width()
        self.resize(width, height)

    def ask(self) -> bool:
        # Line the buttons up with the content, as when they were part of it.
        margins = self.content.contentsMargins()
        self.buttons.setContentsMargins(margins.left(), 0, margins.right(), 0)
        outer = self.layout()
        outer.setContentsMargins(0, 0, 0, margins.bottom())
        outer.setSpacing(self.content.spacing())
        outer.addWidget(self.buttons)
        margins.setBottom(0)
        self.content.setContentsMargins(margins)
        self.fit_to_content()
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


def _wrapped(text: str, indent: int = 0) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setContentsMargins(indent, 0, 0, 0)
    return label


def _invite(mw: AnkiQt, campaign: Campaign) -> None:
    status = ""
    if campaign.totals is not None:
        donors, reviews = campaign.totals
        status = (
            escape(
                t(
                    "campaign-status",
                    donors_formatted=QLocale().toString(donors),
                    reviews_formatted=QLocale().toString(reviews),
                )
            )
            + " &nbsp; · &nbsp; "
        )
    dialog = CampaignDialog(
        mw,
        f"<h2>{escape(t('campaign-heading'))}</h2>"
        f"{escape(t('campaign-invitation'))}<br>"
        f"{status}{_link(CAMPAIGN_PAGE, t('campaign-details') + ' ↗')}",
        t("campaign-upload"),
    )
    # Highlight the action without making Enter start an upload.
    dialog.proceed.setStyleSheet(
        "QPushButton:enabled { background: palette(highlight); color: palette(highlighted-text);"
        " border: 1px solid palette(highlight); border-radius: 4px; padding: 5px 12px; font-weight: bold; }"
        "QPushButton:focus { border-color: palette(text); }"
        "QPushButton:pressed { background: palette(mid); color: palette(text); }"
    )
    dialog.setMinimumWidth(580)
    dialog.content.setContentsMargins(22, 18, 22, 16)
    dialog.content.setSpacing(8)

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
    details.addWidget(_wrapped(t("campaign-summary-short")))
    selection = QHBoxLayout()
    details.addLayout(selection)
    sharing = QLabel()
    sharing.setObjectName("campaignSharingState")
    sharing.setTextFormat(Qt.TextFormat.PlainText)
    sharing.setWordWrap(True)
    selection.addWidget(sharing, 1)

    def show_sharing() -> None:
        sharing.setText(describe_sharing(mw.col, mw.pm.profile, t))

    def edit_sharing() -> None:
        if SharingDialog(mw, dialog).exec() == QDialog.DialogCode.Accepted:
            show_sharing()

    show_sharing()
    preferences = QPushButton(t("campaign-preferences"))
    preferences.setAutoDefault(False)
    selection.addWidget(preferences)
    qconnect(preferences.clicked, edit_sharing)
    dialog.content.addWidget(group)
    monthly = QCheckBox(t("campaign-monthly"))
    dialog.content.addWidget(monthly)
    dialog.content.addWidget(_wrapped(t("campaign-monthly-short"), 22))
    automatic = mw.pm.profile.get(AUTO_UPLOAD) is True
    monthly.setChecked(automatic)

    def choose(checked: bool) -> None:
        nonlocal automatic
        automatic = checked

    qconnect(monthly.toggled, choose)
    # A different device may have changed the donor's permissions. Never
    # infer an answer from a local preference or a previous upload.
    dialog.content.addWidget(QLabel(f"<b>{escape(t('campaign-public-title'))}</b>"))
    publish: Optional[bool] = None

    def choose_public(answer: Optional[bool]) -> None:
        nonlocal publish
        publish = answer
        # Show the full scope and timing before a change can be submitted.
        if answer is not None:
            privacy_button.setChecked(True)

    for key, answer in (
        ("campaign-public-keep", None),
        ("campaign-public-allow", True),
        ("campaign-public-withdraw", False),
    ):
        option = QRadioButton(t(key))
        option.setChecked(answer is None)
        qconnect(
            option.clicked, lambda _checked=False, value=answer: choose_public(value)
        )
        dialog.content.addWidget(option)
    dialog.content.addWidget(_wrapped(t("campaign-public-risk"), 22))
    privacy: List[QWidget] = [_wrapped(t("campaign-public-v5-help"), 22)]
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
        id_label.setWordWrap(True)
        id_label.setTextFormat(Qt.TextFormat.PlainText)
        id_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        id_line.addWidget(id_label)
        id_copy = QPushButton(t("campaign-id-copy"))
        id_copy.setObjectName("campaignIdCopy")
        id_copy.setAutoDefault(False)
        qconnect(id_copy.clicked, lambda: QApplication.clipboard().setText(campaign_id))
        id_line.addWidget(id_copy)
        id_line.addStretch()
        id_layout.addLayout(id_line)
        id_help = QLabel(t("campaign-id-help"))
        id_help.setObjectName("campaignIdHelp")
        id_help.setWordWrap(True)
        id_layout.addWidget(id_help)
        privacy.append(id_row)
    privacy_button = dialog.add_details(t("campaign-privacy"), *privacy)
    dialog.add_details(
        t("campaign-transfer"),
        _wrapped(t("campaign-summary"), 22),
        _wrapped(t("campaign-consent"), 22),
        _wrapped(t("campaign-monthly-help"), 22),
    )
    mw.pm.profile[NOTICE_SEEN] = CONSENT_TEXT_VERSION
    if dialog.ask():
        if not automatic:
            mw.pm.profile.pop(AUTO_UPLOAD, None)
            mw.pm.profile.pop(RELAY_CONSENT, None)
        # Stored before the upload, so later scheduled uploads may proceed.
        mw.pm.profile[CONSENT_ACCEPTED] = CONSENT_TEXT_VERSION
        from . import transfer

        transfer.prepare(mw, automatic=automatic, public_sharing=publish)


class SharingDialog(QDialog):
    def __init__(self, mw: AnkiQt, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.mw = mw
        self.profile = mw.pm.profile
        self.models = sorted(mw.col.models.all(), key=lambda m: m["name"].casefold())
        included = included_notetypes(self.models, self.profile.get(SHARING))
        self.setWindowTitle(f"{t('fsrs-helper')}: {t('campaign-preferences')}")
        self.resize(460, 600)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(14)
        lists = QVBoxLayout()
        layout.addLayout(lists, 1)
        lists.setSpacing(8)
        decks = self.deck_list = mw.col.decks.all_names_and_ids(include_filtered=False)
        selected_decks = current_deck_ids(decks, self.profile.get(SHARED_DECKS))
        self.review_groups: Optional[Sequence[Sequence[int]]] = None
        deck_label = tr.actions_decks()
        lists.addWidget(QLabel(deck_label))
        self.decks = QListWidget()
        self.decks.setAccessibleName(deck_label)
        for deck in decks:
            entry = QListWidgetItem(deck.name)
            entry.setData(Qt.ItemDataRole.UserRole, deck.id)
            entry.setCheckState(self._state(deck.id in selected_decks))
            self.decks.addItem(entry)
        lists.addWidget(self.decks)
        deck_buttons = QHBoxLayout()
        lists.addLayout(deck_buttons)
        include_decks = self._button(
            t("campaign-include-all"), deck_label, deck_buttons
        )
        exclude_decks = self._button(
            t("campaign-exclude-all"), deck_label, deck_buttons
        )
        qconnect(include_decks.clicked, lambda: self.set_all(self.decks, True))
        qconnect(exclude_decks.clicked, lambda: self.set_all(self.decks, False))
        qconnect(self.decks.itemChanged, self.update_review_count)
        lists.addWidget(QLabel(t("campaign-note-types")))
        self.types = QListWidget()
        self.types.setAccessibleName(t("campaign-note-types"))
        for model in self.models:
            entry = QListWidgetItem(model["name"])
            entry.setFlags(entry.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            entry.setData(Qt.ItemDataRole.UserRole, model["id"])
            entry.setCheckState(self._state(model["id"] in included))
            self.types.addItem(entry)
        lists.addWidget(self.types)
        type_buttons = QHBoxLayout()
        lists.addLayout(type_buttons)
        self.include_types = self._button(
            t("campaign-include-all"), t("campaign-note-types"), type_buttons
        )
        self.exclude_types = self._button(
            t("campaign-exclude-all"), t("campaign-note-types"), type_buttons
        )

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
        qconnect(self.types.itemChanged, self.update_review_count)
        qconnect(self.include_types.clicked, lambda: self.set_all(self.types, True))
        qconnect(self.exclude_types.clicked, lambda: self.set_all(self.types, False))
        self.decks.setFocus()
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

    def update_review_count(self, *_: Any) -> None:
        if self.review_groups is None:
            return
        selected_decks = self.checked_ids(self.decks)
        selected_types = self.checked_ids(self.types)
        total = sum(
            reviews
            for home_deck_id, notetype_id, reviews in self.review_groups
            if home_deck_id in selected_decks and notetype_id in selected_types
        )
        self.reviews.setText(t("campaign-reviews-included", reviews=total))

    @staticmethod
    def checked_ids(widget: QListWidget) -> Set[int]:
        checked = set()
        for row in range(widget.count()):
            item = widget.item(row)
            if item.checkState() == Qt.CheckState.Checked:
                checked.add(item.data(Qt.ItemDataRole.UserRole))
        return checked

    def set_all(self, widget: QListWidget, checked: bool) -> None:
        widget.blockSignals(True)
        for row in range(widget.count()):
            widget.item(row).setCheckState(self._state(checked))
        widget.blockSignals(False)
        self.update_review_count()

    def accept(self) -> None:
        if self.mw.pm.profile is self.profile:
            save_sharing(
                self.profile,
                self.models,
                self.deck_list,
                self.checked_ids(self.types),
                self.checked_ids(self.decks),
            )
            self.mw.pm.save()
        super().accept()

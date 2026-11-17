import random
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Dict, List

from anki.cards import Card, FSRSMemoryState
from anki.decks import DeckManager
from anki.stats import (
    CARD_TYPE_REV,
    QUEUE_TYPE_NEW,
    QUEUE_TYPE_PREVIEW,
    QUEUE_TYPE_SUSPENDED,
)
from anki.utils import ids2str, point_version
from aqt import QAction, browser
from aqt.gui_hooks import browser_menus_did_init
from aqt.qt import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QFrame,
    Qt,
)
from aqt.utils import tooltip

from ..configuration import Config
from ..i18n import t
from ..utils import *
from .disperse_siblings import disperse_siblings


def check_review_distribution(actual_reviews: List[int], percentages: List[float]):
    easy_days_modifier = []
    percentages = [p if p != 0 else 0.0001 for p in percentages]
    possible_days_cnt = len(actual_reviews)
    if possible_days_cnt <= 1:
        return [1] * possible_days_cnt
    total_review_count = sum(actual_reviews)
    for p, review_count in zip(percentages, actual_reviews):
        if p == 1:
            easy_days_modifier.append(1)
        elif p == 0.0001:
            easy_days_modifier.append(0)
        else:
            other_days_count_total = total_review_count - review_count
            other_days_p_total = sum(percentages) - p
            if review_count / p >= other_days_count_total / other_days_p_total:
                easy_days_modifier.append(0)
            else:
                easy_days_modifier.append(1)
    return easy_days_modifier


class FSRS:
    reschedule_threshold: float
    maximum_interval: int
    desired_retention: float
    easy_specific_due_dates: List[int]
    due_cnt_per_day_per_preset: Dict[int, Dict[int, int]]
    due_today_per_preset: Dict[int, int]
    reviewed_today_per_preset: Dict[int, int]
    card: Card
    apply_easy_days: bool
    current_date: date
    today: int
    did: int
    did_to_preset_id: Dict[int, int]
    preset_id_to_easy_days_percentages: Dict[int, List[float]]
    load_balancer_enabled: bool

    def __init__(self) -> None:
        self.reschedule_threshold = 0
        self.maximum_interval = 36500
        self.desired_retention = 0.9
        self.easy_specific_due_dates = []
        self.apply_easy_days = False
        self.current_date = sched_current_date()
        self.today = mw.col.sched.today
        self.DM = DeckManager(mw.col)

        # Version-specific load balancer check
        anki_version = point_version()
        if anki_version >= 250500:  # 25.05+
            self.load_balancer_enabled = mw.col._get_load_balancer_enabled()
        elif anki_version >= 241100:  # 24.11+
            self.load_balancer_enabled = mw.col._get_enable_load_balancer()
        else:  # Older versions
            self.load_balancer_enabled = False

    def set_load_balance(self):
        true_due = "CASE WHEN odid==0 THEN due ELSE odue END"
        original_did = "CASE WHEN odid==0 THEN did ELSE odid END"

        deck_stats = mw.col.db.all(f"""SELECT {original_did}, {true_due}, count()
                FROM cards
                WHERE type = 2
                AND queue != -1
                GROUP BY {original_did}, {true_due}""")

        self.due_cnt_per_day_per_preset = defaultdict(lambda: defaultdict(int))
        self.did_to_preset_id = {}
        self.preset_id_to_easy_days_percentages = {}

        for did, due_date, count in deck_stats:
            preset_id = self.DM.config_dict_for_deck_id(did)["id"]
            self.due_cnt_per_day_per_preset[preset_id][due_date] += count
            self.did_to_preset_id[did] = preset_id
            self.preset_id_to_easy_days_percentages[preset_id] = (
                self.DM.config_dict_for_deck_id(did).get("easyDaysPercentages", [])
            )

        self.due_today_per_preset = defaultdict(
            int,
            {
                preset_id: sum(
                    due_cnt for due, due_cnt in config_dues.items() if due <= self.today
                )
                for preset_id, config_dues in self.due_cnt_per_day_per_preset.items()
            },
        )

        reviewed_stats = mw.col.db.all(
            f"""SELECT {original_did}, count(distinct revlog.cid)
                FROM revlog
                JOIN cards ON revlog.cid = cards.id
                WHERE revlog.ease > 0
                AND (revlog.type < 3 OR revlog.factor != 0)
                AND revlog.id/1000 >= {mw.col.sched.day_cutoff - 86400}
                GROUP BY {original_did}
            """
        )

        self.reviewed_today_per_preset = defaultdict(int)

        for did, count in reviewed_stats:
            preset_id = self.DM.config_dict_for_deck_id(did)["id"]
            self.reviewed_today_per_preset[preset_id] += count

    @property
    def preset_id(self):
        return self.did_to_preset_id[self.did]

    @property
    def due_cnt_per_day(self):
        return self.due_cnt_per_day_per_preset[self.preset_id]

    def update_due_cnt_per_day(self, due_before: int, due_after: int):
        self.due_cnt_per_day_per_preset[self.preset_id][due_before] -= 1
        self.due_cnt_per_day_per_preset[self.preset_id][due_after] += 1
        if due_before <= self.today and due_after > self.today:
            self.due_today -= 1
        if due_before > self.today and due_after <= self.today:
            self.due_today += 1

    @property
    def due_today(self):
        return self.due_today_per_preset[self.preset_id]

    @due_today.setter
    def due_today(self, value):
        self.due_today_per_preset[self.preset_id] = value

    @property
    def reviewed_today(self):
        return self.reviewed_today_per_preset[self.preset_id]

    @property
    def easy_days_review_ratio_list(self):
        easy_days_percentages = self.preset_id_to_easy_days_percentages[self.preset_id]
        return easy_days_percentages if easy_days_percentages else [1] * 7

    def set_fuzz_factor(self, cid: int, reps: int):
        random.seed(rotate_number_by_k(cid, 8) + reps)
        self.fuzz_factor = random.random()

    def load_balance(
        self,
        possible_intervals: List[int],
        review_cnts: List[int],
        last_review: int,
    ):
        weights = [
            1 if r == 0 else (1 / (r**2.15)) * (1 / (delta_t**3))
            for r, delta_t in zip(review_cnts, possible_intervals)
        ]

        possible_dates = [
            self.current_date + timedelta(days=(last_review + i - self.today))
            for i in possible_intervals
        ]
        weekdays = [date.weekday() for date in possible_dates]

        easy_days_modifier = check_review_distribution(
            review_cnts, [self.easy_days_review_ratio_list[wd] for wd in weekdays]
        )
        for idx, ivl in enumerate(possible_intervals):
            if last_review + ivl in self.easy_specific_due_dates:
                easy_days_modifier[idx] = 0
        final_weights = [w * m for w, m in zip(weights, easy_days_modifier)]

        if sum(final_weights) > 0:
            return random.choices(possible_intervals, weights=final_weights)[0]
        else:
            return random.choices(possible_intervals, weights=weights)[0]

    def apply_fuzz(self, ivl):
        if ivl < 2.5:
            return ivl

        if not self.load_balancer_enabled and not self.easy_specific_due_dates:
            return ivl + mw.col.fuzz_delta(self.card.id, ivl)

        last_review, last_interval = get_last_review_date_and_interval(self.card)
        min_ivl, max_ivl = get_fuzz_range(ivl, last_interval, self.maximum_interval)

        # Load balance
        due = self.card.odue if self.card.odid else self.card.due

        if self.apply_easy_days:
            if due > last_review + max_ivl + 2:
                current_ivl = due - last_review
                min_ivl, max_ivl = get_fuzz_range(
                    current_ivl, last_interval, current_ivl
                )

        if last_review + max_ivl < self.today:
            return min(ivl, max_ivl)

        min_ivl = max(min_ivl, self.today - last_review)

        possible_intervals = list(range(min_ivl, max_ivl + 1))
        review_cnts = []
        for i in possible_intervals:
            check_due = last_review + i
            if check_due > self.today:
                review_cnts.append(self.due_cnt_per_day[check_due])
            else:
                review_cnts.append(self.due_today + self.reviewed_today)

        best_ivl = self.load_balance(
            possible_intervals,
            review_cnts,
            last_review,
        )
        return best_ivl

    def fuzzed_next_interval(self, stability, decay):
        new_interval = next_interval(stability, self.desired_retention, decay)
        return self.apply_fuzz(new_interval)

    def set_card(self, card: Card):
        self.card = card


def reschedule(
    did,
    recent=False,
    filter_flag=False,
    filtered_cids={},
    easy_specific_due_dates=[],
    apply_easy_days=False,
    auto_reschedule=False,
    skip_due_today=False,
):
    if not mw.col.get_config("fsrs"):
        tooltip(t("enable-fsrs-warning"))
        return None

    if not auto_reschedule and not apply_easy_days and not easy_specific_due_dates:
        return run_reschedule_with_bilan(
            did=did,
            recent=recent,
            filter_flag=filter_flag,
            filtered_cids=filtered_cids,
            skip_due_today=skip_due_today,
        )

    start_time = time.time()

    def on_done(future):
        config = Config()
        config.load()
        if config.auto_disperse_after_reschedule:
            _, finish_text, filtered_nid_string = future.result()
            mw.progress.finish()
            mw.reset()
            disperse_siblings(did, True, filtered_nid_string, finish_text)
        else:
            _, finish_text = future.result()
            mw.progress.finish()
            tooltip(
                t(
                    "reschedule-done-in-seconds",
                    result=finish_text,
                    seconds=f"{time.time() - start_time:.2f}",
                )
            )
            mw.reset()

    fut = mw.taskman.run_in_background(
        lambda: reschedule_background(
            did,
            recent,
            filter_flag,
            filtered_cids,
            easy_specific_due_dates,
            apply_easy_days,
            auto_reschedule,
            skip_due_today,
        ),
        on_done,
    )

    return fut


class RescheduleBilanDialog(QDialog):
    def __init__(self, parent, stats: dict):
        super().__init__(parent)
        self.stats = stats
        self.setWindowTitle(t("reschedule-bilan-title"))
        self.setMinimumWidth(560)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setup_ui()

    def setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(14)
        layout.setContentsMargins(22, 20, 22, 20)

        # En-tête
        title_label = QLabel(t("reschedule-bilan-title"))
        title_label.setStyleSheet("font-size: 15px; font-weight: 600;")
        layout.addWidget(title_label)

        deck_info = QLabel(
            t(
                "reschedule-bilan-deck",
                deck=self.stats["deck_name"],
                retention=f"{self.stats['retention'] * 100:.1f}",
            )
        )
        deck_info.setStyleSheet("color: #718096; font-size: 12px;")
        layout.addWidget(deck_info)

        # Règle explicative
        rule_frame = QFrame()
        rule_frame.setFrameShape(QFrame.Shape.StyledPanel)
        rule_frame.setStyleSheet(
            "QFrame { border: 1px solid rgba(128, 128, 128, 0.25); border-radius: 6px; padding: 10px; background: rgba(128, 128, 128, 0.05); }"
        )
        rule_layout = QVBoxLayout(rule_frame)
        rule_layout.setContentsMargins(6, 6, 6, 6)
        rule_layout.setSpacing(3)

        skip_due_today = self.stats.get("skip_due_today", True)
        rule_title = QLabel(t("reschedule-bilan-rule-title"))
        rule_title.setStyleSheet("font-weight: 600; font-size: 11px;")
        rule_desc_key = (
            "reschedule-bilan-rule-desc"
            if skip_due_today
            else "reschedule-bilan-rule-desc-standard"
        )
        rule_text = QLabel(t(rule_desc_key))
        rule_text.setWordWrap(True)
        rule_text.setStyleSheet("font-size: 11px; line-height: 1.3;")
        rule_layout.addWidget(rule_title)
        rule_layout.addWidget(rule_text)
        layout.addWidget(rule_frame)

        # Tableau des métriques
        metrics_frame = QFrame()
        metrics_frame.setFrameShape(QFrame.Shape.StyledPanel)
        metrics_frame.setStyleSheet(
            "QFrame { border: 1px solid rgba(128, 128, 128, 0.2); border-radius: 6px; padding: 12px; }"
        )
        metrics_layout = QVBoxLayout(metrics_frame)
        metrics_layout.setContentsMargins(6, 6, 6, 6)
        metrics_layout.setSpacing(8)

        def add_metric_row(label_text, value_text, is_bold=False, indent=False):
            row = QHBoxLayout()
            prefix = "    " if indent else ""
            lbl = QLabel(prefix + label_text)
            val = QLabel(str(value_text))
            val.setAlignment(Qt.AlignmentFlag.AlignRight)
            if is_bold:
                lbl.setStyleSheet("font-weight: 600;")
                val.setStyleSheet("font-weight: 600;")
            elif indent:
                lbl.setStyleSheet("color: #718096; font-size: 11px;")
                val.setStyleSheet("color: #718096; font-size: 11px;")
            row.addWidget(lbl)
            row.addStretch()
            row.addWidget(val)
            metrics_layout.addLayout(row)

        add_metric_row(t("reschedule-bilan-total-examined"), self.stats["total_cnt"], is_bold=True)
        if skip_due_today:
            add_metric_row(t("reschedule-bilan-eligible-total"), self.stats["rescheduled_total"], is_bold=True)
            add_metric_row(t("reschedule-bilan-future-pushed"), self.stats["future_pushed"], indent=True)
            add_metric_row(t("reschedule-bilan-today-postponed"), self.stats["today_postponed"], indent=True)

            add_metric_row(t("reschedule-bilan-preserved-total"), self.stats["preserved_total"], is_bold=True)
            add_metric_row(t("reschedule-bilan-preserved-closer"), self.stats["preserved_closer"], indent=True)
            add_metric_row(t("reschedule-bilan-preserved-today"), self.stats["preserved_today"], indent=True)
        else:
            add_metric_row(
                t("reschedule-bilan-eligible-total-standard"),
                self.stats["rescheduled_total"],
                is_bold=True,
            )
            add_metric_row(t("reschedule-bilan-future-pushed"), self.stats["future_pushed"], indent=True)
            add_metric_row(t("reschedule-bilan-today-postponed"), self.stats["today_postponed"], indent=True)
            add_metric_row(t("reschedule-bilan-pulled-closer"), self.stats["pulled_closer"], indent=True)
            add_metric_row(t("reschedule-bilan-added-today"), self.stats["added_today"], indent=True)
            add_metric_row(
                t("reschedule-bilan-kept-today-rescheduled"),
                self.stats["kept_today_rescheduled"],
                indent=True,
            )
            add_metric_row(
                t("reschedule-bilan-unchanged-total"),
                self.stats["unchanged_total"],
                is_bold=True,
            )

        layout.addWidget(metrics_frame)

        # Impact sur aujourd'hui
        impact_frame = QFrame()
        impact_frame.setFrameShape(QFrame.Shape.StyledPanel)
        impact_frame.setStyleSheet(
            "QFrame { border: 1px solid rgba(128, 128, 128, 0.2); border-radius: 6px; padding: 10px; background: rgba(128, 128, 128, 0.03); }"
        )
        impact_layout = QVBoxLayout(impact_frame)
        impact_layout.setContentsMargins(6, 6, 6, 6)
        impact_layout.setSpacing(4)

        impact_title = QLabel(t("reschedule-bilan-impact-title"))
        impact_title.setStyleSheet("font-weight: 600; font-size: 11px;")
        impact_layout.addWidget(impact_title)

        before = self.stats["workload_today_before"]
        after = self.stats["workload_today_after"]
        if after < before:
            queue_text = t(
                "reschedule-bilan-impact-queue-reduced",
                before=before,
                after=after,
                count=before - after,
            )
        elif after > before:
            queue_text = t(
                "reschedule-bilan-impact-queue-increased",
                before=before,
                after=after,
                diff=after - before,
            )
        else:
            queue_text = t(
                "reschedule-bilan-impact-queue-intact",
                count=before,
            )

        if skip_due_today:
            added_line = t("reschedule-bilan-impact-added")
        else:
            added_line = t(
                "reschedule-bilan-impact-added-count",
                count=self.stats["added_today"],
            )

        impact_text = f"• {added_line}\n• {queue_text}"
        impact_desc = QLabel(impact_text)
        impact_desc.setStyleSheet("font-size: 11px;")
        impact_layout.addWidget(impact_desc)
        layout.addWidget(impact_frame)

        # Boutons d'action
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(10)
        btn_layout.addStretch()

        self.btn_cancel = QPushButton(t("reschedule-bilan-cancel"))
        self.btn_cancel.clicked.connect(self.reject)
        btn_layout.addWidget(self.btn_cancel)

        self.btn_confirm = QPushButton(t("reschedule-bilan-confirm"))
        self.btn_confirm.setDefault(True)
        self.btn_confirm.setStyleSheet("font-weight: 600; padding: 6px 14px;")
        self.btn_confirm.clicked.connect(self.accept)
        btn_layout.addWidget(self.btn_confirm)

        layout.addLayout(btn_layout)


def reschedule_simulation_background(
    did=None,
    recent=False,
    filter_flag=False,
    filtered_cids=None,
    skip_due_today=False,
):
    config = Config()
    config.load()

    fsrs = FSRS()
    fsrs.reschedule_threshold = config.reschedule_threshold
    did_query = None
    if did is not None:
        did_list = ids2str(fsrs.DM.deck_and_child_ids(did))
        did_query = f"AND did IN {did_list}"

    if fsrs.load_balancer_enabled:
        fsrs.set_load_balance()
        for easy_date_str in config.easy_dates:
            easy_date = datetime.strptime(easy_date_str, "%Y-%m-%d").date()
            specific_due = fsrs.today + (easy_date - fsrs.current_date).days
            if specific_due not in fsrs.easy_specific_due_dates:
                fsrs.easy_specific_due_dates.append(specific_due)

    recent_query = ""
    if recent:
        today_cutoff = mw.col.sched.day_cutoff
        day_before_cutoff = today_cutoff - (config.days_to_reschedule + 1) * 86400
        recent_query = f"""AND id IN
            (
                SELECT cid
                FROM revlog
                WHERE id >= {day_before_cutoff * 1000}
                AND ease > 0
                AND (type < 3 OR factor != 0)
            )
            """

    filter_query = ""
    if filter_flag or filtered_cids:
        filter_query = f"AND id IN {ids2str(filtered_cids or [])}"

    skip_query = (
        """
            AND id NOT IN (
                SELECT cid
                FROM revlog
                GROUP BY cid
                HAVING MAX(CASE WHEN type = 4 THEN id ELSE NULL END) = MAX(id)
            )
        """
        if not config.reschedule_set_due_date
        else ""
    )

    cid_did_nid = mw.col.db.all(f"""
        SELECT
            id,
            CASE WHEN odid==0
            THEN did
            ELSE odid
            END,
            nid
        FROM cards
        WHERE queue NOT IN ({QUEUE_TYPE_SUSPENDED}, {QUEUE_TYPE_NEW}, {QUEUE_TYPE_PREVIEW})
        AND type = {CARD_TYPE_REV}
        {did_query if did_query is not None else ""}
        {recent_query}
        {filter_query}
        {skip_query}
        ORDER BY ivl
    """)

    deck_name = t("reschedule-bilan-all-decks")
    desired_retention_val = 0.9
    if did is not None:
        deck_name = mw.col.decks.name(did)
        desired_retention_val = get_dr(fsrs.DM, did)
    elif cid_did_nid:
        desired_retention_val = get_dr(fsrs.DM, cid_did_nid[0][1])

    total_cnt = len(cid_did_nid)
    today = fsrs.today

    cards = map(
        lambda x: (
            x
            + [
                get_dr(fsrs.DM, x[1]),
                fsrs.DM.config_dict_for_deck_id(x[1])["rev"]["maxIvl"],
            ]
        ),
        cid_did_nid,
    )

    cards_to_update = []
    filtered_nids = set()

    future_pushed = 0
    today_postponed = 0
    preserved_closer = 0
    preserved_today = 0
    pulled_closer = 0
    added_today = 0
    kept_today_rescheduled = 0
    unchanged_total = 0
    workload_today_before = 0

    for (cid, card_did, nid, desired_retention, maximum_interval) in cards:
        card = mw.col.get_card(cid)
        due_before = card.odue if card.odid else card.due
        is_due_today_before = (due_before <= today)
        if is_due_today_before:
            workload_today_before += 1

        if filter_flag or skip_due_today:
            memory_state = mw.col.compute_memory_state(cid)
            if not memory_state or memory_state.stability is None or memory_state.difficulty is None:
                continue
            s = memory_state.stability
            d = memory_state.difficulty
            card.memory_state = FSRSMemoryState(stability=s, difficulty=d)
            if hasattr(memory_state, "decay") and hasattr(card, "decay"):
                card.decay = memory_state.decay
        elif card.memory_state:
            memory_state = card.memory_state
            s = memory_state.stability
            d = memory_state.difficulty
        else:
            continue

        decay = get_decay(card)
        fsrs.desired_retention = desired_retention
        fsrs.maximum_interval = maximum_interval
        fsrs.did = card_did
        fsrs.set_card(card)
        fsrs.set_fuzz_factor(cid, card.reps)
        card.desired_retention = fsrs.desired_retention

        if not skip_due_today and fsrs.reschedule_threshold > 0:
            dr = fsrs.desired_retention
            odds = dr / (1 - dr)

            odds_lower = (1 - fsrs.reschedule_threshold) * odds
            dr_lower = odds_lower / (odds_lower + 1)
            adjusted_ivl_upper = next_interval(s, dr_lower, -decay)

            odds_upper = (1 + fsrs.reschedule_threshold) * odds
            dr_upper = odds_upper / (odds_upper + 1)
            adjusted_ivl_lower = next_interval(s, dr_upper, -decay)

            if card.ivl >= adjusted_ivl_lower and card.ivl <= adjusted_ivl_upper:
                unchanged_total += 1
                continue

        new_ivl = fsrs.fuzzed_next_interval(s, -decay)
        new_ivl = max(new_ivl, 1)

        last_review_date, _ = get_last_review_date_and_interval(card)
        new_due = last_review_date + new_ivl

        if skip_due_today:
            is_further = (new_due > due_before)
            is_postponed_beyond_today = (new_due > today)

            if is_further and is_postponed_beyond_today:
                if is_due_today_before:
                    today_postponed += 1
                else:
                    future_pushed += 1

                card.ivl = new_ivl
                if card.odid:
                    card.odue = new_due if new_due != 0 else 1
                else:
                    card.due = new_due
                write_custom_data(card, "v", "reschedule")
                if fsrs.load_balancer_enabled or fsrs.easy_specific_due_dates:
                    fsrs.update_due_cnt_per_day(due_before, new_due)

                cards_to_update.append(card)
                filtered_nids.add(nid)
            else:
                if is_due_today_before:
                    preserved_today += 1
                else:
                    preserved_closer += 1
        else:
            card = update_card_due_ivl(card, new_ivl)
            write_custom_data(card, "v", "reschedule")
            due_after = card.odue if card.odid else card.due
            if fsrs.load_balancer_enabled or fsrs.easy_specific_due_dates:
                fsrs.update_due_cnt_per_day(due_before, due_after)

            if due_after == due_before:
                unchanged_total += 1
                if filter_flag:
                    cards_to_update.append(card)
                continue

            is_due_today_after = (due_after <= today)
            if is_due_today_before:
                if not is_due_today_after:
                    today_postponed += 1
                else:
                    kept_today_rescheduled += 1
            else:
                if is_due_today_after:
                    added_today += 1
                elif due_after > due_before:
                    future_pushed += 1
                else:
                    pulled_closer += 1

            cards_to_update.append(card)
            filtered_nids.add(nid)

    workload_today_after = workload_today_before - today_postponed + added_today
    rescheduled_total = (
        len(cards_to_update)
        if skip_due_today
        else future_pushed + today_postponed + pulled_closer + added_today + kept_today_rescheduled
    )

    stats = {
        "skip_due_today": skip_due_today,
        "deck_name": deck_name,
        "retention": desired_retention_val,
        "total_cnt": total_cnt,
        "rescheduled_total": rescheduled_total,
        "future_pushed": future_pushed,
        "today_postponed": today_postponed,
        "preserved_total": preserved_closer + preserved_today,
        "preserved_closer": preserved_closer,
        "preserved_today": preserved_today,
        "pulled_closer": pulled_closer,
        "added_today": added_today,
        "kept_today_rescheduled": kept_today_rescheduled,
        "unchanged_total": unchanged_total,
        "workload_today_before": workload_today_before,
        "workload_today_after": workload_today_after,
    }

    return stats, cards_to_update, filtered_nids


def apply_reschedule(cards_to_update, filtered_nids, did, stats, start_time):
    config = Config()
    config.load()
    cnt = len(cards_to_update)
    skip_due_today = stats.get("skip_due_today", True)

    undo_title = t("reschedule-bilan-title") if skip_due_today else t("reschedule")
    undo_entry = mw.col.add_custom_undo_entry(undo_title)
    mw.col.update_cards(cards_to_update)
    mw.col.merge_undo_entries(undo_entry)

    finish_text = t("reschedule-result", count=cnt)
    if config.auto_disperse_after_reschedule:
        filtered_nid_string = ids2str(filtered_nids)
        mw.reset()
        disperse_siblings(
            did,
            True,
            filtered_nid_string,
            finish_text,
            skip_due_today=skip_due_today,
        )
    else:
        mw.reset()
        if skip_due_today:
            tooltip(
                t(
                    "reschedule-bilan-done",
                    count=cnt,
                    seconds=f"{time.time() - start_time:.2f}",
                )
            )
        else:
            tooltip(
                t(
                    "reschedule-done-in-seconds",
                    result=finish_text,
                    seconds=f"{time.time() - start_time:.2f}",
                )
            )


def run_reschedule_with_bilan(
    did=None,
    recent=False,
    filter_flag=False,
    filtered_cids=None,
    skip_due_today=False,
):
    if not mw.col.get_config("fsrs"):
        tooltip(t("enable-fsrs-warning"))
        return None

    start_time = time.time()

    def do_dry_run():
        return reschedule_simulation_background(
            did=did,
            recent=recent,
            filter_flag=filter_flag,
            filtered_cids=filtered_cids,
            skip_due_today=skip_due_today,
        )

    def on_simulation_done(future):
        mw.progress.finish()
        try:
            simulation_result = future.result()
        except Exception as e:
            tooltip(f"Error during simulation: {e}")
            return

        if simulation_result is None:
            return

        stats, cards_to_update, filtered_nids = simulation_result
        if stats["rescheduled_total"] == 0:
            none_key = (
                "reschedule-bilan-none-eligible"
                if skip_due_today
                else "reschedule-bilan-none-eligible-standard"
            )
            tooltip(t(none_key, count=stats["total_cnt"]))
            return

        dialog = RescheduleBilanDialog(mw, stats)
        if dialog.exec():
            apply_reschedule(cards_to_update, filtered_nids, did, stats, start_time)
        else:
            tooltip(t("reschedule-bilan-cancelled"))

    mw.progress.start(label=t("reschedule-bilan-calculating"), immediate=True)
    return mw.taskman.run_in_background(do_dry_run, on_simulation_done)


def reschedule_no_backlog(did=None, filtered_cids=None):
    return run_reschedule_with_bilan(
        did=did,
        filter_flag=bool(filtered_cids),
        filtered_cids=filtered_cids,
        skip_due_today=True,
    )


def reschedule_background(
    did,
    recent=False,
    filter_flag=False,
    filtered_cids={},
    easy_specific_due_dates=[],
    apply_easy_days=False,
    auto_reschedule=False,
    skip_due_today=False,
):
    config = Config()
    config.load()

    fsrs = FSRS()
    fsrs.reschedule_threshold = config.reschedule_threshold
    did_query = None
    if did is not None:
        did_list = ids2str(fsrs.DM.deck_and_child_ids(did))
        did_query = f"AND did IN {did_list}"

    fsrs.apply_easy_days = apply_easy_days
    if fsrs.load_balancer_enabled or easy_specific_due_dates:
        fsrs.set_load_balance()
        fsrs.easy_specific_due_dates = list(easy_specific_due_dates)

        for easy_date_str in config.easy_dates:
            easy_date = datetime.strptime(easy_date_str, "%Y-%m-%d").date()
            specific_due = fsrs.today + (easy_date - fsrs.current_date).days
            if specific_due not in fsrs.easy_specific_due_dates:
                fsrs.easy_specific_due_dates.append(specific_due)

    if recent:
        today_cutoff = mw.col.sched.day_cutoff
        day_before_cutoff = today_cutoff - (config.days_to_reschedule + 1) * 86400
        recent_query = f"""AND id IN
            (
                SELECT cid
                FROM revlog
                WHERE id >= {day_before_cutoff * 1000}
                AND ease > 0
                AND (type < 3 OR factor != 0)
            )
            """

    if filter_flag:
        filter_query = f"AND id IN {ids2str(filtered_cids)}"

    skip_query = (
        """
            AND id NOT IN (
                SELECT cid
                FROM revlog
                GROUP BY cid
                HAVING MAX(CASE WHEN type = 4 THEN id ELSE NULL END) = MAX(id)
            )
        """
        if not config.reschedule_set_due_date
        else ""
    )

    cid_did_nid = mw.col.db.all(f"""
        SELECT
            id,
            CASE WHEN odid==0
            THEN did
            ELSE odid
            END,
            nid
        FROM cards
        WHERE queue NOT IN ({QUEUE_TYPE_SUSPENDED}, {QUEUE_TYPE_NEW}, {QUEUE_TYPE_PREVIEW})
        {did_query if did_query is not None else ""}
        {recent_query if recent else ""}
        {filter_query if filter_flag else ""}
        {skip_query}
        ORDER BY ivl
    """)
    total_cnt = len(cid_did_nid)
    mw.taskman.run_on_main(
        lambda: mw.progress.start(
            label=t("reschedule-label"), max=total_cnt, immediate=True
        )
    )
    # x[0]: cid
    # x[1]: did
    # x[2]: nid
    # x[3]: desired retention
    # x[4]: max interval
    cards = map(
        lambda x: (
            x
            + [
                get_dr(fsrs.DM, x[1]),
                fsrs.DM.config_dict_for_deck_id(x[1])["rev"]["maxIvl"],
            ]
        ),
        cid_did_nid,
    )
    cnt = 0
    cancelled = False
    rescheduled_cards = []
    filtered_nids = set()
    undo_entry = mw.col.add_custom_undo_entry(t("reschedule"))
    for (
        cid,
        did,
        nid,
        desired_retention,
        maximum_interval,
    ) in cards:
        if cancelled:
            break
        fsrs.desired_retention = desired_retention
        fsrs.maximum_interval = maximum_interval
        fsrs.did = did
        card, interval_updated = reschedule_card(
            cid, fsrs, filter_flag or skip_due_today, auto_reschedule, skip_due_today
        )
        if card is None:
            continue
        rescheduled_cards.append(card)
        if interval_updated:
            filtered_nids.add(nid)
            cnt += 1
        if cnt % 500 == 0:
            mw.taskman.run_on_main(
                lambda: mw.progress.update(
                    label=t("reschedule-progress", count=cnt, total=total_cnt),
                    value=cnt,
                    max=total_cnt,
                )
            )
            if mw.progress.want_cancel():
                cancelled = True

    mw.col.update_cards(rescheduled_cards)
    mw.col.merge_undo_entries(undo_entry)
    finish_text = t("reschedule-result", count=cnt)

    if config.auto_disperse_after_reschedule:
        filtered_nid_string = ids2str(filtered_nids)
        return (cnt, finish_text, filtered_nid_string)

    return (cnt, finish_text)


def reschedule_card(cid, fsrs: FSRS, recompute=False, auto_reschedule=False, skip_due_today=False):
    card = mw.col.get_card(cid)
    if recompute:
        memory_state = mw.col.compute_memory_state(cid)
        s = memory_state.stability
        d = memory_state.difficulty
        if s is None or d is None:
            return None, False
        card.memory_state = FSRSMemoryState(stability=s, difficulty=d)
        if hasattr(memory_state, "decay") and hasattr(card, "decay"):
            card.decay = memory_state.decay
    elif card.memory_state:
        memory_state = card.memory_state
        s = memory_state.stability
        d = memory_state.difficulty
    else:
        return None, False

    if card.type == CARD_TYPE_REV:
        fsrs.set_card(card)
        fsrs.set_fuzz_factor(cid, card.reps)
        decay = get_decay(card)
        card.desired_retention = fsrs.desired_retention

        if fsrs.reschedule_threshold > 0 and not (
            fsrs.apply_easy_days or auto_reschedule
        ):
            dr = fsrs.desired_retention
            odds = dr / (1 - dr)

            odds_lower = (1 - fsrs.reschedule_threshold) * odds
            dr_lower = odds_lower / (odds_lower + 1)
            adjusted_ivl_upper = next_interval(s, dr_lower, -decay)

            odds_upper = (1 + fsrs.reschedule_threshold) * odds
            dr_upper = odds_upper / (odds_upper + 1)
            adjusted_ivl_lower = next_interval(s, dr_upper, -decay)

            if card.ivl >= adjusted_ivl_lower and card.ivl <= adjusted_ivl_upper:
                if recompute:
                    return card, False
                else:
                    return None, False

        new_ivl = fsrs.fuzzed_next_interval(s, -decay)
        due_before = card.odue if card.odid else card.due
        last_review_date, _ = get_last_review_date_and_interval(card)
        check_due = last_review_date + max(new_ivl, 1)

        if skip_due_today:
            # Règle : aucune augmentation du travail immédiat
            # 1. Carte qui n'était pas due aujourd'hui et qui le deviendrait : exclure
            if due_before > fsrs.today and check_due <= fsrs.today:
                return None, False
            # 2. Carte déjà due aujourd'hui qui reste due aujourd'hui : laisser intacte
            if due_before <= fsrs.today and check_due <= fsrs.today:
                return None, False

        card = update_card_due_ivl(card, new_ivl)
        write_custom_data(card, "v", "reschedule")
        due_after = card.odue if card.odid else card.due
        if fsrs.load_balancer_enabled or fsrs.easy_specific_due_dates:
            fsrs.update_due_cnt_per_day(due_before, due_after)

    return card, True


def reschedule_browser_selected_cards(browser: browser.Browser):
    cids = browser.selected_cards()
    reschedule(did=None, recent=False, filter_flag=True, filtered_cids=cids)


def reschedule_browser_selected_cards_no_backlog(browser: browser.Browser):
    cids = browser.selected_cards()
    reschedule_no_backlog(did=None, filtered_cids=cids)


@browser_menus_did_init.append
def on_browser_menus_did_init(browser: browser.Browser):
    action = QAction(t("reschedule-browser-action"), browser)
    action.triggered.connect(lambda: reschedule_browser_selected_cards(browser))
    action_no_backlog = QAction(t("reschedule-no-added-workload"), browser)
    action_no_backlog.triggered.connect(lambda: reschedule_browser_selected_cards_no_backlog(browser))
    browser.form.menu_Cards.addSeparator()
    browser.form.menu_Cards.addAction(action)
    browser.form.menu_Cards.addAction(action_no_backlog)

"""Dialog: easy mode (KanjiDraw decks, only the direction) or advanced mode (any decks, match fields, card
mapping); show the preview, back up, transfer, check, offer to delete the source."""

from __future__ import annotations

import html
import os
import time

from aqt.qt import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHeaderView,
    QLabel,
    QPalette,
    QPushButton,
    QTabBar,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    Qt,
    QVBoxLayout,
    QWidget,
)
from aqt.utils import askUser, showInfo, showWarning

from . import core

INTRO = (
    "Überträgt Fälligkeiten, FSRS-Daten, Wiederholungsverlauf, Kartenstatus und Schlagwörter auf die passenden "
    "Karten eines anderen Stapels.<br><b>Vorher:</b> das neue Deck importieren und <b>alle Geräte "
    "synchronisieren</b>, bis zum Ende nur hier lernen."
)
EASY_INFO = (
    "Zuordnung automatisch über das Feld <i>Kanji</i>, Karte 1 (Zeichnen) → Karte 1, Karte 2 (Bedeutung) → "
    "Karte 2. Andere Stapel: <i>Erweitert</i>."
)
ADVANCED_INFO = (
    "Notizen werden zugeordnet, wenn ihr Feld in beiden Stapeln denselben Text hat. Für jede Karte wählst du die "
    "Zielkarte."
)
KIND_LABEL = {"upstream": "KanjiDraw-Deck", "fork": "Mobi-Deck"}
SHOW_MAX = 25
SAMPLE_ROWS = 6
CELL_MAX = 40
TIP_MAX = 120


def _esc(text) -> str:
    return html.escape(str(text), quote=False)


def _card_name(key, ord_) -> str:
    return f"{key} (Karte {ord_ + 1})"


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _path(name: str) -> str:
    return " › ".join(name.split("::"))


def _meta(deck, with_path=False) -> str:
    """Secondary line for a deck: parent path, kind, counts."""
    names = deck["name"].split("::")
    parts = [" › ".join(names[:-1])] if with_path and len(names) > 1 else []
    if deck["kind"] in KIND_LABEL:
        parts.append(KIND_LABEL[deck["kind"]])
    parts.append(f"{deck['notes']} Notizen")
    parts.append(f"{deck['studied']} gelernte Karten")
    return " · ".join(parts)


def _label(text: str = "", secondary=False, bold=False) -> QLabel:
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.RichText)
    label.setWordWrap(True)
    label.setText(text)
    if secondary:
        label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
    if bold:
        font = label.font()
        font.setBold(True)
        label.setFont(font)
    return label


def _kanjidraw(decks):
    """(upstream index, fork index) in ``decks``, or None if either is missing.

    Per kind the deck with the most such notes; on a tie the subdeck rather than its parent.
    """
    best = {}
    for i, d in enumerate(decks):
        rank = (d["kind_notes"], d["name"].count("::"))
        if d["kind"] and (d["kind"] not in best or rank > best[d["kind"]][0]):
            best[d["kind"]] = (rank, i)
    if "upstream" in best and "fork" in best:
        return best["upstream"][1], best["fork"][1]
    return None


def _show_field(model: dict, key: str) -> str | None:
    """A field that identifies a note next to its key: the sort field, or the first other field."""
    names = [f["name"] for f in model["flds"]]
    sort = names[model.get("sortf", 0)] if names else None
    if sort and sort != key:
        return sort
    return next((n for n in names if n != key), None)


def _note_tip(note) -> str:
    rows = "".join(
        f"<tr><td><b>{_esc(k)}</b></td><td>{_esc(_short(core.kanji_key(v), TIP_MAX))}</td></tr>"
        for k, v in note.items()
        if core.kanji_key(v)
    )
    return f"<b>{_esc(note.note_type()['name'])}</b><table>{rows}</table>"


class MigrationDialog(QDialog):
    def __init__(self, mw):
        super().__init__(mw)
        self.mw = mw
        self.plan = None
        self.originals = core.load_originals()
        self.decks = core.find_decks(mw.col)
        self.by_id = {d["id"]: d for d in self.decks}
        self.kanjidraw = _kanjidraw(self.decks)
        self.easy_pair = None  # (source id, target id)
        self.card_boxes = []  # (source card number, QComboBox)
        self.setWindowTitle("KanjiDraw: Lernfortschritt übernehmen")
        self.resize(720, 780)

        layout = QVBoxLayout(self)
        layout.addWidget(_label(INTRO))
        layout.addSpacing(4)

        # A tab bar over pages that are shown and hidden, so each mode takes only the room it needs.
        self.tabs = QTabBar()
        self.tabs.addTab("Einfach")
        self.tabs.addTab("Erweitert")
        self.tabs.setTabToolTip(0, "KanjiDraw-Deck ↔ Mobi-Deck, alles automatisch")
        self.tabs.setTabToolTip(1, "Beliebige Stapel, Felder und Karten selbst wählen")
        self.pages = (self._easy_page(), self._advanced_page())
        layout.addWidget(self.tabs)
        for page in self.pages:
            layout.addWidget(page)
        self.pages[1].hide()

        self.personal_box = QCheckBox("Eigene Änderungen an Notizen übernehmen")
        self.personal_box.setChecked(True)
        self.options_box = QCheckBox("Stapel-Optionen mitnehmen (Limits, FSRS-Parameter)")
        self.options_box.setChecked(True)
        layout.addWidget(self.personal_box)
        layout.addWidget(self.options_box)

        self.preview = QTextBrowser()
        self.preview.setOpenLinks(False)
        self.preview.setMinimumHeight(170)
        layout.addWidget(self.preview, 1)

        self.buttons = QDialogButtonBox()
        self.run_button = self.buttons.addButton("Übernehmen", QDialogButtonBox.ButtonRole.AcceptRole)
        self.buttons.addButton("Schließen", QDialogButtonBox.ButtonRole.RejectRole)
        self.buttons.accepted.connect(self.run)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

        if len(self.decks) < 2:
            self.tabs.setEnabled(False)
            self.pages[0].setEnabled(False)
            self.preview.setHtml("<p>Es braucht zwei Stapel mit Karten. Bitte zuerst das neue Deck importieren.</p>")
            self.run_button.setEnabled(False)
            return
        self.show_easy()
        self.decks_changed()
        self.tabs.currentChanged.connect(self.mode_changed)
        if not self.kanjidraw:
            self.tabs.setCurrentIndex(1)
        self.src_box.currentIndexChanged.connect(self.decks_changed)
        self.dst_box.currentIndexChanged.connect(self.decks_changed)
        self.src_key_box.currentIndexChanged.connect(self.refresh)
        self.dst_key_box.currentIndexChanged.connect(self.refresh)
        self.personal_box.toggled.connect(self.refresh)
        self.refresh()

    # Pages

    def _deck_rows(self, grid: QGridLayout, swap: QPushButton, editors=None):
        """Von/Nach rows: a name (label or deck combo, optional field combo) over a secondary line."""
        widgets = []
        for i, side in enumerate(("Von", "Nach")):
            row = i * 3  # rows 0-1 and 3-4; row 2 is a gap between the two decks
            head = _label(f"{side}:")
            grid.addWidget(head, row, 0, Qt.AlignmentFlag.AlignVCenter)
            if editors:
                deck_box, field_box = editors[i]
                grid.addWidget(deck_box, row, 1)
                grid.addWidget(_label("Feld:"), row, 2)
                grid.addWidget(field_box, row, 3)
                name = deck_box
            else:
                name = _label(bold=True)
                grid.addWidget(name, row, 1, 1, 3)
            meta = _label(secondary=True)
            grid.addWidget(meta, row + 1, 1, 1, 3)
            widgets.append((name, meta))
        grid.addWidget(swap, 0, 4, 5, 1, Qt.AlignmentFlag.AlignVCenter)
        grid.setColumnStretch(1, 1)
        grid.setVerticalSpacing(2)
        grid.setRowMinimumHeight(2, 10)
        return widgets

    @staticmethod
    def _swap_button() -> QPushButton:
        swap = QPushButton("⇅ Tauschen")
        swap.setToolTip("Richtung umdrehen")
        return swap

    def _easy_page(self) -> QWidget:
        page = QWidget()
        box = QVBoxLayout(page)
        box.setContentsMargins(0, 8, 0, 4)
        if not self.kanjidraw:
            box.addWidget(_label(
                "<b>Nicht gefunden:</b> Es braucht das KanjiDraw-Deck und das Mobi-Deck. Bitte zuerst importieren, "
                "oder unter <i>Erweitert</i> die Stapel selbst wählen."
            ))
            return page
        up, fork = (self.decks[i] for i in self.kanjidraw)
        self.easy_pair = (fork["id"], up["id"]) if fork["studied"] > up["studied"] else (up["id"], fork["id"])
        grid = QGridLayout()
        swap = self._swap_button()
        swap.clicked.connect(self.swap_easy)
        self.easy_rows = self._deck_rows(grid, swap)
        box.addLayout(grid)
        box.addSpacing(4)
        box.addWidget(_label(EASY_INFO, secondary=True))
        return page

    def _advanced_page(self) -> QWidget:
        page = QWidget()
        box = QVBoxLayout(page)
        box.setContentsMargins(0, 8, 0, 4)
        box.addWidget(_label(ADVANCED_INFO, secondary=True))

        self.src_box, self.dst_box = QComboBox(), QComboBox()
        for combo in (self.src_box, self.dst_box):
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(20)
            for d in self.decks:
                combo.addItem(_path(d["name"]), d["id"])
                combo.setItemData(combo.count() - 1, d["name"], Qt.ItemDataRole.ToolTipRole)
        if self.easy_pair:
            src, dst = (next(i for i, d in enumerate(self.decks) if d["id"] == x) for x in self.easy_pair)
        else:
            order = sorted(range(len(self.decks)), key=lambda i: -self.decks[i]["studied"])
            src, dst = order[0], order[1] if len(order) > 1 else order[0]
        self.src_box.setCurrentIndex(src)
        self.dst_box.setCurrentIndex(dst)
        self.src_key_box, self.dst_key_box = QComboBox(), QComboBox()
        for combo in (self.src_key_box, self.dst_key_box):
            combo.setToolTip("Feld, über das die Notizen zugeordnet werden")
        grid = QGridLayout()
        swap = self._swap_button()
        swap.clicked.connect(self.swap)
        rows = self._deck_rows(grid, swap, ((self.src_box, self.src_key_box), (self.dst_box, self.dst_key_box)))
        self.src_meta, self.dst_meta = rows[0][1], rows[1][1]
        box.addLayout(grid)

        self.cards_group = QGroupBox("Karten")
        self.cards_form = QFormLayout(self.cards_group)
        box.addWidget(self.cards_group)

        check = QGroupBox("Zuordnung prüfen")
        check_box = QVBoxLayout(check)
        self.sample = QTableWidget(0, 4)
        self.sample.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.sample.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.sample.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.sample.verticalHeader().hide()
        self.sample.setAlternatingRowColors(True)
        self.sample.setWordWrap(False)
        header = self.sample.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        row_h = self.sample.verticalHeader().defaultSectionSize()
        self.sample.setFixedHeight(row_h * (SAMPLE_ROWS + 1) + 4)
        check_box.addWidget(self.sample)
        self.sample_note = _label(secondary=True)
        check_box.addWidget(self.sample_note)
        box.addWidget(check)
        return page

    # Mode and decks

    def mode_changed(self, index):
        for i, page in enumerate(self.pages):
            page.setVisible(i == index)
        self.refresh()
        need = self.sizeHint().height()
        if self.height() < need:  # the advanced page is taller; grow rather than squeeze the preview
            self.resize(self.width(), need)

    def show_easy(self):
        if not self.easy_pair:
            return
        for (name, meta), did in zip(self.easy_rows, self.easy_pair):
            deck = self.by_id[did]
            name.setText(_esc(deck["name"].split("::")[-1]))
            name.setToolTip(deck["name"])
            meta.setText(_esc(_meta(deck, with_path=True)))

    def swap_easy(self):
        self.easy_pair = self.easy_pair[::-1]
        self.show_easy()
        self.refresh()

    def swap(self):
        src, dst = self.src_box.currentIndex(), self.dst_box.currentIndex()
        for combo in (self.src_box, self.dst_box):
            combo.blockSignals(True)
        self.src_box.setCurrentIndex(dst)
        self.dst_box.setCurrentIndex(src)
        for combo in (self.src_box, self.dst_box):
            combo.blockSignals(False)
        self.decks_changed(keys=(self.dst_key_box.currentText(), self.src_key_box.currentText()))

    def decks_changed(self, *_, keys=None):
        """Refill the field and card choices; chosen fields stay if the new decks have them."""
        col = self.mw.col
        src, dst = self.src_box.currentData(), self.dst_box.currentData()
        self.src_meta.setText(_esc(_meta(self.by_id[src])))
        self.dst_meta.setText(_esc(_meta(self.by_id[dst])))
        src_fields, dst_fields = core.deck_fields(col, src), core.deck_fields(col, dst)
        old = keys or (self.src_key_box.currentText(), self.dst_key_box.currentText())
        default = core.default_keys(src_fields, dst_fields)
        for combo, fields, keep, fallback in (
            (self.src_key_box, src_fields, old[0], default[0]),
            (self.dst_key_box, dst_fields, old[1], default[1]),
        ):
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(fields)
            pick = keep if keep in fields else fallback
            if pick in fields:
                combo.setCurrentIndex(fields.index(pick))
            combo.blockSignals(False)
        self.fill_cards()
        self.refresh()

    def fill_cards(self):
        col = self.mw.col
        src_t = core.deck_templates(col, self.src_box.currentData())
        dst_t = core.deck_templates(col, self.dst_box.currentData())
        while self.cards_form.rowCount():
            self.cards_form.removeRow(0)
        self.card_boxes = []
        dst_ords = [o for o, _, _ in dst_t]
        for ord_, name, studied in src_t:
            combo = QComboBox()
            combo.addItem("nicht übernehmen", None)
            for o, n, _ in dst_t:
                combo.addItem(f"Karte {o + 1}: {n}", o)
            combo.setCurrentIndex(dst_ords.index(ord_) + 1 if ord_ in dst_ords else 0)
            combo.currentIndexChanged.connect(self.refresh)
            self.cards_form.addRow(f"Karte {ord_ + 1}: {name} ({studied} gelernt) →", combo)
            self.card_boxes.append((ord_, combo))
        types = [core.deck_note_types(col, d) for d in (self.src_box.currentData(), self.dst_box.currentData())]
        if any(len(t) > 1 for t in types):
            names = " / ".join(", ".join(m["name"] for m, _ in t) for t in types)
            self.cards_group.setToolTip(f"Mehrere Notiztypen ({names}): die Zuordnung gilt nach Kartennummer für alle.")
        else:
            self.cards_group.setToolTip("")

    @property
    def advanced(self) -> bool:
        return self.tabs.currentIndex() == 1

    def settings(self):
        """build_plan arguments for the current mode, or a text saying what is missing."""
        if not self.advanced:
            if not self.easy_pair:
                return "Das KanjiDraw-Deck oder das Mobi-Deck fehlt. Bitte importieren oder <i>Erweitert</i> nutzen."
            src, dst = self.easy_pair
            return {"src_did": src, "dst_did": dst}
        src, dst = self.src_box.currentData(), self.dst_box.currentData()
        if src == dst:
            return "Bitte zwei verschiedene Stapel wählen."
        if not self.src_key_box.currentText() or not self.dst_key_box.currentText():
            return "Bitte in beiden Stapeln ein Feld zum Zuordnen wählen."
        card_map = {o: combo.currentData() for o, combo in self.card_boxes}
        if not any(v is not None for v in card_map.values()):
            return "Bitte mindestens eine Karte zuordnen."
        return {
            "src_did": src,
            "dst_did": dst,
            "key_field": self.src_key_box.currentText(),
            "dst_key_field": self.dst_key_box.currentText(),
            "card_map": card_map,
        }

    def names(self) -> tuple[str, str]:
        """(source deck, target deck) of the current plan, quoted, for the message boxes."""
        return tuple(f"„{self.by_id[d]['name']}“" for d in (self.plan.src_did, self.plan.dst_did))

    def refresh(self, *_):
        self.plan = None
        args = self.settings()
        if isinstance(args, str):
            self.preview.setHtml(f"<p>{args}</p>")
        else:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                self.plan = core.build_plan(
                    self.mw.col, originals=self.originals, personal=self.personal_box.isChecked(), **args
                )
            except ValueError as e:
                self.preview.setHtml(f"<p>{_esc(e)}</p>")
            finally:
                QApplication.restoreOverrideCursor()
            if self.plan:
                self.preview.setHtml(self.describe(self.plan))
        if self.advanced:
            self.fill_sample(self.plan)
        possible = self.plan is not None and self.plan.personal_possible
        self.personal_box.setEnabled(possible)
        self.personal_box.setToolTip(
            "" if possible else "Nur vom KanjiDraw-Deck zum Mobi-Deck: andere Notiztypen haben keine Felder dafür."
        )
        self.run_button.setEnabled(self._has_work(self.plan))

    def fill_sample(self, plan):
        """Matched note pairs side by side: key and one identifying field per deck; hover shows the whole note."""
        col = self.mw.col
        self.sample.setRowCount(0)
        if plan is None:
            self.sample_note.setText("")
            return
        models = [core.deck_note_types(col, d) for d in (plan.src_did, plan.dst_did)]
        shows = [
            _show_field(t[0][0], k) if t else None for t, k in zip(models, (plan.key_field, plan.dst_key_field))
        ]
        self.sample.setHorizontalHeaderLabels([
            f"Von: {plan.key_field}", shows[0] or "", f"Nach: {plan.dst_key_field}", shows[1] or "",
        ])
        moving = {p.kanji for p in plan.pairs}
        pairs = sorted(plan.note_pairs, key=lambda p: p[2] not in moving)[: SAMPLE_ROWS - 2]
        rows = [(col.get_note(s), col.get_note(d)) for s, d, _ in pairs]
        rows += [(k, None) for k in plan.unmatched[: SAMPLE_ROWS - len(rows)]]

        def cell(note, name, tip):
            text = core.kanji_key(note[name]) if note is not None and name and name in note else ""
            item = QTableWidgetItem(_short(text, CELL_MAX))
            item.setToolTip(tip)
            return item

        for src, dst in rows:
            r = self.sample.rowCount()
            self.sample.insertRow(r)
            if isinstance(src, str):  # unmatched: only the key is known
                for c, text in enumerate((src, "", "–", "kein Gegenstück")):
                    item = QTableWidgetItem(text)
                    if c >= 2:
                        item.setForeground(self.palette().color(QPalette.ColorRole.PlaceholderText))
                    self.sample.setItem(r, c, item)
                continue
            src_tip, dst_tip = _note_tip(src), _note_tip(dst)
            self.sample.setItem(r, 0, cell(src, plan.key_field, src_tip))
            self.sample.setItem(r, 1, cell(src, shows[0], src_tip))
            self.sample.setItem(r, 2, cell(dst, plan.dst_key_field, dst_tip))
            self.sample.setItem(r, 3, cell(dst, shows[1], dst_tip))
        total = len(plan.note_pairs)
        self.sample_note.setText(
            f"{min(len(pairs), total)} von {total} zugeordneten Notizen"
            + (f", {len(plan.unmatched)} ohne Gegenstück" if plan.unmatched else "")
            + ". Maus über eine Zeile zeigt alle Felder der Notiz."
            if total or plan.unmatched
            else "Keine Notizen zugeordnet: Feld prüfen."
        )

    @staticmethod
    def _has_work(plan) -> bool:
        return plan is not None and not plan.blocked and bool(plan.pairs or plan.personal or plan.tags)

    def describe(self, plan) -> str:
        """Summary as numbers, then hints. Deck names are shown above, so they are not repeated here."""
        progress = sum(p.kind == "progress" for p in plan.pairs)
        state = len(plan.pairs) - progress
        key = plan.key_field if plan.key_field == plan.dst_key_field else f"{plan.key_field} = {plan.dst_key_field}"
        out = []
        if not (plan.pairs or plan.personal or plan.tags) and not plan.blocked:
            if not plan.note_pairs:
                reason = f"keine Notiz hat ein Gegenstück mit gleichem Feld <i>{_esc(key)}</i>"
            elif plan.target_studied:
                reason = "alle passenden Karten im Zielstapel sind schon gelernt (siehe Hinweise)"
            else:
                reason = "keine gelernten Karten, Schlagwörter oder eigenen Änderungen im Quellstapel"
            out.append(f"<p><b>Nichts zu übernehmen:</b> {reason}.</p>")

        rows = [
            (len(plan.note_pairs), f"Notizen zugeordnet (Feld <i>{_esc(key)}</i>)"),
            (progress, f"gelernte Karten mit Wiederholungsverlauf (von {plan.src_studied} gelernten)"),
        ]
        if state:
            rows.append((state, "neue Karten mit Status (ausgesetzt, zurückgestellt, markiert)"))
        if plan.tags:
            rows.append((len(plan.tags), "Notizen bekommen Schlagwörter"))
        if plan.personal:
            notes = len({e.dst_nid for e in plan.personal})
            rows.append((len(plan.personal), f"eigene Änderungen in {notes} Notizen"))
        out.append("<table cellspacing='0' cellpadding='3'>")
        for number, text in rows:
            out.append(f"<tr><td align='right'><b>{number}</b></td><td>{text}</td></tr>")
        out.append("</table>")
        if plan.personal:
            items = "".join(
                f"<li>{_esc(e.kanji)}: {_esc(e.label)} → {_esc(e.target)}</li>" for e in plan.personal[:SHOW_MAX]
            )
            if len(plan.personal) > SHOW_MAX:
                items += f"<li>… und {len(plan.personal) - SHOW_MAX} weitere</li>"
            out.append(f"<p><b>Eigene Änderungen</b></p><ul>{items}</ul>")

        warn = []
        if plan.filtered:
            names = ", ".join(_card_name(k, o) for k, o, _ in plan.filtered[:SHOW_MAX])
            warn.append(
                f"<b>Karten in gefilterten Stapeln:</b> {_esc(names)}. Bitte die gefilterten Stapel zuerst leeren "
                "(Stapel → Zahnrad → Leeren), dann dieses Fenster neu öffnen."
            )
        if plan.target_studied:
            names = ", ".join(_card_name(k, o) for k, o in plan.target_studied[:SHOW_MAX])
            warn.append(f"Im Zielstapel schon gelernt, werden übersprungen: {_esc(names)}")
        if plan.missing_cards:
            names = ", ".join(_card_name(k, o) for k, o in plan.missing_cards[:SHOW_MAX])
            if len(plan.missing_cards) > SHOW_MAX:
                names += f" … und {len(plan.missing_cards) - SHOW_MAX} weitere"
            warn.append(f"Die Zielnotiz hat diese Karte nicht, bleibt unverändert: {_esc(names)}")
        if plan.unmatched:
            more = f" … und {len(plan.unmatched) - SHOW_MAX} weitere" if len(plan.unmatched) > SHOW_MAX else ""
            warn.append(f"Ohne Gegenstück, bleiben unverändert: {_esc(', '.join(plan.unmatched[:SHOW_MAX]))}{more}")
        if plan.no_key:
            warn.append(f"{plan.no_key} Notizen im Quellstapel haben kein (oder ein leeres) Feld <i>{_esc(key)}</i>.")
        if plan.overlap:
            warn.append(f"{plan.overlap} Notizen liegen in beiden Stapeln und werden nicht angefasst.")
        if plan.primitives_studied:
            warn.append(
                f"{plan.primitives_studied} gelernte Karten von Primitiven ohne Gegenstück: ihr Fortschritt bleibt "
                "im Quellstapel."
            )
        if plan.reverse:
            warn.append("Eigene Änderungen an Notizen gehen in dieser Richtung nicht mit; sie bleiben im Mobi-Deck.")
        if plan.duplicates:
            warn.append(f"Mehrfach vorhanden, werden übersprungen: {_esc(', '.join(plan.duplicates[:SHOW_MAX]))}")
        if plan.version == "older" and plan.personal_possible and self.personal_box.isChecked():
            warn.append(
                "Dein KanjiDraw-Deck ist älter als v3. Eigene Änderungen werden nur in Notizen gesucht, die du nach "
                "dem Import geändert hast; dabei können auch Unterschiede zwischen den Versionen als eigene "
                "Änderung erscheinen. Bitte die Liste prüfen."
            )
        if warn:
            out.append("<p><b>Hinweise</b></p><ul>" + "".join(f"<li>{w}</li>" for w in warn) + "</ul>")
        out.append(
            "<p><small>Vor dem Übernehmen wird automatisch eine Sicherung erstellt. Der Quellstapel bleibt "
            "erhalten, bis du am Ende das Löschen bestätigst.</small></p>"
        )
        return "".join(out)

    def _backup(self) -> str | None:
        folder = self.mw.pm.backupFolder()
        start = time.time() - 2  # file times may be coarse
        self.mw.col.create_backup(backup_folder=folder, force=True, wait_for_completion=True)
        files = [os.path.join(folder, f) for f in os.listdir(folder) if f.endswith(".colpkg")]
        new = [f for f in files if os.path.getmtime(f) >= start]
        return max(new, key=os.path.getmtime) if new else None

    def run(self):
        plan = self.plan
        if not self._has_work(plan):
            return
        if not askUser("Jetzt eine Sicherung erstellen und den Lernfortschritt übernehmen?", parent=self):
            return
        mw = self.mw
        src_name, _ = self.names()
        backup = None
        mw.progress.start(label="Sicherung wird erstellt…", immediate=True, parent=self)
        try:
            backup = self._backup()
            mw.progress.update(label="Lernfortschritt wird übernommen…")
            result = core.apply_plan(mw.col, plan, copy_deck_options=self.options_box.isChecked())
            mw.progress.update(label="Wird geprüft…")
            problems = core.verify_plan(mw.col, plan)
        except Exception as e:  # show the backup so the user can go back
            mw.progress.finish()
            showWarning(f"Fehler: {e}\n\nSicherung: {backup or 'keine'}", parent=self)
            return
        mw.progress.finish()
        mw.reset()

        backup_text = (
            f"Sicherung: {os.path.basename(backup)}\n(Wiederherstellen: Datei → Benutzerprofil wechseln → Sicherungskopie öffnen …)"
            if backup
            else "Achtung: Die Sicherung konnte nicht gefunden werden."
        )
        summary = (
            f"Übernommen: {result['progress']} gelernte Karten, {result['reviews']} Wiederholungen, "
            f"{result['state']} Karten mit Status, {result['notes']} Notizen mit Schlagwörtern oder eigenen "
            f"Änderungen" + (f", Optionen für {result['decks_options']} Stapel" if result["decks_options"] else "") + "."
        )
        if problems:
            more = f"\n… und {len(problems) - 10} weitere" if len(problems) > 10 else ""
            showWarning(
                f"{summary}\n\nDie Prüfung hat Abweichungen gefunden:\n" + "\n".join(problems[:10]) + more
                + f"\n\n{src_name} wurde nicht gelöscht.\n{backup_text}",
                parent=self,
            )
            self.refresh()
            return

        notes = len(plan.note_pairs)
        src_nids = [s for s, _, _ in plan.note_pairs]
        cards = sum(
            mw.col.db.scalar(f"select count() from cards where nid in ({','.join(map(str, src_nids[i : i + 500]))})")
            for i in range(0, notes, 500)
        )
        kept = (
            f"\nDie {len(plan.primitives)} Primitive ohne Gegenstück bleiben in {src_name}; den Stapel kannst du "
            "später selbst löschen.\n"
            if plan.primitives
            else ""
        )
        if askUser(
            f"{summary}\n\nGeprüft: alle Karten stimmen mit {src_name} überein.\n\n"
            f"Die {notes} übertragenen Notizen in {src_name} ({cards} Karten) jetzt löschen?\n{kept}\n"
            f"{backup_text}",
            parent=self,
            defaultno=True,
        ):
            removed, decks = core.delete_source(mw.col, plan)
            mw.reset()
            done = f"{removed} Notizen" + (f" und {decks} leere Stapel" if decks else "") + f" in {src_name} gelöscht."
        else:
            done = f"{src_name} ist noch da; du kannst die Notizen später selbst löschen."
        showInfo(
            f"{done}\n\nJetzt synchronisieren (ein normaler Sync reicht), danach die anderen Geräte.",
            parent=self,
        )
        self.accept()

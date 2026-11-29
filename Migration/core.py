"""Transfer learning progress between upstream's KanjiDraw notes and this fork's notes, in either direction.

No Qt in here: everything works on an ``anki.collection.Collection`` so it can be tested headless.

Steps: ``build_plan`` (read only) -> ``apply_plan`` -> ``verify_plan`` -> optionally ``delete_source``.
The user picks any source and target deck; notes are matched by a field both share (``Kanji`` by default), cards by
their template order. Own edits are only carried from upstream's note type to the fork's (recognised by their
fields): upstream's note type has no free fields to put the fork's own texts in.

Sync: card and note changes go through Anki's own API (``update_cards``/``update_notes``), which marks them
for the next normal sync. Review history is *copied* to the new cards with fresh ids, because AnkiWeb ignores
changes to review entries it already has, so moving them would not sync.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field

# Note types are recognised by their fields, so renamed note types still work.
FORK_FIELDS = ("Kanji", "Bedeutung-DE", "Merksatz-Custom", "Notiz", "SVGPfade")
SOURCE_FIELDS = ("Kanji", "SVGPfade")

# Upstream v1 used other field names (renamed in upstream commit 47c5bf0).
FIELD_ALIASES = {
    "Eselsbrücke": ("Eselsbrücke", "Geschichte"),
    "Merkhilfe": ("Merkhilfe", "VisuellHinweis"),
    "Wortbeispiel": ("Wortbeispiel", "HinweisWort"),
    "Bedeutung": ("Bedeutung",),
    "Onyomi": ("Onyomi",),
    "Kunyomi": ("Kunyomi",),
}

# Upstream glyph -> the deck's glyph, where the two decks use different variants.
VARIANTS = {"篭": "籠"}

# Fields a user may have edited, where their own version goes, and which fork fields hold the same content
# (an edit equal to one of those is not carried over). Target "Notiz" gets a labelled line.
PERSONAL_FIELDS = (
    # (upstream field, label, preferred target, fork fields with the same content)
    ("Bedeutung", "Bedeutung", "Bedeutung-Override", ("Bedeutung-DE", "Bedeutung-Override")),
    ("Eselsbrücke", "Eselsbrücke", "Merksatz-Custom", ("Merksatz-KI", "Merksatz-Custom")),
    ("Merkhilfe", "Merkhilfe", "Notiz", ("Merkhilfe",)),
    ("Wortbeispiel", "Wortbeispiel", "Notiz", ("Wortbeispiel",)),
    ("Onyomi", "On-Lesung", "Notiz", ("Onyomi",)),
    ("Kunyomi", "Kun-Lesung", "Notiz", ("Kunyomi",)),
)

# Card attributes copied for a studied card. The optional ones exist only in newer Anki versions.
CARD_ATTRS = ("type", "queue", "due", "ivl", "factor", "reps", "lapses", "left", "flags", "custom_data")
CARD_ATTRS_OPTIONAL = ("memory_state", "desired_retention", "decay", "last_review_time")
REVLOG_COLS = ("ease", "ivl", "lastIvl", "factor", "time", "type")
# A copied review gets the next free id after the original's (ids are ms timestamps; dense ids push it further).
# A review on the target card with the same values within this window, before or after, counts as present,
# one-to-one, so it is not copied again: after it is a copy (earlier run, another transfer add-on); before it is
# the original that the source's review was copied from (on the way back, re-imported upstream cards get their old
# ids and so their old history back).
COPY_WINDOW_MS = 60_000

QUEUE_SUSPENDED, QUEUE_SIBLING_BURIED, QUEUE_MANUALLY_BURIED = -1, -2, -3
DEFAULT_DECK_ID = 1

HASHES_FILE = os.path.join(os.path.dirname(__file__), "upstream_v3_hashes.json")


def field_hash(value: str) -> str:
    return hashlib.sha1(value.strip().encode("utf-8")).hexdigest()[:10]


def load_originals(path: str = HASHES_FILE) -> dict | None:
    """Hashes of upstream v3's original field values: {"stamp": int, "fields": [...], "notes": {kanji: "h h …"}}."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    names = data["fields"]
    notes = {k: dict(zip(names, v.split())) for k, v in data["notes"].items()}
    return {"stamp": data.get("stamp"), "notes": notes}


def kanji_key(value: str) -> str:
    return re.sub(r"<[^>]*>|&nbsp;", "", value).strip()


def has_fields(model: dict, names) -> bool:
    have = {f["name"] for f in model["flds"]}
    return all(n in have for n in names)


def note_kind(model: dict) -> str | None:
    """"fork", "upstream" or None (any other note type)."""
    if has_fields(model, FORK_FIELDS):
        return "fork"
    if has_fields(model, SOURCE_FIELDS) and len(model["tmpls"]) >= 2:
        return "upstream"
    return None


def _deck_ids(col, did: int) -> list[int]:
    """The deck and its subdecks."""
    return list(col.decks.deck_and_child_ids(did))


def deck_nids(col, did: int) -> list[int]:
    """Notes with at least one card in the deck or its subdecks (cards in filtered decks count for their home deck)."""
    ids = ",".join(str(int(d)) for d in _deck_ids(col, did))
    return col.db.list(f"select distinct nid from cards where did in ({ids}) or odid in ({ids})")


def find_decks(col) -> list[dict]:
    """Normal decks that hold cards, sorted by name. Subdecks count for their parent too.

    Each entry: {"id", "name", "notes", "studied" (cards that are not new), "kind" (most common note kind, see
    ``note_kind``), "kind_notes" (notes of that kind)}.
    """
    kinds = {m["id"]: note_kind(m) for m in col.models.all()}
    out = []
    for d in col.decks.all_names_and_ids(include_filtered=False):
        ids = ",".join(str(int(x)) for x in _deck_ids(col, d.id))
        rows = col.db.all(
            f"select n.mid, count(distinct n.id), sum(c.type != 0) from cards c join notes n on n.id = c.nid "
            f"where c.did in ({ids}) or c.odid in ({ids}) group by n.mid"
        )
        if not rows:
            continue
        per_kind = Counter()
        for mid, notes, _ in rows:
            per_kind[kinds.get(mid)] += notes
        kind, kind_notes = per_kind.most_common(1)[0]
        out.append({
            "id": d.id,
            "name": d.name,
            "notes": sum(r[1] for r in rows),
            "studied": sum(r[2] or 0 for r in rows),
            "kind": kind,
            "kind_notes": kind_notes,
        })
    return sorted(out, key=lambda e: e["name"].lower())


def deck_note_types(col, did: int) -> list[tuple[dict, int]]:
    """(note type, notes) for the note types in the deck, most notes first."""
    nids = deck_nids(col, did)
    counts = Counter()
    for i in range(0, len(nids), 500):
        chunk = ",".join(map(str, nids[i : i + 500]))
        counts.update(dict(col.db.all(f"select mid, count() from notes where id in ({chunk}) group by mid")))
    return [(col.models.get(mid), n) for mid, n in counts.most_common()]


def deck_fields(col, did: int) -> list[str]:
    """Field names of the deck's note types, in field order, the note type with the most notes first."""
    out = []
    for model, _ in deck_note_types(col, did):
        out.extend(f["name"] for f in model["flds"] if f["name"] not in out)
    return out


def default_keys(src_fields: list[str], dst_fields: list[str]) -> tuple[str | None, str | None]:
    """Fields to match by: "Kanji" if both have it, else the first shared field, else each side's first field."""
    if "Kanji" in src_fields and "Kanji" in dst_fields:
        return "Kanji", "Kanji"
    shared = [f for f in src_fields if f in dst_fields]
    if shared:
        return shared[0], shared[0]
    return (src_fields or [None])[0], (dst_fields or [None])[0]


def deck_templates(col, did: int) -> list[tuple[int, str, int]]:
    """(ord, template name, studied cards) of the card types in the deck (names from the most common note type)."""
    types = deck_note_types(col, did)
    if not types:
        return []
    names = {t["ord"]: t["name"] for t in types[0][0]["tmpls"]}
    ids = ",".join(str(int(d)) for d in _deck_ids(col, did))
    rows = col.db.all(
        f"select ord, sum(type != 0) from cards where did in ({ids}) or odid in ({ids}) group by ord"
    )
    studied = {o: n or 0 for o, n in rows}
    return [(o, names.get(o, f"Karte {o + 1}"), studied.get(o, 0)) for o in sorted(set(names) | set(studied))]


def field_examples(col, did: int, name: str, count: int = 4) -> list[str]:
    """A few non-empty values of the field in the deck, without HTML, shortened."""
    out = []
    for nid in deck_nids(col, did):
        note = col.get_note(nid)
        value = kanji_key(note[name]) if name in note else ""
        if value:
            out.append(value if len(value) <= 24 else value[:23] + "…")
            if len(out) >= count:
                break
    return out


@dataclass
class CardPair:
    src: int
    dst: int
    kanji: str
    ord: int  # the source card's number (0-based)
    kind: str  # "progress" (studied card) or "state" (new card that is suspended, buried or flagged)
    dst_ord: int | None = None  # the target card's number, if it differs


@dataclass
class PersonalEdit:
    dst_nid: int
    kanji: str
    label: str
    value: str
    target: str  # field name; "Notiz" means a labelled line


@dataclass
class Plan:
    src_did: int
    dst_did: int
    key_field: str = "Kanji"
    dst_key_field: str = "Kanji"
    card_map: dict | None = None  # source card number -> target card number; None: the same number
    note_pairs: list = field(default_factory=list)  # (src_nid, dst_nid, kanji)
    pairs: list = field(default_factory=list)  # CardPair
    personal: list = field(default_factory=list)  # PersonalEdit
    tags: dict = field(default_factory=dict)  # dst_nid -> tags to add
    unmatched: list = field(default_factory=list)  # source keys without a target note
    primitives: list = field(default_factory=list)  # fork primitives without a partner (e.g. fork -> upstream)
    primitives_studied: int = 0  # their studied cards (their progress stays on the fork's cards)
    no_key: int = 0  # source notes whose note type lacks the key field, or whose key is empty
    overlap: int = 0  # notes in both decks (nested decks); left alone
    missing_cards: list = field(default_factory=list)  # (key, ord): the target note has no card with that number
    duplicates: list = field(default_factory=list)  # keys that occur more than once on either side
    target_studied: list = field(default_factory=list)  # (key, ord): target card already has progress, skipped
    filtered: list = field(default_factory=list)  # (kanji, ord, side): card sits in a filtered deck
    src_studied: int = 0
    version: str = "unknown"  # upstream source: "v3", "older" or "unknown"
    reverse: bool = False  # fork notes -> upstream notes (only matters for 篭/籠 and the texts)
    personal_possible: bool = False  # some pairs go from upstream's note type to the fork's

    @property
    def blocked(self) -> bool:
        return bool(self.filtered)


def _resolve(model: dict, name: str) -> str | None:
    have = {f["name"] for f in model["flds"]}
    for alias in FIELD_ALIASES.get(name, (name,)):
        if alias in have:
            return alias
    return None


def _cards_by_note(col, nids) -> dict:
    out: dict = {}
    nids = list(nids)
    for i in range(0, len(nids), 500):
        chunk = ",".join(str(int(n)) for n in nids[i : i + 500])
        for cid, nid, ord_, ctype, queue, flags, odid in col.db.all(
            f"select id, nid, ord, type, queue, flags, odid from cards where nid in ({chunk})"
        ):
            out.setdefault(nid, {})[ord_] = (cid, ctype, queue, flags, odid)
    return out


def build_plan(
    col,
    src_did: int,
    dst_did: int,
    originals: dict | None = None,
    personal: bool = True,
    key_field: str = "Kanji",
    dst_key_field: str | None = None,
    card_map: dict | None = None,
) -> Plan:
    """Match the source deck's notes to the target deck's notes and decide what to transfer. Changes nothing.

    Works for any two decks. A source note matches the target note whose ``dst_key_field`` (default: the same as
    ``key_field``) has the same text. ``card_map`` maps source card numbers to target card numbers (0-based); card
    numbers missing from it are not transferred. Without it, card 1 goes to card 1 and so on.
    """
    dst_key_field = dst_key_field or key_field
    if card_map is not None:
        targets = [d for d in card_map.values() if d is not None]
        if len(targets) != len(set(targets)):
            raise ValueError("Zwei Karten können nicht auf dieselbe Zielkarte übertragen werden.")
    plan = Plan(src_did=src_did, dst_did=dst_did, key_field=key_field, dst_key_field=dst_key_field, card_map=card_map)
    kinds = {m["id"]: note_kind(m) for m in col.models.all()}
    dst_nids = deck_nids(col, dst_did)
    dst_set = set(dst_nids)
    src_nids = deck_nids(col, src_did)
    plan.overlap = sum(n in dst_set for n in src_nids)
    src_all = [col.get_note(n) for n in src_nids if n not in dst_set]

    def key_of(note, name=key_field):
        return kanji_key(note[name]) if name in note else ""

    src_notes = []
    for n in src_all:
        if key_of(n):
            src_notes.append(n)
        else:
            plan.no_key += 1
    dst_index: dict = {}
    dst_dupes = set()
    for nid in dst_nids:
        note = col.get_note(nid)
        key = key_of(note, dst_key_field)
        if not key:
            continue
        if key in dst_index:
            dst_dupes.add(key)
        dst_index[key] = note
    dst_kinds = Counter(kinds.get(n.mid) for n in dst_index.values())
    src_kinds = Counter(kinds.get(n.mid) for n in src_notes)
    plan.reverse = src_kinds["fork"] > 0 and dst_kinds["upstream"] > 0

    def partner_key(note, key):
        if (key_field, dst_key_field) != ("Kanji", "Kanji"):
            return key
        sk = kinds.get(note.mid)
        if sk == "upstream" and dst_kinds["fork"]:
            return VARIANTS.get(key, key)
        if sk == "fork" and dst_kinds["upstream"]:
            return {v: k for k, v in VARIANTS.items()}.get(key, key)
        return key

    # Which upstream version? v3 is recognised by the package timestamp the notes keep on import, or by the
    # stories being v3's. For v3 the hashes show exactly which fields the user changed. For older versions
    # the hashes don't fit, so only notes changed after their import count (their timestamp differs from the
    # most common one, which is the package's).
    up_notes = [n for n in src_notes if kinds.get(n.mid) == "upstream"]
    stamps = Counter(n.mod for n in up_notes)
    stamp = stamps.most_common(1)[0][0] if stamps else None
    if originals and up_notes:
        same = 0
        for n in up_notes:
            ref = _resolve(n.note_type(), "Eselsbrücke")
            if ref and field_hash(n[ref]) == originals["notes"].get(kanji_key(n["Kanji"]), {}).get("Eselsbrücke"):
                same += 1
        is_v3 = originals.get("stamp") in stamps or same >= 0.9 * len(up_notes)
        plan.version = "v3" if is_v3 else "older"

    src_seen = Counter(key_of(n) for n in src_notes)
    plan.duplicates = sorted({k for k, c in src_seen.items() if c > 1} | dst_dupes)

    matched, primitives = [], []
    for note in src_notes:
        key = key_of(note)
        if key in plan.duplicates:
            continue
        dst = dst_index.get(partner_key(note, key))
        if dst is None:
            if kinds.get(note.mid) == "fork" and key.startswith("["):
                plan.primitives.append(key)
                primitives.append(note.id)
            else:
                plan.unmatched.append(key)
            continue
        matched.append((note, dst, key))
        plan.note_pairs.append((note.id, dst.id, key))
    if primitives:
        ids = ",".join(map(str, primitives))
        plan.primitives_studied = col.db.scalar(f"select count() from cards where nid in ({ids}) and type != 0")

    src_cards = _cards_by_note(col, [s.id for s, _, _ in matched])
    dst_cards = _cards_by_note(col, [d.id for _, d, _ in matched])

    for src, dst, key in matched:
        for ord_, (scid, stype, squeue, sflags, sodid) in sorted(src_cards.get(src.id, {}).items()):
            studied = stype != 0
            state_only = not studied and (squeue in (QUEUE_SUSPENDED, QUEUE_SIBLING_BURIED, QUEUE_MANUALLY_BURIED) or sflags)
            plan.src_studied += studied
            if not (studied or state_only):
                continue
            dst_ord = ord_ if card_map is None else card_map.get(ord_)
            if dst_ord is None:
                continue  # not wanted
            target = dst_cards.get(dst.id, {}).get(dst_ord)
            if target is None:
                plan.missing_cards.append((key, ord_))
                continue
            dcid, dtype, dqueue, dflags, dodid = target
            if sodid:
                plan.filtered.append((key, ord_, "src"))
                continue
            if dodid:
                plan.filtered.append((key, ord_, "dst"))
                continue
            if dtype != 0:  # a card reset to new may still have old history; it is transferred
                plan.target_studied.append((key, ord_))
                continue
            if not studied and (dqueue, dflags) == (squeue, sflags):
                continue  # status already the same (second run)
            kind = "progress" if studied else "state"
            plan.pairs.append(CardPair(scid, dcid, key, ord_, kind, None if dst_ord == ord_ else dst_ord))

        if src.tags:
            missing = [t for t in src.tags if not dst.has_tag(t)]
            if missing:
                plan.tags[dst.id] = missing

        if kinds.get(src.mid) != "upstream" or kinds.get(dst.mid) != "fork":
            continue
        plan.personal_possible = True
        touched = plan.version == "v3" or (stamp is not None and src.mod != stamp)
        if personal and touched:
            plan.personal.extend(_personal_edits(src.note_type(), src, dst, kanji_key(src["Kanji"]), originals))
    return plan


def _personal_edits(src_model, src, dst, key, originals) -> list:
    out = []
    orig = (originals or {}).get("notes", {}).get(key, {})
    for name, label, target, same_as in PERSONAL_FIELDS:
        actual = _resolve(src_model, name)
        if not actual:
            continue
        value = src[actual].strip()
        if not value or (name in orig and field_hash(value) == orig[name]):
            continue
        if any(value == dst[f].strip() for f in same_as if f in dst):
            continue
        if target == "Bedeutung-Override" and dst[target].strip() and value != dst[target].strip():
            target = "Notiz"  # the fork already overrides the keyword; keep it and note the user's version
        out.append(PersonalEdit(dst.id, key, label, value, target))
    return out


def _copy_progress(src, dst) -> None:
    if getattr(dst, "original_position", 0) is None and dst.type == 0:
        dst.original_position = dst.due  # "Zurücksetzen" later puts the card back into book order
    for attr in CARD_ATTRS:
        setattr(dst, attr, getattr(src, attr))
    for attr in CARD_ATTRS_OPTIONAL:
        if hasattr(src, attr) and hasattr(dst, attr):
            setattr(dst, attr, getattr(src, attr))


def _notiz_line(label: str, value: str) -> str:
    return f"<b>Eigene {label}:</b> {value}"


def apply_plan(col, plan: Plan, copy_deck_options: bool = True, progress=None) -> dict:
    """Transfer scheduling, review history, tags and own edits. Make a backup before calling this."""
    if plan.blocked:
        raise ValueError("Karten in gefilterten Stapeln: bitte die gefilterten Stapel zuerst leeren.")

    # Cards: one batch through Anki's API, so mtime/usn are set and the next normal sync uploads them.
    cards = []
    for i, pair in enumerate(plan.pairs):
        src, dst = col.get_card(pair.src), col.get_card(pair.dst)
        if pair.kind == "progress":
            _copy_progress(src, dst)
        else:
            dst.queue, dst.flags = src.queue, src.flags
        cards.append(dst)
        if progress and i % 200 == 0:
            progress(i, len(plan.pairs))
    for i in range(0, len(cards), 500):
        col.update_cards(cards[i : i + 500], skip_undo_entry=True)

    # Review history: copied with fresh ids (ids are millisecond timestamps, so +1 ms keeps the order).
    used = set(col.db.list("select id from revlog"))
    usn = col.usn()
    rows = []
    for pair in plan.pairs:
        if pair.kind != "progress":
            continue
        for rid, *values in _missing_reviews(col, pair):
            new_id = rid + 1
            while new_id in used:
                new_id += 1
            used.add(new_id)
            rows.append((new_id, pair.dst, usn, *values))
    if rows:
        col.db.executemany(
            f"insert into revlog (id, cid, usn, {', '.join(REVLOG_COLS)}) values (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows
        )

    # Tags and own edits.
    by_note: dict = {}
    for nid in plan.tags:
        by_note.setdefault(nid, [])
    for edit in plan.personal:
        by_note.setdefault(edit.dst_nid, []).append(edit)
    notes = []
    for nid, edits in by_note.items():
        note = col.get_note(nid)
        for tag in plan.tags.get(nid, []):
            note.add_tag(tag)
        for edit in edits:
            text = _notiz_line(edit.label, edit.value) if edit.target == "Notiz" else edit.value
            current = note[edit.target]
            if text in current:
                continue  # already carried over (second run)
            note[edit.target] = f"{current}<br><br>{text}" if current.strip() else text
        notes.append(note)
    if notes:
        col.update_notes(notes, skip_undo_entry=True)

    options = 0
    if copy_deck_options:
        options = _copy_deck_options(col, plan)

    return {
        "progress": sum(p.kind == "progress" for p in plan.pairs),
        "state": sum(p.kind == "state" for p in plan.pairs),
        "reviews": len(rows),
        "notes": len(notes),
        "decks_options": options,
    }


def _reviews(col, cid) -> list:
    return col.db.all(f"select id, {', '.join(REVLOG_COLS)} from revlog where cid = ? order by id", cid)


def _missing_reviews(col, pair) -> list:
    """Source reviews that the target card doesn't have yet."""
    have = _reviews(col, pair.dst)
    taken = set()
    out = []
    for rid, *values in _reviews(col, pair.src):
        match = next(
            (i for i, (tid, *tvalues) in enumerate(have)
             if i not in taken and abs(tid - rid) <= COPY_WINDOW_MS and tvalues == values),
            None,
        )
        if match is None:
            out.append((rid, *values))
        else:
            taken.add(match)
    return out


def _home_deck(col, cid) -> int:
    did, odid = col.db.first("select did, odid from cards where id = ?", cid)
    return odid or did


def _copy_deck_options(col, plan: Plan) -> int:
    """Give the target's decks the options preset (limits, FSRS parameters) of the source deck."""
    src_decks = Counter(_home_deck(col, p.src) for p in plan.pairs)
    if not src_decks:
        src_nids = [s for s, _, _ in plan.note_pairs]
        if not src_nids:
            return 0
        src_decks = Counter(col.db.list(f"select did from cards where nid in ({','.join(map(str, src_nids[:500]))})"))
    src_deck = col.decks.get(src_decks.most_common(1)[0][0], default=False)
    if not src_deck or src_deck.get("dyn"):
        return 0
    conf_id = src_deck["conf"]
    dst_nids = [d for _, d, _ in plan.note_pairs]
    dst_decks = set()
    for i in range(0, len(dst_nids), 500):
        chunk = ",".join(map(str, dst_nids[i : i + 500]))
        dst_decks.update(col.db.list(f"select distinct case when odid then odid else did end from cards where nid in ({chunk})"))
    changed = 0
    for did in dst_decks:
        deck = col.decks.get(did, default=False)
        if deck and not deck.get("dyn") and deck.get("conf") != conf_id:
            deck["conf"] = conf_id
            col.decks.save(deck)
            changed += 1
    return changed


def verify_plan(col, plan: Plan) -> list[str]:
    """Compare every transferred card with its original. Returns problems (empty = everything matches)."""
    problems = []
    for pair in plan.pairs:
        src, dst = col.get_card(pair.src), col.get_card(pair.dst)
        name = f"{pair.kanji} Karte {pair.ord + 1}"
        if pair.kind == "state":
            if (src.queue, src.flags) != (dst.queue, dst.flags):
                problems.append(f"{name}: Status weicht ab")
            continue
        attrs = CARD_ATTRS + tuple(a for a in CARD_ATTRS_OPTIONAL if hasattr(src, a))
        diff = [a for a in attrs if getattr(src, a) != getattr(dst, a)]
        if diff:
            problems.append(f"{name}: {', '.join(diff)} weichen ab")
        missing = _missing_reviews(col, pair)
        if missing:
            problems.append(f"{name}: {len(missing)} Wiederholungen fehlen im Verlauf")
    for edit in plan.personal:
        note = col.get_note(edit.dst_nid)
        if edit.value not in note[edit.target]:
            problems.append(f"{edit.kanji}: eigene {edit.label} fehlt")
    for nid, tags in plan.tags.items():
        note = col.get_note(nid)
        if any(not note.has_tag(t) for t in tags):
            problems.append(f"Notiz {nid}: Schlagwörter fehlen")
    return problems


def delete_source(col, plan: Plan) -> tuple[int, int]:
    """Delete the matched source notes, then source decks that are left empty. Returns (notes, decks).

    Fork -> upstream: the fork's primitives have no partner and stay, so the fork's deck stays too.
    """
    src_nids = [s for s, _, _ in plan.note_pairs]
    decks = set()
    for i in range(0, len(src_nids), 500):
        chunk = ",".join(map(str, src_nids[i : i + 500]))
        decks.update(col.db.list(f"select distinct case when odid then odid else did end from cards where nid in ({chunk})"))
    if src_nids:
        col.remove_notes(src_nids)
    removed = len(src_nids)
    keep = {DEFAULT_DECK_ID}
    dst_nids = [d for _, d, _ in plan.note_pairs]
    for i in range(0, len(dst_nids), 500):
        chunk = ",".join(map(str, dst_nids[i : i + 500]))
        keep.update(col.db.list(f"select distinct case when odid then odid else did end from cards where nid in ({chunk})"))
    removed_decks = 0
    for did in decks:
        deck = col.decks.get(did, default=False)
        if not deck or did in keep or deck.get("dyn"):
            continue
        if col.decks.card_count(did, include_subdecks=True) == 0 and not list(col.decks.children(did)):
            col.decks.remove([did])
            removed_decks += 1
    return removed, removed_decks

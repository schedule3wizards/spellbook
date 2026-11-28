"""Stat-block schemas for the spellbook (pure functions, stdlib only).

Three kinds, each with normalised field names (every key always present, null when absent):
  monster  name ac hd hp move attacks damage no_appearing save_as morale treasure_type xp alignment
  class    name xp_by_level hd saves weapons armour abilities
  item     name kind cost_gp weight damage ac
plus `raw` (the source fields no schema field takes, or the source text of a field that was
normalised) and `derived` (parsed forms the generators read, such as treasure letters).

Publisher styles read here:
  BFRPG layout   "Armor Class:", "Hit Dice:", "No. of Attacks:" ... one label per line, value to
                 the right (pdftotext -layout), the monster name on the line above
  BFRPG json     the jmhimara mirror's monsters.json and equipment.json
  Dark Dungeons  "Type:", "Habitat:", "Wandering Group:" ... three monsters side by side; labels
                 are right-aligned to a colon column that is the same for every label of a column
  BFRPG classes  the mirror's class.qmd: an advancement table and a saving-throw table per class
"""

from __future__ import annotations

import re

MONSTER_FIELDS = ("name", "ac", "hd", "hp", "move", "attacks", "damage", "no_appearing",
                  "save_as", "morale", "treasure_type", "xp", "alignment")
CLASS_FIELDS = ("name", "xp_by_level", "hd", "saves", "weapons", "armour", "abilities")
ITEM_FIELDS = ("name", "kind", "cost_gp", "weight", "damage", "ac")

LABEL_MAP = {
    "armor class": "ac", "armour class": "ac", "ac": "ac",
    "hit dice": "hd", "hd": "hd",
    "no. of attacks": "attacks", "# of attacks": "attacks", "attacks": "attacks",
    "damage": "damage",
    "movement": "move", "move": "move",
    "no. appearing": "no_appearing",
    "save as": "save_as",
    "morale": "morale",
    "treasure type": "treasure_type",
    "xp": "xp", "xp value": "xp",
    "alignment": "alignment",
}
BFRPG_LABELS = ("Armor Class", "Hit Dice", "No. of Attacks", "Damage", "Movement",
                "No. Appearing", "Save As", "Morale", "Treasure Type", "XP")
BFRPG_LABEL_RE = re.compile(
    r"^(Armor Class|Hit Dice|No\. of Attacks|Damage|Movement|No\. Appearing|Save As|Morale|"
    r"Treasure Type|XP):\s*(.*)$"
)
DICE_RE = re.compile(r"\b\d*d\d+(?:[+-]\d+)?(?:x\d[\d,]*)?", re.IGNORECASE)


def _ws(s: str) -> str:
    return " ".join(s.replace("\u00a0", " ").split())


def clean_value(v: str) -> tuple[str, bool]:
    """Collapse whitespace; repair U+FFFD (a lost apostrophe or quote in the source file).
    Returns (value, repaired)."""
    v = _ws(v)
    if "\ufffd" not in v:
        return v, False
    v = re.sub(r"(\d)\ufffd", r"\1'", v)
    v = v.replace("\ufffd", "").strip()
    return _ws(v), True


def parse_treasure_letters(text: str | None) -> dict:
    """Treasure type letters of a monster. `individual` letters are carried by each creature
    ("Q, R each"), `lair` letters are found in the lair ("B, L, M in lair"), `default` letters
    carry no marker. A letter group takes the marker that follows it."""
    out = {"individual": [], "lair": [], "default": [], "special": False}
    if not text:
        return out
    t = _ws(text)
    if t.lower() in ("none", "nil", "-", ""):
        return out
    out["special"] = bool(re.search(r"special|plus", t, re.IGNORECASE))
    pending: list[str] = []
    for m in re.finditer(r"\beach\b|\bin (?:the )?lair\b|\b[A-Za-z]\b", t, re.IGNORECASE):
        tok = m.group(0)
        if len(tok) == 1:
            if tok.isupper():
                pending.append(tok)
        elif tok.lower() == "each":
            out["individual"] += pending
            pending = []
        else:
            out["lair"] += pending
            pending = []
    out["default"] = pending
    return out


def parse_number_appearing(text: str | None) -> dict:
    """"2d4, Wild 5d4, Lair 5d4" -> {"base": "2d4", "wild": "5d4", "lair": "5d4"}. A bare dice
    expression is the base; Wild-only or Lair-only entries leave base null."""
    out = {"base": None, "wild": None, "lair": None}
    if not text:
        return out
    t = _ws(text)
    for key, pat in (("wild", r"wild\s+(\d*d\d+(?:[+-]\d+)?|\d+)"),
                     ("lair", r"lair\s+(\d*d\d+(?:[+-]\d+)?|\d+)")):
        m = re.search(pat, t, re.IGNORECASE)
        if m:
            out[key] = m.group(1)
    first = re.split(r",", t)[0].strip()
    if re.fullmatch(r"\d*d\d+(?:[+-]\d+)?|\d+", first):
        out["base"] = first
    return out


def hd_dice(hd: str | None) -> tuple[int, int, int] | None:
    """Hit dice as (dice, sides, bonus): "3+1" -> (3, 8, 1); "1/2 (1d4 HP)" -> (1, 4, 0);
    "2* (9hp)" -> (2, 8, 0). None when unreadable."""
    if not hd:
        return None
    t = _ws(hd)
    m = re.search(r"(\d+)d(\d+)\s*(?:hp|hit points)?", t, re.IGNORECASE)
    half = t.startswith(("1/2", chr(0xBD)))
    if half and m:
        return int(m.group(1)), int(m.group(2)), 0
    if half:
        return 1, 4, 0
    m = re.match(r"^(\d+)\*{0,2}\s*(?:([+-])\s*(\d+))?", t)
    if not m:
        return None
    bonus = int(m.group(3)) if m.group(3) else 0
    if m.group(2) == "-":
        bonus = -bonus
    return int(m.group(1)), 8, bonus


def hp_of(hd: str | None) -> str | None:
    if not hd:
        return None
    m = re.search(r"\((\d+)\s*hp\)", hd, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r"\((\d*d\d+)\s*hp\)", hd, re.IGNORECASE)
    return m.group(1) if m else None


def monster_from_fields(name: str | None, fields: list[tuple[str, str]], style: str) -> dict:
    """A monster block from (label, value) pairs. Labels the schema does not take, and the
    source text of normalised fields that needed parsing, land in `raw`."""
    rec: dict = {k: None for k in MONSTER_FIELDS}
    rec["name"] = _ws(name).rstrip("*").strip() if name else None
    raw: dict[str, str] = {}
    repaired = False
    wand = lair = None
    for label, value in fields:
        value, rep = clean_value(value)
        repaired = repaired or rep
        key = LABEL_MAP.get(_ws(label).rstrip(":").lower())
        low = _ws(label).rstrip(":").lower()
        if low == "wandering group":
            wand = value
            continue
        if low == "lair group":
            lair = value
            continue
        if key is None:
            raw[_ws(label).rstrip(":")] = value
            continue
        if rec[key] is None:
            rec[key] = value or None
        else:
            raw[_ws(label).rstrip(":")] = value
    derived: dict = {}
    if style == "dd":
        wd, wt = _group(wand)
        ld, lt = _group(lair)
        if wand is not None:
            raw["Wandering Group"] = wand
        if lair is not None:
            raw["Lair Group"] = lair
        parts = []
        if wd:
            parts.append(wd)
        if ld:
            parts.append(f"Lair {ld}")
        rec["no_appearing"] = ", ".join(parts) or None
        derived["treasure"] = {"individual": wt, "lair": lt, "default": [], "special": False}
        rec["treasure_type"] = "; ".join(
            x for x in ((f"{','.join(wt)} each" if wt else None),
                        (f"{','.join(lt)} in lair" if lt else None)) if x) or "None"
        saves = {k: v for k, v in raw.items() if k.startswith("vs ")}
        if saves:
            derived["saves"] = saves
            rec["save_as"] = "/".join(saves.values()) + " (death/wand/paralyse/breath/spell)"
    else:
        derived["treasure"] = parse_treasure_letters(rec["treasure_type"])
    derived["no_appearing"] = parse_number_appearing(rec["no_appearing"])
    derived["hd_dice"] = hd_dice(rec["hd"])
    rec["hp"] = hp_of(rec["hd"])
    if rec["hd"] and style == "dd":
        rec["hd"] = re.sub(r"\s*\(\d+\s*hp\)", "", rec["hd"]).strip()
    if rec["damage"] is None and rec["attacks"]:
        found = DICE_RE.findall(rec["attacks"])
        if found:
            rec["damage"] = "/".join(found)
            raw["damage_from"] = "attacks"
    rec["raw"] = raw
    rec["derived"] = derived
    rec["warnings"] = ["repaired U+FFFD in source text"] if repaired else []
    rec["missing"] = [k for k in MONSTER_FIELDS if rec[k] is None]
    return rec


def _group(value: str | None) -> tuple[str | None, list[str]]:
    """"1d10 (Nil)" -> ("1d10", []); "1d4 (U)" -> ("1d4", ["U"])."""
    if not value:
        return None, []
    m = re.match(r"^(.*?)\s*\(([^)]*)\)\s*$", value)
    if not m:
        return value.strip() or None, []
    letters = [] if m.group(2).strip().lower() in ("nil", "none", "-") else \
        re.findall(r"\b([A-Z])\b", m.group(2))
    return m.group(1).strip() or None, letters


# --------------------------------------------------------------------------- BFRPG layout


def _col_text(line: str, x: int) -> str:
    """The text of `line` from column x to the first run of 4+ spaces (the next column)."""
    seg = line[x:]
    return re.split(r"\s{4,}", seg.strip(), maxsplit=1)[0] if seg.strip() else ""


def parse_bfrpg_layout(text: str) -> list[dict]:
    """Monster blocks in one layout page: [{name, fields, line}]. The label column of each block
    sits at the x of its `Armor Class:` line; the name is the nearest line above at that x."""
    lines = text.split("\n")
    out = []
    for i, ln in enumerate(lines):
        m = re.match(r"^(\s*)Armor Class:\s*(\S.*)?$", ln)
        if not m:
            continue
        x = len(m.group(1))
        fields: list[tuple[str, str]] = []
        j = i
        val_x = None
        while j < len(lines) and j < i + 16:
            seg = lines[j][x:]
            lm = BFRPG_LABEL_RE.match(seg.strip()) if seg[:1] not in (" ",) else None
            if lm:
                rest = seg.split(":", 1)[1]
                val_x = x + seg.index(":") + 1 + (len(rest) - len(rest.lstrip()))
                fields.append((lm.group(1), _col_text(lines[j], val_x) if lm.group(2) else ""))
                if lm.group(1) == "XP":
                    break
            elif fields and lines[j].strip() and val_x is not None \
                    and abs((len(lines[j]) - len(lines[j].lstrip())) - val_x) <= 1:
                lab, val = fields[-1]
                fields[-1] = (lab, f"{val} {_col_text(lines[j], val_x)}".strip())
            elif not lines[j].strip():
                pass
            else:
                break
            j += 1
        labels = {f[0] for f in fields}
        if len(labels) < 7:
            continue
        name = None
        for k in range(i - 1, max(-1, i - 4), -1):
            cand = _col_text(lines[k], x) if lines[k][x:x + 1].strip() else ""
            if cand:
                words = cand.split()
                if len(words) <= 6 and not cand.endswith((".", ",")) and not cand.isdigit():
                    name = cand
                break
        out.append({"name": name, "fields": fields, "line": i + 1})
    return out


# --------------------------------------------------------------------------- Dark Dungeons

DD_LABELS = (
    "Type", "Habitat", "Wandering Group", "Lair Group", "Move", "Armour Class", "Hit Dice",
    "Attack Bonus", "Attacks", "vs Death/Poison", "vs Wand", "vs Paralyse/Petrify",
    "vs Dragon Breath", "vs Rod/Staff/Spell", "Alignment", "Intelligence", "Morale", "XP Value",
)
DD_LABEL_RE = re.compile(
    r"(" + "|".join(re.escape(x) for x in DD_LABELS) + r"):(?=\s|$)"
)


def parse_dd_layout(text: str) -> tuple[list[dict], int]:
    """Dark Dungeons monster blocks in one layout page: [{name, fields, line}], and the number
    of columns whose name could not be read. Each label is centred in its column, so a
    segment belongs to the column whose Type: segment has the nearest centre."""
    lines = text.split("\n")
    out = []
    unresolved = 0
    for i, ln in enumerate(lines):
        tys = [m for m in re.finditer(r"Type:", ln)]
        if not tys or i == 0:
            continue
        ncol = len(tys)
        centers = []
        for k, m in enumerate(tys):
            end = tys[k + 1].start() if k + 1 < ncol else len(ln)
            seg_end = m.start() + len(ln[m.start():end].rstrip())
            centers.append((m.start() + seg_end) / 2)
        names = _dd_names(lines, i, ncol)
        cur: list[list[tuple[str, str]]] = [[] for _ in range(ncol)]
        last_val_x: list[int | None] = [None] * ncol
        j = i
        blank_run = 0
        done = 0
        while j < len(lines) and j < i + 60:
            line = lines[j]
            if not line.strip():
                blank_run += 1
                if blank_run > 3 and done:
                    break
                j += 1
                continue
            blank_run = 0
            found = list(DD_LABEL_RE.finditer(line))
            if not found:
                took = 0
                for m2 in re.finditer(r"\S+(?: \S+)*", line):
                    c = next((q for q in range(ncol)
                              if last_val_x[q] is not None
                              and abs(m2.start() - last_val_x[q]) <= 2 and cur[q]), None)
                    if c is not None and cur[c][-1][0] in ("Attacks", "Habitat"):
                        lab, val = cur[c][-1]
                        cur[c][-1] = (lab, _join_wrapped(val, m2.group()))
                        took += 1
                if took == 0 and done >= ncol:
                    break
                j += 1
                continue
            for k, fm in enumerate(found):
                end = found[k + 1].start() if k + 1 < len(found) else len(line)
                seg_end = fm.start() + len(line[fm.start():end].rstrip())
                center = (fm.start() + seg_end) / 2
                c = min(range(ncol), key=lambda q: abs(centers[q] - center))
                lab = fm.group(1)
                if lab == "XP Value":
                    done += 1
                cur[c].append((lab, _ws(line[fm.end():end])))
                tail = line[fm.end():end]
                last_val_x[c] = fm.end() + (len(tail) - len(tail.lstrip()))
            j += 1
        for c in range(ncol):
            labs = {lab for lab, _ in cur[c]}
            if len(labs) < 8:
                continue
            nm = names[c] if c < len(names) else None
            if nm is None or not _plausible_name(nm) or not {"Armour Class", "Hit Dice"} <= labs:
                unresolved += 1
                continue
            out.append({"name": nm, "fields": cur[c], "line": i + 1})
    return out, unresolved


def _plausible_name(name: str) -> bool:
    """A monster name: at most 6 words, capitalised, no sentence punctuation."""
    words = name.split()
    return 1 <= len(words) <= 6 and name[:1].isupper() and ":" not in name \
        and not name.endswith((".", ","))


def _join_wrapped(prev: str, more: str) -> str:
    """Join a wrapped value: a trailing hyphen followed by a lower-case word is a split word."""
    if prev.endswith("-") and more[:1].islower() and len(prev) > 1 and prev[-2].isalpha():
        return prev[:-1] + more
    return _ws(f"{prev} {more}")


def _dd_names(lines: list[str], i: int, ncol: int) -> list[str | None]:
    """The names above a `Type:` line: split on 2+ spaces, then on `) ` before a capital."""
    for k in range(i - 1, max(-1, i - 4), -1):
        if lines[k].strip():
            parts = [p.strip() for p in re.split(r"\s{2,}", lines[k].strip()) if p.strip()]
            if len(parts) < ncol:
                parts = [q.strip() for p in parts for q in re.split(r"(?<=\))\s+(?=[A-Z])", p)]
            if len(parts) == ncol:
                return parts
            return [None] * ncol
    return [None] * ncol


# --------------------------------------------------------------------------- json sources


def monster_from_json(entry: dict) -> dict:
    """One entry of the mirror's monsters.json. Keys carry a trailing colon; "Save As: Fighter:"
    is a key whose value is the level."""
    name = entry.get("Name")
    fields = []
    for k, v in entry.items():
        if k == "Name" or not k.strip():
            continue
        kk = _ws(k)
        if kk.lower().startswith("save as") and kk.lower() != "save as:":
            fields.append(("Save As", f"{kk[len('Save As:'):].strip()} {v}".strip()))
            continue
        fields.append((kk, str(v)))
    rec = monster_from_fields(name, fields, "bfrpg")
    if rec["treasure_type"]:
        rec["treasure_type"] = re.sub(r"^\s*None\s*$", "None", rec["treasure_type"]).strip()
        rec["derived"]["treasure"] = parse_treasure_letters(rec["treasure_type"])
    return rec


def cost_gp(price: str | None) -> float | None:
    """"4 gp" -> 4.0; "15 sp" -> 1.5; "5 cp" -> 0.05; "1 pp" -> 5.0; None when unreadable."""
    if not price:
        return None
    m = re.match(r"^\s*([\d,]+(?:\.\d+)?)\s*(pp|gp|ep|sp|cp)\b", price.lower())
    if not m:
        return None
    rate = {"pp": 5.0, "gp": 1.0, "ep": 0.5, "sp": 0.1, "cp": 0.01}[m.group(2)]
    return round(float(m.group(1).replace(",", "")) * rate, 4)


def items_from_json(groups: list[list[dict]]) -> list[dict]:
    """The mirror's equipment.json: lists of dicts keyed Item, Weapon or Armor Type."""
    out = []
    for g in groups:
        for e in g:
            if "Weapon" in e:
                name, kind = e["Weapon"], "weapon"
            elif "Armor Type" in e:
                name, kind = e["Armor Type"], "armour"
            else:
                name = e.get("Item")
                kind = "mount" if re.search(r"horse|pony|mule|donkey|camel", name or "", re.I) \
                    else "gear"
            if not name:
                continue
            ac_raw = e.get("AC")
            out.append({
                "name": _ws(name), "kind": kind, "cost_gp": cost_gp(e.get("Price")),
                "weight": _ws(e["Weight"]) if e.get("Weight") not in (None, "") else None,
                "damage": _ws(e["Dmg."]) if e.get("Dmg.") else None,
                "ac": _ws(ac_raw) if ac_raw else None,
                "raw": {k: v for k, v in e.items()
                        if k not in ("Weapon", "Armor Type", "Item", "Weight", "Dmg.", "AC")},
                "derived": {},
                "warnings": [],
                "missing": [],
            })
    for it in out:
        it["missing"] = [k for k in ITEM_FIELDS if it[k] is None]
    return out


# --------------------------------------------------------------------------- classes (qmd)


def _grid_rows(block: list[str]) -> list[list[str]]:
    rows = []
    for ln in block:
        if ln.startswith("|"):
            cells = [_ws(c) for c in ln.strip().strip("|").split("|")]
            if any(cells):
                rows.append(cells)
    return rows


def _tables_in(section: list[str]) -> list[list[list[str]]]:
    """Pipe and grid tables of a markdown section as lists of rows (separator rows dropped)."""
    out, cur = [], []
    for ln in section + [""]:
        if ln.startswith(("|", "+")):
            cur.append(ln)
            continue
        if cur:
            rows = []
            for c in cur:
                if c.startswith("|") and not re.match(r"^\|\s*:?-{2,}", c):
                    cells = [_ws(x.replace("*", "")) for x in c.strip().strip("|").split("|")]
                    if any(cells):
                        rows.append(cells)
            out.append(rows)
            cur = []
    return out


def parse_classes_qmd(text: str) -> list[dict]:
    """Class blocks from the mirror's class.qmd: each `## Name` section with an advancement
    table (Level, Exp. Points, Hit Dice) and a saving throw table (Level, then the five saves).
    weapons / armour are the sentences of the section that name them (prose: kept for reading,
    not for copying into a product); abilities are the bold terms of the section plus the
    columns of a Thief Abilities table."""
    sections: list[tuple[str, list[str]]] = []
    for ln in text.split("\n"):
        m = re.match(r"^##\s+(.*?)\s*$", ln)
        if m:
            sections.append((m.group(1), []))
        elif sections:
            sections[-1][1].append(ln.rstrip("\r"))
    out = []
    for title, body in sections:
        tabs = _tables_in(body)
        adv = next((t for t in tabs
                    if any(r and r[0].lower() == "level" and any("exp" in c.lower() for c in r)
                           for r in t)), None)
        if adv is None:
            continue
        head_i = next(i for i, r in enumerate(adv) if r and r[0].lower() == "level")
        head = adv[head_i]
        xp_col = next(i for i, c in enumerate(head) if "exp" in c.lower())
        hd_col = next((i for i, c in enumerate(head) if "hit dice" in c.lower()), None)
        xp_by_level: dict[str, int] = {}
        hd_by_level: dict[str, str] = {}
        for r in adv[head_i + 1:]:
            if not r or not r[0].strip().isdigit() or len(r) <= xp_col:
                continue
            lvl = r[0].strip()
            try:
                xp_by_level[lvl] = int(r[xp_col].replace(",", ""))
            except ValueError:
                continue
            if hd_col is not None and len(r) > hd_col:
                hd_by_level[lvl] = r[hd_col]
        saves = {}
        sv = next((t for t in tabs if t and t[0] and t[0][0].lower() == "level"
                   and any("death" in c.lower() for c in t[0])), None)
        if sv:
            cols = sv[0]
            for r in sv[1:]:
                if r and len(r) == len(cols):
                    saves[r[0]] = {cols[i]: r[i] for i in range(1, len(cols))}
        prose = " ".join(x for x in body if x and not x.startswith(("|", "+", ":", "`")))
        sentences = re.split(r"(?<=[.!?])\s+", _ws(re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", prose)))
        weapons = next((s for s in sentences if re.search(r"\bweapons?\b", s, re.I)
                        and re.search(r"\b(use|may|can|only|any)\b", s, re.I)), None)
        armour = next((s for s in sentences if re.search(r"\barmou?r\b", s, re.I)
                       and re.search(r"\b(wear|may|can|any|no)\b", s, re.I)), None)
        abilities = re.findall(r"\*\*([^*]{3,40})\*\*", prose)
        for t in tabs:
            if t and t[0] and any("climb" in c.lower() for c in t[0]):
                abilities += [c for c in t[0] if c.lower() != "level"]
        hd_die = re.match(r"^\d+(d\d+)", hd_by_level["1"]).group(1) if "1" in hd_by_level and \
            re.match(r"^\d+(d\d+)", hd_by_level["1"]) else None
        out.append({
            "name": title, "xp_by_level": xp_by_level, "hd": hd_die, "saves": saves or None,
            "weapons": weapons, "armour": armour, "abilities": sorted(set(abilities)) or None,
            "raw": {"hd_by_level": hd_by_level, "advancement_columns": head,
                    "prose_fields": ["weapons", "armour"]},
            "derived": {},
            "warnings": [] if saves else ["no saving throw table found in the section"],
            "missing": [k for k, v in (("xp_by_level", xp_by_level), ("hd", hd_die),
                                        ("saves", saves), ("weapons", weapons),
                                        ("armour", armour), ("abilities", abilities)) if not v],
        })
    return out

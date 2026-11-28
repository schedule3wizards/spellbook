"""Generator procedures for the spellbook: data-driven, built only from copy and facts material.

A procedure is a list of steps in procedures.json (steps name tables by selector, never by code).
`run_procedure` walks the steps with one seeded Random, rolls on the extracted tables, looks up
stat blocks, and returns a JSON-able record: every roll with its table id and source tag, the
gaps (a step whose table is not in a copy or facts source, or is not runtime_ok under runtime),
and `runtime_safe` (true when every step drew on a runtime_ok source).

The rule: a reference-class table or block is never selected, in any mode. Under runtime=True a
facts table is not selected either unless its document is runtime_ok. A step with no usable
source is recorded as a gap and the procedure goes on with what it has.

Selector fields (all optional; a table must match every field given):
  doc      substring of the document slug         page     exact page
  title    regex searched in the title            label    exact label
  kind     "roll" (default) or "keyed"            die      exact die ("d%", "2d6")
  has_text regex searched in the row text         index    exact index on the page
  studio   "<path>#<name>" in a studio baked json under the studio root
  key      a keyed table with this row key (a letter; a level matches "4-5" and "8+")
"""

from __future__ import annotations

import difflib
import json
import random
import re
from pathlib import Path

import spellbook_tables as tb

ALLOWED = ("copy", "facts")
COIN_WORDS = ("copper", "silver", "electrum", "gold", "platinum")
EXPR_RE = re.compile(r"(\d*d\d+(?:[+-]\d+)?)?(?:\s*x\s*([\d,]+))?", re.IGNORECASE)


class Gap(Exception):
    """A step that cannot run from a usable source; the message names what is missing."""


# --------------------------------------------------------------------------- context


class Ctx:
    def __init__(self, tables: list[dict], blocks: list[dict], docs: dict[str, dict],
                 rng: random.Random, runtime: bool,
                 studio_root: Path | None = None) -> None:
        self.tables = tables
        self.blocks = blocks
        self.docs = docs
        self.rng = rng
        self.runtime = runtime
        self.studio_root = studio_root
        self.rolls: list[dict] = []
        self.gaps: list[dict] = []
        self.sources: list[str] = []
        self.runtime_safe = True

    def usable(self, rec: dict) -> bool:
        if rec["use_class"] not in ALLOWED:
            return False
        return rec["runtime_ok"] if self.runtime else True

    def note_source(self, rec: dict) -> None:
        if rec["source"] not in self.sources:
            self.sources.append(rec["source"])
        if not rec["runtime_ok"]:
            self.runtime_safe = False


def key_matches(row_key: str, key: str) -> bool:
    """A row key matches `key` exactly (a letter) or, for a level number, a row "4-5" / "8+"."""
    rk = row_key.strip().rstrip("*").strip()
    if rk.lower() == key.lower():
        return True
    if key.isdigit():
        n = int(key)
        m = re.fullmatch(r"(\d+)\s*[-\u2013]\s*(\d+)", rk)
        if m:
            return int(m.group(1)) <= n <= int(m.group(2))
        m = re.fullmatch(r"(\d+)\+", rk)
        if m:
            return n >= int(m.group(1))
    return False


def contents_words(value: str) -> str:
    """A studio row's contents value as words: underscores become spaces, the first word
    and every word longer than four letters are capitalised ("monster_with_treasure" is
    "Monster with Treasure", the same wording the store's own stocking table carries)."""
    words = value.replace("_", " ").split()
    return " ".join(w.capitalize() if i == 0 or len(w) > 4 else w.lower()
                    for i, w in enumerate(words))


STUDIO_TREASURE_FIELDS = (("cp", "Copper x100"), ("sp", "Silver x100"), ("ep", "Electrum x100"),
                          ("gp", "Gold x100"), ("pp", "Platinum x100"), ("gems", "Gems"),
                          ("jewellery", "Jewellery"), ("magic", "Magic Items"))


def studio_level_key(row: dict) -> str | None:
    """A studio level row's key from its bounds: "3" for (3, 3), "8+" when max_level reaches
    99, "4-5" otherwise; None when a bound is not a number."""
    lo, hi = row.get("min_level"), row.get("max_level")
    for bound in (lo, hi):
        if isinstance(bound, bool) or not isinstance(bound, (int, float)):
            return None
    lo, hi = int(lo), int(hi)
    if lo == hi:
        return str(lo)
    if hi >= 99:
        return f"{lo}+"
    return f"{lo}-{hi}"


def studio_treasure_cell(pair: object) -> str | None:
    """A studio [pct, dice-or-count] pair as a treasure cell: "75% (1d8)", and "2% (1)" for
    [2, 1]; "0%" when the chance is 0, which parse_entries reads as nothing; None when the
    pair is not a [number, number-or-dice-text] pair."""
    if not isinstance(pair, list) or len(pair) != 2:
        return None
    pct, dice = pair
    if isinstance(pct, bool) or not isinstance(pct, (int, float)):
        return None
    if isinstance(dice, bool) or not isinstance(dice, (int, float, str)):
        return None
    if isinstance(dice, str) and not dice.strip():
        return None
    if pct == 0:
        return "0%"
    return f"{pct}% ({dice})"


def keyed_studio_table(path: str, name: str, entry: dict) -> dict | None:
    """A studio baked entry's levels rows as a store-shaped keyed treasure record: the key
    column is Level and the coin columns carry the x100 unit the source counts coins in.
    Any unusable bounds or treasure pair makes the whole record None, so the step reports
    its gap."""
    columns = ["Level"] + [column for _, column in STUDIO_TREASURE_FIELDS]
    rows = []
    for row in entry["levels"]:
        if not isinstance(row, dict):
            return None
        key = studio_level_key(row)
        if key is None:
            return None
        cells = []
        for field, _ in STUDIO_TREASURE_FIELDS:
            cell = studio_treasure_cell(row.get(field))
            if cell is None:
                return None
            cells.append(cell)
        rows.append({"key": key, "cells": cells})
    if not rows:
        return None
    return {"id": f"studio:{path}#{name}", "kind": "keyed", "die": None, "title": name,
            "columns": columns, "rows": rows, "coverage": "complete", "gaps": [],
            "overlaps": [], "use_class": "copy", "runtime_ok": True,
            "source": f"source: studio:{path}#{name} ({entry['source']})"}


def gem_studio_table(path: str, name: str, entry: dict, die: str) -> dict | None:
    """A studio baked entry's gem rows as a store-shaped roll record: the columns are Type
    and Value, each row keeps its lo/hi range and its cells are the grade as words and
    "<value_gp> gp". The treasure step reads the digits out of the second cell and the grade
    out of the first. A row without lo, hi, a grade text or a numeric value_gp makes the
    whole record None, so the step reports its gap."""
    rows = []
    for row in entry["rows"]:
        if not isinstance(row, dict) or "lo" not in row or "hi" not in row:
            return None
        grade, value = row.get("grade"), row.get("value_gp")
        if not isinstance(grade, str) or not grade.strip():
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        cells = [contents_words(grade), f"{value} gp"]
        rows.append({"lo": row["lo"], "hi": row["hi"], "text": " | ".join(cells),
                     "cells": cells})
    if not rows:
        return None
    return {"id": f"studio:{path}#{name}", "kind": "roll",
            "die": "d%" if die == "d100" else str(die), "title": name,
            "columns": ["Type", "Value"], "rows": rows, "coverage": "complete",
            "gaps": [], "overlaps": [], "use_class": "copy", "runtime_ok": True,
            "source": f"source: studio:{path}#{name} ({entry['source']})"}


def studio_table(studio_root: Path, ref: str) -> dict | None:
    """A studio baked-file roll table as a store-shaped record. `ref` is "<path>#<name>"
    relative to the studio root. Not usable -- None, so the step reports its gap -- when the
    file, the entry, the entry's source text or a row's lo/hi/contents is absent; an entry
    with a `levels` list is keyed from its bounds by keyed_studio_table, an entry whose rows
    carry value_gp is a gem value roll record built by gem_studio_table, and an unusable
    entry or row of either shape is refused the same way."""
    path, _, name = ref.partition("#")
    if not path or not name:
        return None
    try:
        data = json.loads((studio_root / path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entry = data.get(name) if isinstance(data, dict) else None
    if not isinstance(entry, dict) or not entry.get("source"):
        return None
    if isinstance(entry.get("levels"), list):
        return keyed_studio_table(path, name, entry)
    die = entry.get("die")
    rows = entry.get("rows")
    if not die or not isinstance(rows, list) or not rows:
        return None
    if any(isinstance(row, dict) and "value_gp" in row for row in rows):
        return gem_studio_table(path, name, entry, die)
    out_rows = []
    for row in rows:
        if not isinstance(row, dict) or "lo" not in row or "hi" not in row:
            return None
        if "contents" not in row:
            return None
        out_rows.append({"lo": row["lo"], "hi": row["hi"],
                         "text": contents_words(str(row["contents"]))})
    return {"id": f"studio:{path}#{name}", "kind": "roll",
            "die": "d%" if die == "d100" else str(die), "title": name, "rows": out_rows,
            "coverage": "complete", "gaps": [], "overlaps": [],
            "use_class": "copy", "runtime_ok": True,
            "source": f"source: studio:{path}#{name} ({entry['source']})"}


def select_tables(ctx: Ctx, sel: dict) -> list[dict]:
    kind = sel.get("kind", "roll")
    if "studio" in sel:
        if ctx.studio_root is None:
            return []
        table = studio_table(ctx.studio_root, sel["studio"])
        if table is None or table["kind"] != kind:
            return []
        if "die" in sel and table.get("die") != sel["die"]:
            return []
        if "key" in sel and not any(key_matches(r["key"], str(sel["key"]))
                                    for r in table["rows"] if table["kind"] == "keyed"):
            return []
        return [table]
    out = []
    for t in ctx.tables:
        if t["kind"] != kind or not ctx.usable(t):
            continue
        if "doc" in sel and sel["doc"] not in t["doc"]:
            continue
        if "page" in sel and t["page"] != sel["page"]:
            continue
        if "index" in sel and t["index"] != sel["index"]:
            continue
        if "label" in sel and t.get("label") != sel["label"]:
            continue
        if "die" in sel and t.get("die") != sel["die"]:
            continue
        if "title" in sel and not re.search(sel["title"], t.get("title") or "", re.IGNORECASE):
            continue
        if "has_text" in sel and not any(
            re.search(sel["has_text"], r["text"] if kind == "roll" else " ".join(r["cells"]),
                      re.IGNORECASE) for r in t["rows"]
        ):
            continue
        if "key" in sel and not any(key_matches(r["key"], str(sel["key"]))
                                    for r in t["rows"] if kind == "keyed"):
            continue
        out.append(t)
    if "doc" not in sel:
        out = [t for t in out if not t.get("dup_of")]
    return out


def resolve(ctx: Ctx, sels: dict | list[dict]) -> dict | None:
    """The first selector (in order) that names exactly one usable table, else None."""
    for sel in sels if isinstance(sels, list) else [sels]:
        hit = select_tables(ctx, sel)
        if len(hit) == 1:
            return hit[0]
        if len(hit) > 1:
            hit = [t for t in hit if t["coverage"] != "partial"] or hit
            if len(hit) == 1:
                return hit[0]
    return None


def roll_on(ctx: Ctx, table: dict, step_id: str, column: str | None = None,
            die: str | None = None, modifier: int = 0) -> dict:
    res = tb.roll_table(table, ctx.rng, column=column, die=die, modifier=modifier)
    rec = {"step": step_id, "table": table["id"], "source": table["source"],
           "use_class": table["use_class"], "runtime_ok": table["runtime_ok"],
           "title": table.get("title"), "die": res["die"], "roll": res["roll"],
           "adjusted": res["adjusted"], "range": [res["lo"], res["hi"]], "text": res["text"],
           "column": res["column"]}
    if res.get("cells"):
        rec["cells"] = res["cells"]
    ctx.rolls.append(rec)
    ctx.note_source(table)
    return rec


def roll_expr(ctx: Ctx, expr: str, step_id: str, what: str) -> dict:
    """Roll a dice expression with an optional multiplier ("5d6", "1d6x1,000", "3") and log it."""
    m = EXPR_RE.fullmatch(expr.strip().replace(" ", ""))
    if not m or not (m.group(1) or m.group(2)):
        n = re.fullmatch(r"\d+", expr.strip())
        if not n:
            raise Gap(f"cannot read the dice expression {expr!r}")
        return {"step": step_id, "what": what, "expr": expr, "value": int(expr)}
    spec = tb.parse_die(m.group(1)) if m.group(1) else None
    base = tb.roll_die(spec, ctx.rng) if spec else 1
    mult = int(m.group(2).replace(",", "")) if m.group(2) else 1
    rec = {"step": step_id, "what": what, "expr": expr, "dice": spec["die"] if spec else None,
           "dice_roll": base, "multiplier": mult, "value": base * mult}
    ctx.rolls.append(rec)
    return rec


# --------------------------------------------------------------------------- blocks


def name_key(name: str) -> str:
    t = re.sub(r"[*]", "", name.lower())
    return " ".join(sorted(re.findall(r"[a-z0-9]+", t)))


def find_block(ctx: Ctx, name: str) -> dict | None:
    """A monster block by name: exact normalised tokens first, then a close match (0.88). Only
    copy / facts blocks, runtime_ok under runtime."""
    pool = [b for b in ctx.blocks if b["kind"] == "monster" and ctx.usable(b) and b.get("name")]
    key = name_key(name)
    exact = [b for b in pool if name_key(b["name"]) == key]
    if exact:
        return sorted(exact, key=lambda b: (b["use_class"] != "copy", bool(b.get("dup_of"))))[0]
    keys = {name_key(b["name"]): b for b in pool}
    near = difflib.get_close_matches(key, list(keys), n=1, cutoff=0.88)
    return keys[near[0]] if near else None


# --------------------------------------------------------------------------- steps


def var_get(vars_: dict, path: str):
    cur = vars_
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def when_ok(vars_: dict, cond: dict | None) -> bool:
    if not cond:
        return True
    val = var_get(vars_, cond["var"])
    if "matches" in cond:
        return val is not None and re.search(cond["matches"], str(val), re.IGNORECASE) is not None
    if "present" in cond:
        return (val is not None) == bool(cond["present"])
    return bool(val)


def in_levels(levels: list[int], level: int) -> bool:
    return levels[0] <= level <= levels[1]


def step_roll(ctx: Ctx, step: dict, args: dict, vars_: dict) -> dict:
    table = resolve(ctx, step["select"])
    if table is None:
        raise Gap(step.get("gap") or f"no usable table for {step['select']}")
    mod = int(var_get(vars_, step["modifier_var"]) or 0) if step.get("modifier_var") else 0
    return roll_on(ctx, table, step["id"], column=step.get("column"), die=step.get("die"),
                   modifier=mod)


def step_wander(ctx: Ctx, step: dict, args: dict, vars_: dict) -> dict:
    level = int(args["level"])
    tried = []
    for opt in step["options"]:
        if not in_levels(opt["levels"], level):
            continue
        table = resolve(ctx, opt["select"])
        tried.append(opt["select"])
        if table is None:
            continue
        try:
            res = roll_on(ctx, table, step["id"], column=opt.get("column"))
        except tb.RollError as exc:
            if exc.code != "gap":
                raise
            ctx.rolls.append({"step": step["id"], "table": table["id"], "source":
                              table["source"], "refused": str(exc)})
            continue
        number = None
        cols = [c.lower() for c in (table.get("columns") or [])]
        if res.get("cells") and not opt.get("column"):
            res["text"] = res["cells"][0]
            for ci, c in enumerate(cols):
                if c.startswith("number") and ci < len(res["cells"]):
                    number = res["cells"][ci]
        res["name"] = re.sub(r"\*+$", "", res["text"]).strip()
        res["number_cell"] = number
        res["level"] = level
        return res
    raise Gap(step.get("gap") or f"no usable wandering table for level {level} "
                                 f"(tried {len(tried)} selectors)")


def step_monster(ctx: Ctx, step: dict, args: dict, vars_: dict) -> dict:
    name = var_get(vars_, step["name_from"])
    if not name:
        raise Gap("no monster name to look up")
    b = find_block(ctx, str(name))
    if b is None:
        raise Gap(f"no stat block for {name!r} in a {'runtime_ok ' if ctx.runtime else ''}"
                  "copy or facts source")
    ctx.note_source(b)
    return {"step": step["id"], "block": b["id"], "source": b["source"], "name": b["name"],
            "use_class": b["use_class"], "runtime_ok": b["runtime_ok"],
            **{k: b[k] for k in ("ac", "hd", "hp", "move", "attacks", "damage", "no_appearing",
                                 "save_as", "morale", "treasure_type", "xp", "alignment")},
            "no_appearing_parsed": b["derived"]["no_appearing"],
            "treasure_parsed": b["derived"]["treasure"]}


def step_number(ctx: Ctx, step: dict, args: dict, vars_: dict) -> dict:
    for path in step["prefer"]:
        val = var_get(vars_, path)
        if val and re.fullmatch(r"\d*d\d+(?:[+-]\d+)?|\d+", str(val).strip()):
            r = roll_expr(ctx, str(val).strip(), step["id"], "number appearing")
            return {"step": step["id"], "from": path, "expr": val, "count": r["value"],
                    "rolls": r}
    raise Gap("no number appearing readable from the table or the block")


def step_reaction(ctx: Ctx, step: dict, args: dict, vars_: dict) -> dict:
    return step_roll(ctx, step, args, vars_)


def step_morale(ctx: Ctx, step: dict, args: dict, vars_: dict) -> dict:
    rules = step["rule"] if isinstance(step["rule"], list) else [step["rule"]]
    rule = doc = None
    for cand in rules:
        d = ctx.docs.get(cand["doc"])
        if d and d["use_class"] in ALLOWED and (d["runtime_ok"] or not ctx.runtime):
            rule, doc = cand, d
            break
    if rule is None:
        raise Gap(step.get("gap") or "no morale rule document is usable")
    score = var_get(vars_, step["score_from"])
    if score is None:
        raise Gap("no morale score on the stat block")
    m = re.match(r"\s*(\d+)", str(score))
    if not m:
        raise Gap(f"cannot read morale {score!r}")
    morale = int(m.group(1))
    spec = tb.parse_die("2d6")
    roll = tb.roll_die(spec, ctx.rng)
    tag = f"source: {rule['doc']} p{rule['page']}"
    if tag not in ctx.sources:
        ctx.sources.append(tag)
    if not doc["runtime_ok"]:
        ctx.runtime_safe = False
    passed = morale >= 12 or roll <= morale
    rec = {"step": step["id"], "what": "morale check", "die": "2d6", "roll": roll,
           "morale": morale, "result": "stands" if passed else "breaks", "source": tag,
           "rule": rule.get("note")}
    ctx.rolls.append(rec)
    return rec


def parse_entries(cell: str) -> list[tuple[int, str]]:
    """"50% 6d6, 50% 6d6" -> [(50, "6d6"), (50, "6d6")]; "25% (1d6x1,000)" -> [(25,
    "1d6x1,000")]; "None" / "-" -> []."""
    c = cell.strip()
    if not c or c.lower() in ("none", "-"):
        return []
    out = []
    for m in re.finditer(r"(\d+)\s*%\s*(.*?)(?=,\s*\d+\s*%|\s+\d+\s*%|$)", c):
        out.append((int(m.group(1)), m.group(2).strip().strip("(),").strip()))
    return out


def add_gap(ctx: Ctx, step_id: str, gap: str) -> None:
    if not any(g["step"] == step_id and g["gap"] == gap for g in ctx.gaps):
        ctx.gaps.append({"step": step_id, "gap": gap})


def eval_treasure_row(ctx: Ctx, step_id: str, table: dict, row: dict, label: str,
                      gem_table: dict | None) -> dict:
    n0 = len(ctx.rolls)
    cols = table["columns"]
    cells = row["cells"]
    out: dict = {"type": label, "table": table["id"], "source": table["source"],
                 "coins": [], "gems": None, "jewellery": None, "magic": [], "special": [],
                 "gp_total": 0.0}
    rates = {"copper": 0.01, "silver": 0.1, "electrum": 0.5, "gold": 1.0, "platinum": 5.0}
    gem_entries: list[tuple[str, int, str]] = []
    for ci, col in enumerate(cols[1:], start=0):
        cell = cells[ci] if ci < len(cells) else ""
        cl = col.lower()
        entries = parse_entries(cell)
        coin = next((w for w in COIN_WORDS if w in cl), None)
        if coin:
            unit = 100 if "100" in cl else 1
            for pct, expr in entries:
                hit = tb.roll_die(tb.parse_die("d%"), ctx.rng)
                rec = {"step": step_id, "what": f"{coin} chance", "column": col, "pct": pct,
                       "roll": hit, "hit": hit <= pct}
                ctx.rolls.append(rec)
                if hit <= pct:
                    amt = roll_expr(ctx, expr, step_id, f"{coin} amount")
                    n = amt["value"] * unit
                    out["coins"].append({"coin": coin, "amount": n, "expr": expr, "unit": unit})
                    out["gp_total"] += n * rates[coin]
            continue
        if cl.startswith(("gems", "jewel")):
            names = ["gems", "jewellery"] if "and" in cl else (
                ["gems"] if cl.startswith("gems") else ["jewellery"])
            for k, (pct, expr) in enumerate(entries):
                gem_entries.append((names[min(k, len(names) - 1)], pct, expr))
            continue
        if "magic" in cl:
            for pct, expr in entries:
                hit = tb.roll_die(tb.parse_die("d%"), ctx.rng)
                ctx.rolls.append({"step": step_id, "what": "magic chance", "pct": pct,
                                  "roll": hit, "hit": hit <= pct})
                if hit <= pct:
                    m = re.search(r"(\d*d\d+|\d+)", expr)
                    n = roll_expr(ctx, m.group(1), step_id, "magic item count")["value"] \
                        if m else 1
                    out["magic"].append({"description": expr, "count": n, "type_table":
                                         "gap: the magic item type table is a multi-key table "
                                         "and is not extracted as a roll table"})
                    add_gap(ctx, step_id, "magic item types are not rolled: the type table is "
                                          "not extracted as a roll table in a usable source")
            continue
        if "special" in cl:
            for pct, expr in entries:
                hit = tb.roll_die(tb.parse_die("d%"), ctx.rng)
                ctx.rolls.append({"step": step_id, "what": "special treasure chance",
                                  "pct": pct, "roll": hit, "hit": hit <= pct})
                if hit <= pct:
                    out["special"].append({"expr": expr})
    for kind, pct, expr in gem_entries:
        hit = tb.roll_die(tb.parse_die("d%"), ctx.rng)
        ctx.rolls.append({"step": step_id, "what": f"{kind} chance", "pct": pct, "roll": hit,
                          "hit": hit <= pct})
        if hit > pct:
            continue
        n = roll_expr(ctx, expr, step_id, f"{kind} count")["value"]
        item = {"count": n, "values": [], "value_gp": 0}
        out[kind] = item
        if kind == "gems" and gem_table is not None:
            for _ in range(min(n, 30)):
                r = roll_on(ctx, gem_table, step_id)
                base = re.search(r"([\d,]+)", (r.get("cells") or ["", ""])[1] if r.get("cells")
                                 else "")
                v = int(base.group(1).replace(",", "")) if base else 0
                item["values"].append({"type": (r.get("cells") or [r["text"]])[0],
                                       "base_value_gp": v})
                item["value_gp"] += v
            out["gp_total"] += item["value_gp"]
        elif kind == "gems":
            item["note"] = "count only: no gem value table in a usable source"
            add_gap(ctx, step_id, "gem values are not rolled: no gem value table in a usable "
                                  "source")
        elif kind == "jewellery":
            item["note"] = "count only: no value table in a usable source"
            add_gap(ctx, step_id, "jewellery values are not rolled: no jewellery value table "
                                  "in a usable source")
    out["gp_total"] = round(out["gp_total"], 2)
    for r in ctx.rolls[n0:]:
        r.setdefault("table", table["id"])
        r.setdefault("source", table["source"])
    return out


def step_treasure(ctx: Ctx, step: dict, args: dict, vars_: dict) -> dict:
    """Treasure for a list of type letters (from a block or the --type argument) or, when there
    are none, a row of the by-level table. Returns one evaluated row per letter."""
    letters: list[str] = []
    if step.get("letters_arg"):
        letters = [str(args[step["letters_arg"]]).upper()]
    elif step.get("letters_from"):
        parsed = var_get(vars_, step["letters_from"]) or {}
        for ctxname in step.get("contexts", ["lair", "default"]):
            letters += parsed.get(ctxname, [])
    gem_sels = step.get("gems")
    if isinstance(gem_sels, dict):
        gem_sels = [gem_sels]
    gem_table = resolve(ctx, gem_sels) if gem_sels else None
    results = []
    missing = []
    for letter in dict.fromkeys(letters):
        table = None
        for sel in step["types"]:
            for t in select_tables(ctx, {**sel, "kind": "keyed", "key": letter}):
                table = t
                break
            if table:
                break
        if table is None:
            missing.append(letter)
            continue
        row = next(r for r in table["rows"] if key_matches(r["key"], letter))
        ctx.note_source(table)
        results.append(eval_treasure_row(ctx, step["id"], table, row, letter, gem_table))
    if not letters and step.get("level_table"):
        level = str(args["level"])
        level_sels = step["level_table"]
        if isinstance(level_sels, dict):
            level_sels = [level_sels]
        table = resolve(ctx, [{**s, "kind": "keyed", "key": level} for s in level_sels])
        if table is None:
            raise Gap(step.get("gap") or "no by-level treasure table in a usable source")
        row = next(r for r in table["rows"] if key_matches(r["key"], level))
        ctx.note_source(table)
        results.append(eval_treasure_row(ctx, step["id"], table, row, f"level {level}",
                                         gem_table))
    if not results:
        raise Gap(step.get("gap") or
                  f"no usable treasure table has type {', '.join(missing) or '(none)'}")
    out = {"step": step["id"], "treasures": results,
           "gp_total": round(sum(r["gp_total"] for r in results), 2)}
    if missing:
        out["missing_types"] = missing
        ctx.gaps.append({"step": step["id"], "gap": f"no usable table has type "
                                                    f"{', '.join(missing)}"})
    return out


def step_gap(ctx: Ctx, step: dict, args: dict, vars_: dict) -> dict:
    raise Gap(step["gap"])


def step_note(ctx: Ctx, step: dict, args: dict, vars_: dict) -> dict:
    return {"step": step["id"], "note": step["text"]}


STEPS = {"roll": step_roll, "wander": step_wander, "monster": step_monster,
         "number": step_number, "reaction": step_reaction, "morale": step_morale,
         "treasure": step_treasure, "gap": step_gap, "note": step_note}


def run_procedure(proc: dict, args: dict, tables: list[dict], blocks: list[dict],
                  docs: dict[str, dict], seed: int | None, runtime: bool,
                  studio_root: Path | None = None) -> dict:
    rng = random.Random(seed)
    ctx = Ctx(tables, blocks, docs, rng, runtime, studio_root)
    vars_: dict = {}
    steps_out = []
    for step in proc["steps"]:
        rec = {"id": step["id"], "kind": step["kind"]}
        if not when_ok(vars_, step.get("when")):
            rec["skipped"] = True
            steps_out.append(rec)
            continue
        n_rolls = len(ctx.rolls)
        try:
            res = STEPS[step["kind"]](ctx, step, args, vars_)
            vars_[step["id"]] = res
            rec["result"] = res
        except Gap as exc:
            rec["gap"] = str(exc)
            ctx.gaps.append({"step": step["id"], "gap": str(exc)})
        except tb.RollError as exc:
            rec["gap"] = f"{exc.code}: {exc}"
            ctx.gaps.append({"step": step["id"], "gap": rec["gap"]})
        rec["rolls"] = ctx.rolls[n_rolls:]
        steps_out.append(rec)
    return {"procedure": proc["name"], "args": args, "seed": seed, "runtime": runtime,
            "complete": not ctx.gaps, "runtime_safe": ctx.runtime_safe,
            "gaps": ctx.gaps, "sources": ctx.sources, "steps": steps_out}

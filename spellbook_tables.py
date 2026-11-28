"""Random-table detection, coverage and rolling for the spellbook (pure functions, stdlib only).

Three detectors feed one table shape:
  detect_pipe(text)    markdown / qmd pipe tables (the die header is a cell)
  detect_html(text)    <table> elements (th/td)
  detect_layout(text)  `pdftotext -layout` page text: a die header, then rows keyed by a number or
                       a range. Side-by-side tables are cut into strips at the die headers of one
                       line; a table whose cells do not line up is skipped and counted.

A raw table is a dict {kind, die, title, label, section, line, columns, rows}; `finish` turns the
rows into {lo, hi, text[, cells]} and adds coverage. Nothing here touches the store: the CLI in
spellbook.py supplies the document, page class and licence fields.

Die notation (parse_die): d3 d4 d6 d8 d10 d12 d20, d% and d100 (one die, 1-100), NdS, NdS+M.
Row keys (parse_key): 7, 2-3, 01-05, 96-00 (00 is 100 on a percentile die), 12+ and "2 or less" /
"12 or more" (open ends, stored as null).
"""

from __future__ import annotations

import random
import re
from html.parser import HTMLParser

PERCENT = "d%"
DIE_TOKEN = r"(?:\d{0,2}d(?:%|\d{1,3})(?:[+-]\d{1,2})?)"
DIE_FULL_RE = re.compile(rf"^{DIE_TOKEN}$", re.IGNORECASE)
# A die header inside a layout line: standalone token, at line start, after 2+ spaces, or after a
# "Roll" label.
HDR_DIE_RE = re.compile(
    rf"(?:(?<=^)|(?<=\s))(?P<roll>(?:(?:Adjusted )?(?:Die )?Roll\s+)?)(?P<tok>{DIE_TOKEN})"
    r"(?![\w%])",
    re.IGNORECASE,
)
KEY_RE = re.compile(
    r"^(?P<a>\d{1,3})(?:\s?[-\u2013\u2014]\s?(?P<b>\d{1,3}))?(?P<plus>\+)?(?=\s|$)"
)
OPEN_LOW_RE = re.compile(r"^(\d{1,3})\s+or\s+(?:less|fewer|lower|below)$", re.IGNORECASE)
OPEN_HIGH_RE = re.compile(r"^(\d{1,3})\s+or\s+(?:more|higher|above|greater)$", re.IGNORECASE)
ROLLISH_RE = re.compile(r"^(?:adjusted\s+)?(?:die\s+)?roll$|^adjusted die roll$", re.IGNORECASE)
CAPTION_RE = re.compile(r"^Table\s+\d[\w.\-]*\s*[:.\u2014-]?\s*(?P<t>.*)$")
MIN_ROWS = 3


class RollError(Exception):
    """A roll that must not happen; `code` names the refusal."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- dice and keys


def parse_die(token: str) -> dict | None:
    """Parse die notation. Returns {die, n, sides, mod, lo, hi, percent} or None."""
    t = token.strip().lower().replace(" ", "")
    if not DIE_FULL_RE.match(t):
        return None
    m = re.match(r"^(\d{0,2})d(%|\d{1,3})([+-]\d{1,2})?$", t)
    if not m:
        return None
    n = int(m.group(1)) if m.group(1) else 1
    sides = 100 if m.group(2) == "%" else int(m.group(2))
    mod = int(m.group(3)) if m.group(3) else 0
    if n < 1 or sides < 2:
        return None
    percent = sides == 100 and n == 1
    name = PERCENT if percent else (f"{n}d{sides}" if n > 1 else f"d{sides}")
    if mod:
        name += f"{mod:+d}"
    return {"die": name, "n": n, "sides": sides, "mod": mod, "lo": n + mod,
            "hi": n * sides + mod, "percent": percent}


def roll_die(spec: dict, rng: random.Random) -> int:
    return sum(rng.randint(1, spec["sides"]) for _ in range(spec["n"])) + spec["mod"]


def parse_key(text: str, spec: dict | None) -> tuple[int | None, int | None] | None:
    """A row key as (lo, hi); None ends mean open. None when the text is not a key."""
    t = " ".join(text.replace("\u00a0", " ").split()).strip("*_ ")
    percent = bool(spec and spec["percent"])
    m = OPEN_LOW_RE.match(t)
    if m:
        return None, int(m.group(1))
    m = OPEN_HIGH_RE.match(t)
    if m:
        return int(m.group(1)), None
    m = KEY_RE.match(t)
    if not m or t != t[: m.end()].strip():
        return None

    def num(s: str) -> int | None:
        if s == "00":
            return 100 if percent else None
        return int(s)

    a = num(m.group("a"))
    if a is None:
        return None
    if m.group("plus"):
        return a, None
    if m.group("b") is None:
        return a, a
    b = num(m.group("b"))
    if b is None:
        return None
    return a, b


def coverage(rows: list[dict], spec: dict | None) -> dict:
    """Coverage of the rows over the die's span. complete = every value of the span in exactly
    one row. A table without a die (open-ended adjusted-roll tables) is checked over the span
    its closed ends name."""
    if spec:
        lo, hi = spec["lo"], spec["hi"]
    else:
        closed = [r["lo"] for r in rows if r["lo"] is not None] + [
            r["hi"] for r in rows if r["hi"] is not None
        ]
        lo, hi = (min(closed), max(closed)) if closed else (0, 0)
    seen: dict[int, int] = {}
    out_of_span = []
    for r in rows:
        a = lo if r["lo"] is None else r["lo"]
        b = hi if r["hi"] is None else r["hi"]
        if a > b:
            out_of_span.append([r["lo"], r["hi"]])
            continue
        if spec and (a < lo or b > hi):
            out_of_span.append([r["lo"], r["hi"]])
        for v in range(max(a, lo), min(b, hi) + 1):
            seen[v] = seen.get(v, 0) + 1
    gaps = _runs([v for v in range(lo, hi + 1) if v not in seen])
    overlaps = _runs([v for v, n in seen.items() if n > 1])
    complete = not gaps and not overlaps and not out_of_span
    return {"coverage": "complete" if complete else "partial", "span": [lo, hi],
            "gaps": gaps, "overlaps": overlaps, "out_of_span": out_of_span}


def _runs(values: list[int]) -> list[list[int]]:
    out: list[list[int]] = []
    for v in sorted(values):
        if out and v == out[-1][1] + 1:
            out[-1][1] = v
        else:
            out.append([v, v])
    return out


def row_for(table: dict, value: int) -> dict | None:
    """First row whose range holds `value` (an open end matches everything beyond it)."""
    for r in table["rows"]:
        if (r["lo"] is None or r["lo"] <= value) and (r["hi"] is None or value <= r["hi"]):
            return r
    return None


def roll_table(
    table: dict, rng: random.Random, column: str | None = None, die: str | None = None,
    modifier: int = 0,
) -> dict:
    """Roll on a table. Raises RollError: no_die (a die-less table needs `die`), gap (the roll
    lands in a gap of a partial table), no_column, kind (a keyed table is not rollable)."""
    if table.get("kind", "roll") != "roll":
        raise RollError("kind", f"{table['id']} is a keyed table, not a die table")
    spec = parse_die(die) if die else (parse_die(table["die"]) if table.get("die") else None)
    if spec is None:
        raise RollError("no_die", f"{table['id']} has no die; pass one (for example 2d6)")
    value = roll_die(spec, rng)
    adjusted = value + modifier
    row = row_for(table, adjusted)
    if row is None:
        raise RollError(
            "gap", f"{table['id']}: rolled {value} (adjusted {adjusted}), which lands in a gap "
                   f"of this {table['coverage']} table (gaps {table['gaps']})")
    text = row["text"]
    col = None
    if column is not None:
        cols = table.get("columns") or []
        key = column.strip().lower()
        idx = next((i for i, c in enumerate(cols) if c.strip().lower() == key), None)
        if idx is None or "cells" not in row or idx >= len(row["cells"]):
            raise RollError("no_column", f"{table['id']} has no column {column!r} "
                                         f"(columns: {cols})")
        text = row["cells"][idx]
        col = cols[idx]
    return {"roll": value, "adjusted": adjusted, "die": spec["die"], "lo": row["lo"],
            "hi": row["hi"], "text": text, "column": col,
            "cells": row.get("cells")}


# --------------------------------------------------------------------------- shared grid logic


def _clean_cell(s: str) -> str:
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", "", s)
    s = s.replace("\\#", "#").replace("\\", "")
    s = s.replace("**", "").replace("__", "").replace("\u00a0", " ")
    return " ".join(s.split()).strip("* ")


def classify_grid(header: list[str], body: list[list[str]], meta: dict) -> dict | None:
    """A header row plus body rows (pipe or html) as a raw table, roll or keyed. None when the
    grid is neither."""
    header = [_clean_cell(c) for c in header]
    body = [[_clean_cell(c) for c in r] for r in body]
    if not header or len(body) < 2:
        return None
    first = header[0]
    spec = None
    m = re.search(DIE_TOKEN, first, re.IGNORECASE)
    if m and (m.start() == 0 or first[m.start() - 1] in " \t") and not re.search(
        r"[A-Za-z]{4,}", first.replace(m.group(0), "").replace("Roll", "").replace("roll", "")
    ):
        spec = parse_die(m.group(0))
    keyed_rows = []
    for r in body:
        if not r:
            continue
        k = parse_key(r[0], spec)
        keyed_rows.append((k, r))
    n_keys = sum(1 for k, _ in keyed_rows if k is not None)
    open_ended = any(k and (k[0] is None or k[1] is None) for k, _ in keyed_rows)
    ncols = len(header) - 1
    base = {"title": meta.get("title"), "label": meta.get("label"),
            "section": meta.get("section"), "line": meta.get("line")}
    if spec and n_keys >= 2:
        return {**base, "kind": "roll", "die": spec["die"], "columns": header[1:],
                "rows": [{"key": k, "cells": r[1:ncols + 1] if ncols else r[1:]}
                         for k, r in keyed_rows if k is not None],
                "unkeyed": sum(1 for k, _ in keyed_rows if k is None)}
    if not spec and ROLLISH_RE.match(first.strip()) and n_keys >= 2 and open_ended:
        return {**base, "kind": "roll", "die": None, "columns": header[1:],
                "rows": [{"key": k, "cells": r[1:ncols + 1] if ncols else r[1:]}
                         for k, r in keyed_rows if k is not None],
                "unkeyed": sum(1 for k, _ in keyed_rows if k is None)}
    if ncols >= 1 and len(body) >= 2:
        return {**base, "kind": "keyed", "die": None, "columns": header,
                "rows": [{"key": r[0], "cells": r[1:]} for r in body if r and r[0]],
                "unkeyed": 0}
    return None


def finish(raw: dict) -> dict:
    """Turn a raw table into the stored fields: rows {lo, hi, text[, cells]}, coverage."""
    if raw["kind"] == "keyed":
        rows = [{"key": r["key"], "cells": r["cells"]} for r in raw["rows"]]
        return {**raw, "rows": rows, "coverage": "n/a", "span": None, "gaps": [],
                "overlaps": [], "out_of_span": []}
    spec = parse_die(raw["die"]) if raw.get("die") else None
    rows = []
    multi = len(raw.get("columns") or []) > 1
    for r in raw["rows"]:
        lo, hi = r["key"]
        cells = [c for c in r["cells"]]
        if multi:
            text = " | ".join(c for c in cells if c)
            rows.append({"lo": lo, "hi": hi, "text": text, "cells": cells})
        else:
            rows.append({"lo": lo, "hi": hi, "text": cells[0] if cells else ""})
    cov = coverage(rows, spec)
    out = {**raw, "rows": rows, **cov}
    if not multi:
        out["columns"] = out.get("columns") or []
    return out


# --------------------------------------------------------------------------- markdown / qmd

_DIV_ID_RE = re.compile(r"^:{3,}\s*\{[^}]*#([\w-]+)[^}]*\}")
_CAPTION_AFTER_RE = re.compile(r"^:\s+(?P<t>.+?)(?:\s*\{#(?P<id>[\w-]+)[^}]*\})?\s*$")


def _split_pipe(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", s)]


def detect_pipe(text: str) -> list[dict]:
    """Markdown / qmd pipe tables. The heading above, a `:::{#id}` div above and a Quarto caption
    (`: Title {#tbl-id}`) below give section, label and title."""
    lines = text.split("\n")
    out = []
    heading = None
    last_div = None
    i = 0
    while i < len(lines):
        ln = lines[i].rstrip("\r")
        hm = re.match(r"^#{1,6}\s+(.*?)\s*(?:\{[^}]*\})?\s*$", ln)
        if hm:
            heading = _clean_cell(hm.group(1)) or heading
            last_div = None
        dm = _DIV_ID_RE.match(ln)
        if dm:
            last_div = dm.group(1)
        if ln.lstrip().startswith("|") and i + 1 < len(lines) and re.match(
            r"^\s*\|?\s*:?-{2,}", lines[i + 1].strip()
        ) and "|" in lines[i + 1]:
            header = _split_pipe(ln)
            j = i + 2
            body = []
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                body.append(_split_pipe(lines[j].rstrip("\r")))
                j += 1
            title = label = None
            k = j
            while k < len(lines) and not lines[k].strip() and k < j + 2:
                k += 1
            if k < len(lines):
                cm = _CAPTION_AFTER_RE.match(lines[k].rstrip("\r"))
                if cm:
                    title, label = cm.group("t"), cm.group("id")
            raw = classify_grid(header, body, {
                "title": _clean_cell(title) if title else heading,
                "label": label or last_div, "section": heading, "line": i + 1})
            if raw:
                out.append(raw)
            i = j
            continue
        i += 1
    return out


# --------------------------------------------------------------------------- html


class _TableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[dict] = []
        self.heading = None
        self._in_heading = False
        self._heading_buf: list[str] = []
        self._depth = 0
        self._cur: dict | None = None
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._caption: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if re.fullmatch(r"h[1-6]", tag):
            self._in_heading, self._heading_buf = True, []
        elif tag == "table":
            self._depth += 1
            if self._depth == 1:
                self._cur = {"rows": [], "caption": None, "heading": self.heading,
                             "id": dict(attrs).get("id"), "line": self.getpos()[0]}
        elif self._cur is not None and self._depth == 1:
            if tag == "tr":
                self._row = []
            elif tag in ("td", "th"):
                self._cell = []
            elif tag == "caption":
                self._caption = []
            elif tag == "br" and self._cell is not None:
                self._cell.append(" ")

    def handle_endtag(self, tag):
        if re.fullmatch(r"h[1-6]", tag):
            self._in_heading = False
            self.heading = " ".join("".join(self._heading_buf).split()) or self.heading
        elif tag == "table":
            if self._depth == 1 and self._cur is not None:
                self.tables.append(self._cur)
                self._cur = None
            self._depth = max(0, self._depth - 1)
        elif self._cur is not None and self._depth == 1:
            if tag in ("td", "th") and self._cell is not None and self._row is not None:
                self._row.append(" ".join("".join(self._cell).split()))
                self._cell = None
            elif tag == "tr" and self._row is not None:
                if self._row:
                    self._cur["rows"].append(self._row)
                self._row = None
            elif tag == "caption" and self._caption is not None:
                self._cur["caption"] = " ".join("".join(self._caption).split())
                self._caption = None

    def handle_data(self, data):
        if self._in_heading:
            self._heading_buf.append(data)
        if self._cell is not None:
            self._cell.append(data)
        elif self._caption is not None:
            self._caption.append(data)


def detect_html(text: str) -> list[dict]:
    p = _TableParser()
    try:
        p.feed(text)
    except Exception:  # malformed html: keep what parsed
        pass
    out = []
    for t in p.tables:
        if len(t["rows"]) < 3:
            continue
        raw = classify_grid(t["rows"][0], t["rows"][1:], {
            "title": t["caption"] or t["heading"], "label": t["id"], "section": t["heading"],
            "line": t["line"]})
        if raw:
            out.append(raw)
    return out


# --------------------------------------------------------------------------- layout (PDF)


def _cells_of(segment: str) -> list[tuple[int, str]]:
    """(offset, text) cells of a layout segment, split on runs of 2+ spaces."""
    return [(m.start(), m.group().strip())
            for m in re.finditer(r"\S+(?: \S+)*", segment)]


def _clean_text(s: str) -> str:
    return " ".join(s.replace("\u00a0", " ").split())


def _join(prev: str, more: str) -> str:
    if prev.endswith("-") and more[:1].islower() and len(prev) > 1 and prev[-2].isalpha():
        return prev[:-1] + more
    return f"{prev} {more}".strip()


def _caption_above(lines: list[str], i: int, x0: int, x1: int | None) -> str | None:
    """A `Table N-M: title` caption (plus one wrapped line) within 6 non-blank lines above."""
    seen = 0
    for k in range(i - 1, -1, -1):
        seg = lines[k][x0:x1] if x1 else lines[k][x0:]
        if not seg.strip():
            continue
        seen += 1
        if seen > 6:
            break
        cells = _cells_of(seg.lstrip())
        first = cells[0][1] if cells else ""
        m = CAPTION_RE.match(first)
        if m:
            title = first
            if not m.group("t") or len(title) < 60:
                for nxt in range(k + 1, i):
                    seg2 = (lines[nxt][x0:x1] if x1 else lines[nxt][x0:]).strip()
                    if seg2:
                        c2 = _cells_of(seg2)
                        if c2 and len(c2[0][1]) <= 45 and not HDR_DIE_RE.search(c2[0][1]):
                            title = f"{title} {c2[0][1]}"
                        break
            return _clean_text(title)
    return None


def _heading_above(lines: list[str], i: int, x0: int, x1: int | None) -> str | None:
    """A short title-like line directly above the header (3 non-blank lines at most)."""
    seen = 0
    for k in range(i - 1, -1, -1):
        seg = lines[k][x0:x1] if x1 else lines[k][x0:]
        if not seg.strip():
            continue
        seen += 1
        if seen > 2:
            return None
        cells = _cells_of(seg.lstrip())
        t = cells[0][1] if cells else ""
        words = t.split()
        if 1 <= len(words) <= 6 and t[:1].isupper() and not t.endswith((".", ",", ":")) \
                and len(cells) == 1:
            return t
        return None
    return None


def _scan_strip(lines: list[str], i: int, tok: re.Match, x0: int, x1: int | None, spec: dict,
                label_start: int) -> tuple[dict | None, str, int]:
    """Read the rows under a header at line i in the strip [x0, x1). Returns (raw table or None,
    reason, last line used)."""
    tok_x = tok.start("tok")
    head = lines[i][tok.end("tok"):x1] if x1 else lines[i][tok.end("tok"):]
    labels = [c for _, c in _cells_of(head.strip())] if head.strip() else []
    if labels and labels[0].lower() in ("roll", "die roll", "dice roll", "adjusted die roll"):
        labels = labels[1:]
    expected = max(1, len(labels))
    rows: list[dict] = []
    blank_run = 0
    j = i + 1
    last_used = i
    prev_cell_xs: list[int] = []
    pre_header = 0
    while j < len(lines):
        raw_line = lines[j]
        seg_full = raw_line[x0:x1] if x1 else raw_line[x0:]
        if not seg_full.strip():
            blank_run += 1
            if blank_run > 2:
                break
            j += 1
            continue
        key_x = x0 + (len(seg_full) - len(seg_full.lstrip()))
        stripped = seg_full.strip()
        m = KEY_RE.match(stripped) or None
        key = None
        rest = ""
        if m:
            km = re.match(r"^(\d{1,3}(?:\s?[-\u2013\u2014]\s?\d{1,3})?\+?)(?:\s+(.*))?$", stripped)
            if km:
                key = parse_key(km.group(1), spec)
                rest = km.group(2) or ""
        else:
            om = re.match(r"^(\d{1,3}\s+or\s+(?:less|more|higher|lower))(?:\s+(.*))?$", stripped,
                          re.IGNORECASE)
            if om:
                key = parse_key(om.group(1), spec)
                rest = om.group(2) or ""
        if key is None and rows and rows[-1]["key"][1] is not None:
            # prose from a neighbouring column can sit left of the key; the next number in
            # sequence, at the key column of the last row, is still a row
            nxt = rows[-1]["key"][1] + 1
            win_a = max(x0, rows[-1]["key_x"] - 3)
            win_b = rows[-1]["key_x"] + 4
            am = re.search(rf"(?<!\S){nxt}(?=\s)", raw_line[win_a:win_b])
            if am:
                key = (nxt, nxt)
                key_x = win_a + am.start()
                stripped = (raw_line[key_x:x1] if x1 else raw_line[key_x:]).strip()
                rest = stripped[len(str(nxt)):].strip()
        if key is not None and key_x <= tok_x + 8:
            lo, hi = key
            if rows:
                plo = rows[-1]["key"][0] if rows[-1]["key"][0] is not None else -1
                if lo is not None and lo < plo:
                    break
                if lo is not None and rows[-1]["key"][1] is not None \
                        and lo <= rows[-1]["key"][1]:
                    break
            if lo is not None and hi is not None and lo > hi:
                return None, "bad_range", j
            if HDR_DIE_RE.match(stripped):
                break
            cell_list = _cells_of(rest) if rest else []
            xs = [key_x + len(stripped) - len(rest) + off for off, _ in cell_list] if rest else []
            rows.append({"key": key, "cells": [c for _, c in cell_list], "xs": xs,
                         "key_x": key_x})
            prev_cell_xs = xs
            blank_run = 0
            last_used = j
            j += 1
            continue
        if not rows and pre_header < 3 and not HDR_DIE_RE.match(stripped) and all(
                len(c) <= 20 for _, c in _cells_of(stripped)):
            pre_header += 1  # a wrapped header label line ("Encountered", "Roll")
            j += 1
            continue
        # continuation of the previous row's text: its first cell aligns with a cell start
        if rows and prev_cell_xs and any(abs(key_x - px) <= 2 for px in prev_cell_xs) and \
                not HDR_DIE_RE.match(stripped):
            cont = _cells_of(stripped)
            for ci, (off, ctext) in enumerate(cont):
                ax = key_x + off
                tgt = min(range(len(prev_cell_xs)), key=lambda q: abs(prev_cell_xs[q] - ax)) \
                    if prev_cell_xs else 0
                cells = rows[-1]["cells"]
                if tgt < len(cells) and abs(prev_cell_xs[tgt] - ax) <= 2:
                    cells[tgt] = _join(cells[tgt], ctext)
                elif ci == 0 and cells:
                    cells[-1] = _join(cells[-1], ctext)
            blank_run = 0
            last_used = j
            j += 1
            continue
        break
    if len(rows) < MIN_ROWS:
        return None, "few_rows", last_used
    if spec["lo"] and rows[0]["key"][0] is not None and rows[0]["key"][0] > spec["lo"] + 1:
        return None, "first_key", last_used
    if any(r["key"][1] is not None and r["key"][1] > spec["hi"] for r in rows):
        return None, "span", last_used
    counts = [len(r["cells"]) for r in rows]
    if expected == 1:
        for r in rows:
            r["cells"] = [r["cells"][0]] if r["cells"] else [""]
    else:
        good = sum(1 for c in counts if c == expected)
        if good < 0.7 * len(rows):
            return None, "misaligned", last_used
        for r in rows:
            r["cells"] = r["cells"][:expected] + [""] * (expected - len(r["cells"]))
    cols = labels if len(labels) == expected and expected > 1 else (
        labels if expected == 1 and labels else [])
    if expected > 1 and not cols:
        cols = [f"col{n + 1}" for n in range(expected)]
    title = _caption_above(lines, i, max(0, x0), x1) or _heading_above(lines, i, max(0, x0), x1)
    return ({"kind": "roll", "die": spec["die"], "title": title, "label": None, "section": None,
             "line": i + 1, "columns": cols, "unkeyed": 0,
             "rows": [{"key": r["key"], "cells": r["cells"]} for r in rows]},
            "ok", last_used)


TREASURE_CELL_RE = re.compile(
    r"-(?=\s|$)|\d+%\s*\([^)]*\)|[\d,]+\s?gp|\d+%\s*[^%]*?(?=\s\d+%|$)"
)
TREASURE_COLUMNS = ["Copper", "Silver", "Electrum", "Gold", "Platinum", "Gems", "Jewellery",
                    "Special", "Magic Items", "Average Value"]


def detect_treasure_layout(text: str) -> list[dict]:
    """A treasure-type matrix in layout text: a header naming Treasure Type and Copper, then rows
    `A  25% (1d6x1,000) 30% (...) - ...` (a dash is no treasure). Keyed by the type letter; a
    row needs 9 or 10 cells."""
    lines = text.split("\n")
    out = []
    for i, ln in enumerate(lines):
        if not (re.search(r"Treasure\s+Type", ln) and "Copper" in ln):
            continue
        rows = []
        for ln2 in lines[i + 1:]:
            if not ln2.strip():
                continue
            m = re.match(r"^\s*(?:-\s*\d+\s*-\s+)?([A-Z])\s{2,}(\S.*)$", ln2)
            if not m:
                if rows:
                    break
                continue
            cells = [c.strip() for c in TREASURE_CELL_RE.findall(m.group(2))]
            if len(cells) not in (9, 10):
                break
            rows.append({"key": m.group(1), "cells": cells})
        if len(rows) >= 5:
            cols = TREASURE_COLUMNS[: len(rows[0]["cells"])]
            title = _caption_above(lines, i, 0, None)
            out.append({"kind": "keyed", "die": None, "title": title, "label": None,
                        "section": None, "line": i + 1, "columns": ["Type", *cols],
                        "rows": rows, "unkeyed": 0})
    return out


def page_gutter(lines: list[str]) -> int | None:
    """x of a central gutter of a two-column page: a run of 2+ columns blank in 92% of the
    non-blank lines, between 30% and 70% of the page width. None on a one-column page."""
    body = [ln for ln in lines if ln.strip()]
    if len(body) < 12:
        return None
    width = max(len(ln) for ln in body)
    if width < 60:
        return None
    blank = []
    for x in range(int(width * 0.3), int(width * 0.7)):
        n = sum(1 for ln in body if x >= len(ln) or ln[x] == " ")
        blank.append(n >= 0.92 * len(body))
    best = None
    run = 0
    for k, b in enumerate(blank + [False]):
        if b:
            run += 1
        else:
            if run >= 2 and (best is None or run > best[0]):
                best = (run, k - run)
            run = 0
    if best is None:
        return None
    return int(width * 0.3) + best[1] + best[0] // 2


def detect_layout(text: str) -> tuple[list[dict], dict]:
    """Tables in one layout page. Returns (raw tables, skip counts by reason)."""
    lines = text.split("\n")
    gutter = page_gutter(lines)
    out: list[dict] = []
    skipped: dict[str, int] = {}
    consumed: list[tuple[int, int | None, int, int]] = []
    for i, line in enumerate(lines):
        toks = [m for m in HDR_DIE_RE.finditer(line)
                if m.start() == 0 or line[m.start() - 1] == " "]
        # a token mid-line needs a gap of 2+ spaces (or line start) before its label
        keep = []
        for m in toks:
            s = m.start()
            if s == 0 or line[:s].strip() == "" or line[max(0, s - 5):s] == "     ":
                keep.append(m)
        if not keep:
            continue
        xs = [m.start() for m in keep]
        for n, m in enumerate(keep):
            x0 = max(0, m.start() - 4) if m.group("roll") == "" else max(0, m.start() - 1)
            x1 = max(x0 + 1, keep[n + 1].start() - 4) if n + 1 < len(keep) else None
            if gutter is not None:
                if x0 < gutter and (x1 is None or x1 > gutter) and m.start() < gutter:
                    x1 = gutter
                elif m.start() >= gutter:
                    x0 = max(x0, gutter)
            if any(a <= x0 and (b is None or x0 < b) and la <= i <= lb
                   for a, b, la, lb in consumed):
                continue
            spec = parse_die(m.group("tok"))
            if spec is None:
                continue
            raw, why, last = _scan_strip(lines, i, m, x0, x1, spec, xs[n])
            if raw is None:
                if why not in ("few_rows",):
                    skipped[why] = skipped.get(why, 0) + 1
                continue
            raw["_strip"] = n
            out.append(raw)
            consumed.append((x0, x1, i, last))
    return out, skipped

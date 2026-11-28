"""Tests for tables, roll, blocks and generate. Fixtures are synthetic: no source text is copied."""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import spellbook as sb  # noqa: E402
import spellbook_blocks as bl  # noqa: E402
import spellbook_gen as gen  # noqa: E402
import spellbook_tables as tb  # noqa: E402

STOCKING = """\
GAME MASTER

 d%    Contents
01-16  Empty
17-20  Unguarded Treasure
21-60  Monster
61-84  Monster with Treasure
85-88  Special
89-96  Trap
97-00  Trap with Treasure
"""

SIDE_BY_SIDE = """\
Table 1-1: Wandering (Level 1)          Table 1-2: Wandering (Level 2)

1d6   Monster        Number             1d6   Monster        Number

1     Goblin         1d4                1     Orc            2d4
2     Goblin         2d6                2     Gnoll          1d6
3     Goblin         1d6                3     Ghoul          1d2
4     Goblin         1d8                4     Bugbear        1d6
5     Goblin         1d3                5     Ogre           1d3
6     Goblin         1 Party            6     Troll          1
"""

MISALIGNED = """\
d6   Alpha        Beta
1    one          two
2    three
3    four         five          six
4    seven
"""

REACTION = """\
Table 1-4: Reaction

2d6    Reaction
2-3    Hostile
4-6    Wary
7-9    Neutral
10-11  Friendly
12     Helpful
"""

BFRPG_BLOCK = """\
Goblin

Armor Class:     14
Hit Dice:        1-1
No. of Attacks:  1 weapon
Damage:          1d6 or by weapon
Movement:        30'
No. Appearing:   2d4, Wild 6d10, Lair 6d10
Save As:         Fighter: 1
Morale:          7
Treasure Type:   R each; C in lair
XP:              10

Goblins are small and cruel.
"""

TREASURE_TYPES = """\
Table 4-1: Treasure Types

Treasure Type  Copper  Silver  Electrum  Gold  Platinum  Gems  Jewellery  Special  Magic Items  Average Value

A   50% (1d6x100)  -  -  -  100% (1d4x10)  50% (2d4)  -  -  30% (any 1)  500gp
B   50% (1d6x100)  -  -  -  100% (1d4x10)  50% (2d4)  -  -  30% (any 1)  500gp
C   50% (1d6x100)  -  -  -  100% (1d4x10)  50% (2d4)  -  -  30% (any 1)  500gp
D   50% (1d6x100)  -  -  -  100% (1d4x10)  50% (2d4)  -  -  30% (any 1)  500gp
E   50% (1d6x100)  -  -  -  100% (1d4x10)  50% (2d4)  -  -  30% (any 1)  500gp
"""

MIRROR_QMD = """\
# Treasure

## Gems

::: {#gem-table}

| **d%** | **Type** | **Value** |
|---|---|---|
| 01-20 | Ornamental | 10 |
| 21-45 | Semiprecious | 50 |
| 46-00 | Fancy | 100 |

:::

## Reactions

| **Adjusted Die Roll** | **Result** |
|---|---|
| 2 or less | Immediate Attack |
| 3-7 | Unfavorable |
| 8-11 | Favorable |
| 12 or more | Very Favorable |

: Monster Reactions {#tbl-react}

## Lair Treasures

| **Type** | **100's of Copper** | **Magic Items** |
|---|---|---|
| A | 50% 5d6 | 30%any 3 |
| B | 75% 5d10 | None |
| C | None | None |
"""

CLASSES_QMD = """\
# Classes

## Fighter

| Level | Exp. Points | Hit Dice |AB |
|-------|-------------|----------|---|
| 1     | 0           | 1d8      |+1 |
| 2     | 2,000       | 2d8      |+2 |
| 3     | 4,000       | 3d8      |+2 |

Fighters may use any weapon. They may wear any armor and use shields.

| **Level** | Death Ray / Poison | Magic Wands | Paralysis / Petrify | Dragon Breath |Spells |
|----|---|----|----|---|---|
| **1** | 12 | 13 | 14 | 15 | 17 |
| **2-3** | 11 | 12 | 14 | 15 | 16 |
"""

CATALOG = """\
# Fixture catalog

## Read this session (VERIFIED)

| File | What it is | Verdict | Note |
| --- | --- | --- | --- |
| `Copy Rules.pdf` | rules | VERIFIED | All text is released into the Public Domain. |
| `Facts Rules.pdf` | rules | VERIFIED | Creative Commons CC BY-SA, numbers only |
| `Mirror.qmd` | mirror | VERIFIED | Creative Commons CC BY-SA, numbers only |
| `Classes.qmd` | mirror | VERIFIED | Creative Commons CC BY-SA, numbers only |
"""


class LayoutBackend:
    """A fake PDF is a text file whose pages are separated by form feeds; layout is the same."""

    def version(self) -> str:
        return "fake-pdftotext 0"

    def text(self, path: Path, layout: bool):
        return path.read_text(encoding="utf-8"), []

    def info(self, path: Path) -> dict:
        pages = len(sb.split_pages(path.read_text(encoding="utf-8")))
        return {"pages": pages, "title": path.stem, "author": "A", "creator": "fake",
                "source": "fake"}

    def outline(self, path: Path) -> list[dict]:
        return [{"title": "Rules", "level": 0, "page": 1}]


def build_library(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    ff = "\f"
    (root / "Copy Rules.pdf").write_text(
        SIDE_BY_SIDE + ff + BFRPG_BLOCK + ff + REACTION + ff + TREASURE_TYPES + ff,
        encoding="utf-8")
    (root / "Facts Rules.pdf").write_text(STOCKING + ff + "no tables here\n" + ff,
                                          encoding="utf-8")
    (root / "Reference Rules.pdf").write_text(
        "d6    Secret\n1     one\n2     two\n3     three\n4     four\n5     five\n6     six\n"
        + ff + BFRPG_BLOCK.replace("Goblin", "Wyrmling") + ff, encoding="utf-8")
    (root / "Mirror.qmd").write_text(MIRROR_QMD, encoding="utf-8")
    (root / "Classes.qmd").write_text(CLASSES_QMD, encoding="utf-8")


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    base = tmp_path_factory.mktemp("lib")
    root = base / "lib"
    build_library(root)
    cat = base / "catalog.md"
    cat.write_text(CATALOG, encoding="utf-8")
    st = root / "_extracted"
    rc = sb.main(["--store", str(st), "ingest", str(root), "--catalog-file", str(cat),
                  "--overrides", str(base / "none.json"), "--jobs", "2"],
                 backend=LayoutBackend())
    assert rc == 0
    assert sb.main(["--store", str(st), "tables"]) == 0
    assert sb.main(["--store", str(st), "blocks"]) == 0
    return st


def tables_of(st: Path) -> list[dict]:
    return sb.load_tables(st)


def table_by(st: Path, doc: str, title: str) -> dict:
    hits = [t for t in tables_of(st) if doc in t["doc"] and title in (t.get("title") or "")]
    assert len(hits) == 1, (doc, title, [t["id"] for t in hits])
    return hits[0]


# --------------------------------------------------------------------------- dice and keys


@pytest.mark.parametrize(("token", "die", "lo", "hi"), [
    ("d6", "d6", 1, 6), ("1d6", "d6", 1, 6), ("d%", "d%", 1, 100), ("d100", "d%", 1, 100),
    ("2d6", "2d6", 2, 12), ("3d6", "3d6", 3, 18), ("1d6+1", "d6+1", 2, 7), ("d20", "d20", 1, 20),
])
def test_parse_die(token, die, lo, hi):
    spec = tb.parse_die(token)
    assert (spec["die"], spec["lo"], spec["hi"]) == (die, lo, hi)


def test_parse_die_rejects_words():
    assert tb.parse_die("dice") is None
    assert tb.parse_die("roll") is None


def test_single_number_and_range_keys_and_00_is_100():
    pct = tb.parse_die("d%")
    assert tb.parse_key("7", pct) == (7, 7)
    assert tb.parse_key("2-3", pct) == (2, 3)
    assert tb.parse_key("01-05", pct) == (1, 5)
    assert tb.parse_key("96-00", pct) == (96, 100)
    assert tb.parse_key("00", pct) == (100, 100)
    assert tb.parse_key("00", tb.parse_die("d6")) is None
    assert tb.parse_key("12+", tb.parse_die("2d6")) == (12, None)
    assert tb.parse_key("2 or less", tb.parse_die("2d6")) == (None, 2)
    assert tb.parse_key("12 or more", tb.parse_die("2d6")) == (12, None)
    assert tb.parse_key("Hostile", pct) is None


# --------------------------------------------------------------------------- coverage


def rows(*pairs):
    return [{"lo": a, "hi": b, "text": "x"} for a, b in pairs]


def test_coverage_complete_and_partial_with_gaps_listed():
    d6 = tb.parse_die("d6")
    assert tb.coverage(rows((1, 2), (3, 4), (5, 6)), d6)["coverage"] == "complete"
    part = tb.coverage(rows((1, 2), (5, 6)), d6)
    assert part["coverage"] == "partial" and part["gaps"] == [[3, 4]]
    over = tb.coverage(rows((1, 3), (3, 6)), d6)
    assert over["coverage"] == "partial" and over["overlaps"] == [[3, 3]]
    out = tb.coverage(rows((1, 3), (4, 8)), d6)
    assert out["coverage"] == "partial" and out["out_of_span"] == [[4, 8]]
    open_end = tb.coverage(rows((None, 2), (3, 7), (8, 11), (12, None)), None)
    assert open_end["coverage"] == "complete" and open_end["span"] == [2, 12]


# --------------------------------------------------------------------------- detection


def test_layout_stocking_table_00_is_100_and_complete():
    raws, skipped = tb.detect_layout(STOCKING)
    assert skipped == {} and len(raws) == 1
    t = tb.finish(raws[0])
    assert t["die"] == "d%" and len(t["rows"]) == 7
    assert (t["rows"][-1]["lo"], t["rows"][-1]["hi"]) == (97, 100)
    assert t["rows"][-1]["text"] == "Trap with Treasure"
    assert t["coverage"] == "complete"


def test_layout_side_by_side_tables_are_cut_into_strips():
    raws, skipped = tb.detect_layout(SIDE_BY_SIDE)
    assert skipped == {} and len(raws) == 2
    left, right = (tb.finish(r) for r in raws)
    assert left["title"].startswith("Table 1-1") and right["title"].startswith("Table 1-2")
    assert left["columns"] == ["Monster", "Number"]
    assert right["rows"][0]["cells"] == ["Orc", "2d4"]
    assert right["rows"][5]["cells"] == ["Troll", "1"]
    assert left["rows"][5]["cells"] == ["Goblin", "1 Party"]
    assert left["coverage"] == right["coverage"] == "complete"


def test_layout_misaligned_table_is_skipped_and_counted():
    raws, skipped = tb.detect_layout(MISALIGNED)
    assert raws == [] and skipped == {"misaligned": 1}


def test_layout_prose_with_a_die_is_not_a_table():
    text = "Fire does 1d6 damage per round\nto anyone standing in it.\nSecond line of prose.\n"
    raws, skipped = tb.detect_layout(text)
    assert raws == [] and skipped == {}


def test_layout_reaction_table_has_2d6_and_ranges():
    raws, _ = tb.detect_layout(REACTION)
    t = tb.finish(raws[0])
    assert t["die"] == "2d6" and t["coverage"] == "complete"
    assert [(r["lo"], r["hi"]) for r in t["rows"]] == [(2, 3), (4, 6), (7, 9), (10, 11), (12, 12)]


def test_layout_treasure_type_matrix_is_keyed():
    raws = tb.detect_treasure_layout(TREASURE_TYPES)
    assert len(raws) == 1 and raws[0]["kind"] == "keyed"
    assert [r["key"] for r in raws[0]["rows"]] == list("ABCDE")
    assert raws[0]["rows"][0]["cells"][0] == "50% (1d6x100)"
    assert len(raws[0]["rows"][0]["cells"]) == 10


def test_pipe_tables_label_caption_open_ends_and_keyed():
    found = {t["title"]: t for t in map(tb.finish, tb.detect_pipe(MIRROR_QMD))}
    gems = found["Gems"]
    assert gems["die"] == "d%" and gems["label"] == "gem-table"
    assert (gems["rows"][-1]["lo"], gems["rows"][-1]["hi"]) == (46, 100)
    assert gems["columns"] == ["Type", "Value"] and gems["rows"][0]["cells"] == ["Ornamental", "10"]
    react = found["Monster Reactions"]
    assert react["die"] is None and react["label"] == "tbl-react"
    assert react["coverage"] == "complete"
    lair = found["Lair Treasures"]
    assert lair["kind"] == "keyed" and lair["rows"][0]["key"] == "A"


def test_html_table_with_th_header():
    page = ("<h4>Stock</h4><table><tr><th> d%</th><th> Contents</th></tr>"
            "<tr><td>01-50</td><td>Empty</td></tr><tr><td>51-99</td><td>Monster</td></tr>"
            "<tr><td>00</td><td>Trap</td></tr></table>")
    raws = tb.detect_html(page)
    t = tb.finish(raws[0])
    assert t["title"] == "Stock" and t["die"] == "d%"
    assert [(r["lo"], r["hi"]) for r in t["rows"]] == [(1, 50), (51, 99), (100, 100)]
    assert t["coverage"] == "complete"


# --------------------------------------------------------------------------- store: tables


def test_tables_command_classes_and_fields(store):
    stock = table_by(store, "facts-rules", "")  # the only table in the facts document
    assert stock["use_class"] == "facts" and stock["runtime_ok"] is False
    assert stock["marker"] is None
    assert stock["source"] == "source: facts-rules-pdf p1"
    assert stock["id"] == "facts-rules-pdf:p1:t1"
    ref = [t for t in tables_of(store) if t["doc"].startswith("reference-rules")][0]
    assert ref["use_class"] == "reference" and ref["marker"] == sb.MARKER
    assert ref["runtime_ok"] is False
    wander = table_by(store, "copy-rules", "Level 1")
    assert wander["use_class"] == "copy" and wander["runtime_ok"] is True


def test_tables_list_filters(store, capsys):
    assert sb.main(["--store", str(store), "tables", "--list", "--class", "copy"]) == 0
    out = capsys.readouterr().out
    assert "copy-rules-pdf:p1:t1" in out and "facts-rules" not in out
    assert sb.main(["--store", str(store), "tables", "--list", "--runtime"]) == 0
    out = capsys.readouterr().out
    assert "reference-rules" not in out and "facts-rules" not in out
    assert sb.main(["--store", str(store), "tables", "--list", "--kind", "keyed",
                    "--doc", "copy-rules"]) == 0
    assert "Treasure Types" in capsys.readouterr().out


def test_table_command_prints_marker_first_on_reference(store, capsys):
    ident = [t["id"] for t in tables_of(store) if t["doc"].startswith("reference-rules")][0]
    assert sb.main(["--store", str(store), "table", ident]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith(sb.MARKER)
    assert sb.main(["--store", str(store), "table", ident, "--runtime"]) == 3


def test_oracle_export_shape(store):
    t = table_by(store, "copy-rules", "Level 2")
    cfgs = sb.to_oracle(t)
    assert len(cfgs) == 2 and cfgs[0]["dice"] == "1d6" and cfgs[0]["sides"] == 6
    assert cfgs[0]["rows"][0] == {"low": 1, "high": 1, "result": "Orc"}
    assert cfgs[1]["rows"][0]["result"] == "2d4"
    react = [c for t2 in tables_of(store) if t2.get("label") == "tbl-react"
             for c in sb.to_oracle(t2)][0]
    assert react["rows"][0]["low"] == -999 and react["rows"][-1]["high"] == 999


def test_duplicate_tables_are_flagged(store):
    gems = [t for t in tables_of(store) if t.get("label") == "gem-table"]
    assert len(gems) == 1 and gems[0]["dup_of"] is None
    again = dict(gems[0], id="copy:dup", use_class="reference")
    sb.mark_duplicates([gems[0], again], {gems[0]["doc"]: "text", "copy": "text"})
    assert again["dup_of"] == gems[0]["id"]


# --------------------------------------------------------------------------- roll


def test_roll_distribution_over_a_fixed_seed():
    t = tb.finish(tb.detect_layout(STOCKING)[0][0])
    t["id"] = "t"
    rng = random.Random(42)
    counts: dict[str, int] = {}
    for _ in range(2000):
        r = tb.roll_table(t, rng)
        counts[r["text"]] = counts.get(r["text"], 0) + 1
    again = random.Random(42)
    first = [tb.roll_table(t, again)["roll"] for _ in range(20)]
    assert first == [tb.roll_table(t, random.Random(42))["roll"]] + first[1:]
    assert sum(counts.values()) == 2000
    # a 40-wide range (21-60) near 40%, a 4-wide range (17-20) near 4%
    assert 700 <= counts["Monster"] <= 900
    assert 40 <= counts["Unguarded Treasure"] <= 130
    assert counts["Special"] > 0 and counts["Trap with Treasure"] > 0


def test_roll_2d6_follows_the_bell_curve():
    t = {"id": "r", "kind": "roll", "die": "2d6", "coverage": "complete", "gaps": [],
         "rows": [{"lo": 2, "hi": 12, "text": "any"}]}
    rng = random.Random(1)
    vals = [tb.roll_table(t, rng)["roll"] for _ in range(3000)]
    assert min(vals) >= 2 and max(vals) <= 12
    assert vals.count(7) > vals.count(2) * 3


def test_roll_with_column_and_modifier():
    t = tb.finish(tb.detect_layout(SIDE_BY_SIDE)[0][1])
    t["id"] = "w"
    res = tb.roll_table(t, random.Random(3), column="Number")
    assert res["column"] == "Number" and res["text"] in ("2d4", "1d6", "1d2", "1d3", "1")
    with pytest.raises(tb.RollError) as err:
        tb.roll_table(t, random.Random(3), column="Nope")
    assert err.value.code == "no_column"


def test_roll_open_ended_table_needs_a_die():
    t = tb.finish(tb.detect_pipe(MIRROR_QMD)[1])
    t["id"] = "react"
    with pytest.raises(tb.RollError) as err:
        tb.roll_table(t, random.Random(1))
    assert err.value.code == "no_die"
    assert tb.roll_table(t, random.Random(1), die="2d6", modifier=-10)["text"] \
        == "Immediate Attack"
    assert tb.roll_table(t, random.Random(1), die="2d6", modifier=+10)["text"] \
        == "Very Favorable"


def test_roll_refuses_runtime_on_facts_and_reference(store, capsys):
    stock = [t["id"] for t in tables_of(store) if t["doc"].startswith("facts-rules")][0]
    ref = [t["id"] for t in tables_of(store) if t["doc"].startswith("reference-rules")][0]
    cp = table_by(store, "copy-rules", "Level 1")["id"]
    assert sb.main(["--store", str(store), "roll", stock, "--runtime", "--seed", "1"]) == 3
    assert "REFUSED [runtime]" in capsys.readouterr().out
    assert sb.main(["--store", str(store), "roll", ref, "--runtime", "--seed", "1"]) == 3
    capsys.readouterr()
    assert sb.main(["--store", str(store), "roll", cp, "--runtime", "--seed", "1"]) == 0
    capsys.readouterr()
    # without --runtime: facts rolls; a reference table prints the marker first
    assert sb.main(["--store", str(store), "roll", stock, "--seed", "1"]) == 0
    assert not capsys.readouterr().out.startswith(sb.MARKER)
    assert sb.main(["--store", str(store), "roll", ref, "--seed", "1"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == sb.MARKER


def test_roll_into_a_gap_of_a_partial_table_refuses(store, capsys):
    t = {"id": "p", "kind": "roll", "die": "d6", "coverage": "partial", "gaps": [[3, 4]],
         "use_class": "copy", "runtime_ok": True, "marker": None,
         "rows": [{"lo": 1, "hi": 2, "text": "a"}, {"lo": 5, "hi": 6, "text": "b"}]}
    seen = {"gap": 0, "ok": 0}
    for seed in range(40):
        try:
            res = sb.roll_checked(t, True, random.Random(seed))
            assert res["roll"] in (1, 2, 5, 6)
            seen["ok"] += 1
        except tb.RollError as exc:
            assert exc.code == "gap" and "gap" in str(exc)
            seen["gap"] += 1
    assert seen["gap"] > 0 and seen["ok"] > 0
    # the same through the CLI: a store whose table is partial exits 3 on a gap seed
    ident = table_by(store, "copy-rules", "Level 1")["id"]
    tables = sb.load_tables(store)
    for tt in tables:
        if tt["id"] == ident:
            tt["rows"] = [r for r in tt["rows"] if r["lo"] not in (3, 4)]
            tt["coverage"], tt["gaps"] = "partial", [[3, 4]]
    sb.write_ndjson(store / sb.TABLES_FILE, tables)
    codes = {sb.main(["--store", str(store), "roll", ident, "--seed", str(s)])
             for s in range(30)}
    capsys.readouterr()
    assert codes == {0, 3}
    assert sb.main(["--store", str(store), "tables"]) == 0  # rebuild restores the file


# --------------------------------------------------------------------------- blocks


def test_bfrpg_layout_block_normalised():
    found = bl.parse_bfrpg_layout(BFRPG_BLOCK)
    assert len(found) == 1
    m = bl.monster_from_fields(found[0]["name"], found[0]["fields"], "bfrpg")
    assert m["name"] == "Goblin"
    assert (m["ac"], m["hd"], m["move"], m["morale"], m["xp"]) == ("14", "1-1", "30'", "7", "10")
    assert m["attacks"] == "1 weapon" and m["damage"] == "1d6 or by weapon"
    assert m["no_appearing"] == "2d4, Wild 6d10, Lair 6d10"
    assert m["save_as"] == "Fighter: 1" and m["treasure_type"] == "R each; C in lair"
    assert m["derived"]["no_appearing"] == {"base": "2d4", "wild": "6d10", "lair": "6d10"}
    assert m["derived"]["treasure"]["individual"] == ["R"]
    assert m["derived"]["treasure"]["lair"] == ["C"]
    assert m["hp"] is None and m["alignment"] is None
    assert set(m["missing"]) == {"hp", "alignment"}
    assert all(k in m for k in bl.MONSTER_FIELDS)


def test_json_monster_repairs_lost_apostrophe_and_odd_save_key():
    m = bl.monster_from_json({
        "Name": "Jelly, Black", "Armor Class:": "14", "Hit Dice:": "10* (+9)",
        "No.\u00a0of Attacks:": "1 pseudopod", "Damage:": "3d8", "Movement:": "20\ufffd",
        "No.\u00a0Appearing:": "1", "Save As: Fighter:": "10", "Morale:": "12",
        "Treasure Type:": "None", "XP:": "1,390", "": ""})
    assert m["move"] == "20'" and m["save_as"] == "Fighter: 10" and m["xp"] == "1,390"
    assert m["warnings"] == ["repaired U+FFFD in source text"]


def test_treasure_letter_parse():
    p = bl.parse_treasure_letters
    assert p("P, Q each, C, K in Lair") == {"individual": ["P", "Q"], "lair": ["C", "K"],
                                            "default": [], "special": False}
    assert p("B")["default"] == ["B"] and p("None")["default"] == []
    assert p("U or special")["special"] is True


def test_items_and_classes():
    items = bl.items_from_json([
        [{"Item": "Backpack", "Price": "4 gp", "Weight": "*"}],
        [{"Weapon": "Hand Axe", "Price": "15 sp", "Size": "S", "Weight": "5", "Dmg.": "1d6"}],
        [{"Armor Type": "Shield", "Price": "7 gp", "Weight": "5", "AC": "+1"}],
    ])
    by = {i["name"]: i for i in items}
    assert by["Hand Axe"]["kind"] == "weapon" and by["Hand Axe"]["cost_gp"] == 1.5
    assert by["Hand Axe"]["damage"] == "1d6" and by["Hand Axe"]["raw"] == {"Price": "15 sp", "Size": "S"}
    assert by["Shield"]["kind"] == "armour" and by["Shield"]["ac"] == "+1"
    assert by["Backpack"]["kind"] == "gear" and by["Backpack"]["weight"] == "*"
    cls = bl.parse_classes_qmd(CLASSES_QMD)
    assert len(cls) == 1 and cls[0]["name"] == "Fighter"
    assert cls[0]["xp_by_level"] == {"1": 0, "2": 2000, "3": 4000} and cls[0]["hd"] == "d8"
    assert cls[0]["saves"]["2-3"]["Magic Wands"] == "12"
    assert "any weapon" in cls[0]["weapons"] and "any armor" in cls[0]["armour"]


def test_blocks_command(store, capsys):
    blocks = sb.read_ndjson(store / sb.BLOCKS_FILE)
    gob = [b for b in blocks if b["name"] == "Goblin"][0]
    assert gob["use_class"] == "copy" and gob["runtime_ok"] is True and gob["marker"] is None
    assert gob["source"] == "source: copy-rules-pdf p2"
    wyr = [b for b in blocks if b["name"] == "Wyrmling"][0]
    assert wyr["use_class"] == "reference" and wyr["marker"] == sb.MARKER
    assert wyr["runtime_ok"] is False
    assert [b["name"] for b in blocks if b["kind"] == "class"] == ["Fighter"]
    assert sb.main(["--store", str(store), "blocks", "--list", "--kind", "monster",
                    "--runtime"]) == 0
    out = capsys.readouterr().out
    assert "Goblin" in out and "Wyrmling" not in out
    assert sb.main(["--store", str(store), "block", wyr["id"]]) == 0
    assert capsys.readouterr().out.splitlines()[0] == sb.MARKER
    assert sb.main(["--store", str(store), "block", wyr["id"], "--runtime"]) == 3


# --------------------------------------------------------------------------- generate

PROCS = {
    "room": {
        "name": "room", "args": ["level"],
        "steps": [
            {"id": "contents", "kind": "roll",
             "select": [{"doc": "facts-rules", "die": "d%", "has_text": "Trap with Treasure"}],
             "gap": "no stocking table in a usable source"},
            {"id": "wander", "kind": "wander", "when": {"var": "contents.text",
                                                          "matches": "^Monster"},
             "options": [{"levels": [1, 1], "select": {"doc": "copy-rules",
                                                       "title": "Level 1"}}]},
            {"id": "monster", "kind": "monster", "when": {"var": "wander", "present": True},
             "name_from": "wander.name"},
            {"id": "number", "kind": "number", "when": {"var": "wander", "present": True},
             "prefer": ["wander.number_cell", "monster.no_appearing_parsed.base"]},
            {"id": "treasure", "kind": "treasure",
             "when": {"var": "contents.text", "matches": "^Monster with Treasure"},
             "letters_from": "monster.treasure_parsed", "contexts": ["lair", "default"],
             "types": [{"doc": "copy-rules", "title": "Treasure Types"}]},
        ],
    },
    "refonly": {
        "name": "refonly", "args": ["level"],
        "steps": [{"id": "secret", "kind": "roll",
                   "select": [{"doc": "reference-rules"}], "gap": "only a reference table"}],
    },
    "enc": {
        "name": "enc", "args": ["level"],
        "steps": [
            {"id": "wander", "kind": "wander", "options": [
                {"levels": [1, 1], "select": {"doc": "copy-rules", "title": "Level 1"}}]},
            {"id": "monster", "kind": "monster", "name_from": "wander.name"},
            {"id": "reaction", "kind": "reaction", "die": "2d6",
             "select": [{"doc": "copy-rules", "title": "Reaction"}], "gap": "no reaction table"},
            {"id": "morale", "kind": "morale", "score_from": "monster.morale",
             "rule": [{"doc": "copy-rules-pdf", "page": 1, "note": "2d6 under morale"}]},
        ],
    },
}


def run_gen(store: Path, tmp: Path, name: str, *extra: str) -> tuple[int, dict]:
    pf = tmp / "procs.json"
    pf.write_text(json.dumps({"procedures": PROCS}), encoding="utf-8")
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = sb.main(["--store", str(store), "generate", name, "--procedures", str(pf), *extra])
    return rc, json.loads(buf.getvalue())


def test_generate_room_composes_steps_with_source_tags(store, tmp_path):
    rc = out = None
    for seed in range(200):
        rc, out = run_gen(store, tmp_path, "room", "--level", "1", "--seed", str(seed))
        if out["steps"][0]["result"]["text"] == "Monster with Treasure":
            break
    else:
        pytest.fail("no seed gave Monster with Treasure")
    assert rc == 0 and out["complete"] is True and out["gaps"] == []
    steps = {s["id"]: s for s in out["steps"]}
    assert steps["contents"]["result"]["table"] == "facts-rules-pdf:p1:t1"
    assert steps["wander"]["result"]["name"] == "Goblin"
    assert steps["monster"]["result"]["block"] == "copy-rules-pdf:p2:m1"
    assert steps["number"]["result"]["expr"] in ("1d4", "2d6", "1d6", "1d8", "1d3")
    t = steps["treasure"]["result"]["treasures"]
    assert t[0]["type"] == "C" and t[0]["table"] == "copy-rules-pdf:p4:t1"
    for s in out["steps"]:
        for r in s.get("rolls", []):
            if "table" in r:
                assert r["source"].startswith("source: ") and ":p" in r["table"]
            else:
                assert r["what"] == "number appearing"
    assert steps["treasure"]["rolls"] and all("table" in r for r in steps["treasure"]["rolls"])
    assert "source: facts-rules-pdf p1" in out["sources"]
    assert "source: copy-rules-pdf p1" in out["sources"]
    assert out["runtime_safe"] is False  # the stocking table is facts-class


def test_generate_is_deterministic_for_a_seed(store, tmp_path):
    a = run_gen(store, tmp_path, "room", "--level", "1", "--seed", "11")[1]
    b = run_gen(store, tmp_path, "room", "--level", "1", "--seed", "11")[1]
    assert a == b


def test_generate_runtime_names_the_gap_instead_of_using_a_facts_table(store, tmp_path):
    rc, out = run_gen(store, tmp_path, "room", "--level", "1", "--seed", "1", "--runtime")
    assert rc == 1 and out["complete"] is False
    assert out["gaps"][0]["step"] == "contents"
    assert "no stocking table" in out["gaps"][0]["gap"]
    assert out["steps"][0].get("result") is None
    assert out["steps"][1].get("skipped") is True


def test_generate_procedure_pointing_at_a_reference_table_is_refused(store, tmp_path):
    for flags in ((), ("--runtime",)):
        rc, out = run_gen(store, tmp_path, "refonly", "--level", "1", "--seed", "1", *flags)
        assert rc == 1 and out["gaps"][0]["gap"] == "only a reference table"
        assert out["steps"][0].get("result") is None and out["sources"] == []


def test_generate_encounter_with_reaction_and_morale_runtime_safe(store, tmp_path):
    rc, out = run_gen(store, tmp_path, "enc", "--level", "1", "--seed", "5", "--runtime")
    assert rc == 0 and out["complete"] and out["runtime_safe"] is True
    steps = {s["id"]: s for s in out["steps"]}
    assert steps["reaction"]["result"]["text"] in ("Hostile", "Wary", "Neutral", "Friendly",
                                                   "Helpful")
    mor = steps["morale"]["result"]
    assert mor["morale"] == 7 and mor["result"] in ("stands", "breaks") and 2 <= mor["roll"] <= 12
    assert mor["source"] == "source: copy-rules-pdf p1"


def test_generate_needs_its_arguments(store, tmp_path):
    pf = tmp_path / "p2.json"
    pf.write_text(json.dumps({"procedures": PROCS}), encoding="utf-8")
    assert sb.main(["--store", str(store), "generate", "room", "--procedures", str(pf)]) == 3
    assert sb.main(["--store", str(store), "generate", "nope", "--procedures", str(pf)]) == 2


def test_shipped_procedures_json_is_valid_and_names_known_kinds():
    procs = sb.load_procedures(sb.DEFAULT_PROCEDURES)
    assert {"room", "encounter", "treasure"} <= set(procs)
    for p in procs.values():
        for step in p["steps"]:
            assert step["kind"] in gen.STEPS


STUDIO_REF = "example-game/data/baked/dungeon_tables.json#stocking"


def studio_procs() -> dict:
    return {"sroom": {"name": "sroom", "args": ["level"],
                      "steps": [{"id": "contents", "kind": "roll",
                                 "select": [{"studio": STUDIO_REF, "die": "d%"}],
                                 "gap": "no studio stocking table"}]}}


def run_studio_gen(store: Path, tmp: Path, studio: Path) -> tuple[int, dict]:
    pf = tmp / "studio-procs.json"
    pf.write_text(json.dumps({"procedures": studio_procs()}), encoding="utf-8")
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = sb.main(["--store", str(store), "generate", "sroom", "--procedures", str(pf),
                      "--level", "1", "--seed", "7", "--runtime",
                      "--studio-root", str(studio)])
    return rc, json.loads(buf.getvalue())


def test_generate_runtime_reads_a_studio_roll_table(store, tmp_path):
    baked = tmp_path / "studio" / "example-game" / "data" / "baked"
    baked.mkdir(parents=True)
    data = {"stocking": {"die": "d100", "rows": [{"lo": 1, "hi": 100,
                                                  "contents": "monster_with_treasure"}],
                         "source": "fixture-book p1"}}
    (baked / "dungeon_tables.json").write_text(json.dumps(data), encoding="utf-8")
    rc, out = run_studio_gen(store, tmp_path, tmp_path / "studio")
    assert rc == 0 and out["complete"] is True and out["runtime_safe"] is True
    assert out["steps"][0]["result"]["text"] == "Monster with Treasure"
    src = out["steps"][0]["rolls"][0]["source"]
    assert src.startswith("source: studio:example-game/") and "fixture-book p1" in src


def test_generate_runtime_still_refuses_a_facts_store_table(store, tmp_path):
    rc, out = run_gen(store, tmp_path, "room", "--level", "1", "--seed", "1", "--runtime",
                      "--studio-root", str(tmp_path / "studio"))
    assert rc == 1 and out["complete"] is False
    assert out["gaps"][0]["step"] == "contents"
    assert "no stocking table" in out["gaps"][0]["gap"]


def test_a_studio_selector_with_no_file_is_a_gap(store, tmp_path):
    rc, out = run_studio_gen(store, tmp_path, tmp_path / "studio")
    assert rc == 1 and out["complete"] is False
    assert out["gaps"][0] == {"step": "contents", "gap": "no studio stocking table"}
    assert out["steps"][0].get("result") is None


def test_the_shipped_room_procedure_selects_the_studio_stocking_table_first():
    procs = sb.load_procedures(sb.DEFAULT_PROCEDURES)
    contents = [s for s in procs["room"]["steps"] if s["id"] == "contents"][0]
    assert contents["select"][0] == {"studio": STUDIO_REF, "die": "d%"}


def run_shipped_room_gen(store: Path, studio: Path) -> tuple[int, dict]:
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = sb.main(["--store", str(store), "generate", "room", "--level", "1", "--seed",
                      "1", "--runtime", "--studio-root", str(studio)])
    return rc, json.loads(buf.getvalue())


def test_the_shipped_room_procedure_rolls_contents_from_a_studio_file(store, tmp_path):
    baked = tmp_path / "studio" / "example-game" / "data" / "baked"
    baked.mkdir(parents=True)
    data = {"stocking": {"die": "d100", "rows": [
        {"lo": 1, "hi": 60, "contents": "monster"},
        {"lo": 61, "hi": 84, "contents": "monster_with_treasure"},
        {"lo": 85, "hi": 100, "contents": "trap"}],
        "source": "fixture-book p1"}}
    (baked / "dungeon_tables.json").write_text(json.dumps(data), encoding="utf-8")
    rc, out = run_shipped_room_gen(store, tmp_path / "studio")
    assert rc in (0, 1)
    step = [s for s in out["steps"] if s["id"] == "contents"][0]
    assert step["result"]["text"] in ("Monster", "Monster with Treasure", "Trap")
    assert "studio:example-game/" in step["rolls"][0]["source"]


def coin_row(min_level: int, max_level: int, dice: str) -> dict:
    """A studio level row that always rolls coin and never gems, jewellery or magic."""
    return {"min_level": min_level, "max_level": max_level,
            "cp": [100, dice], "sp": [100, dice], "ep": [100, dice],
            "gp": [100, dice], "pp": [100, dice],
            "gems": [0, "1d4"], "jewellery": [0, "1d4"], "magic": [0, 1]}


def write_baked_treasure(studio: Path, unguarded: dict) -> None:
    baked = studio / "example-game" / "data" / "baked"
    baked.mkdir(parents=True)
    data = {"stocking": {"die": "d100",
                         "rows": [{"lo": 1, "hi": 100, "contents": "treasure"}],
                         "source": "fixture-book p1"},
            "unguarded_treasure": unguarded}
    (baked / "dungeon_tables.json").write_text(json.dumps(data), encoding="utf-8")


def run_shipped_room_at(store: Path, studio: Path, level: int) -> tuple[int, dict]:
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = sb.main(["--store", str(store), "generate", "room", "--level", str(level),
                      "--seed", "1", "--runtime", "--studio-root", str(studio)])
    return rc, json.loads(buf.getvalue())


def unguarded_step(out: dict) -> dict:
    return [s for s in out["steps"] if s["id"] == "treasure_unguarded"][0]


def test_generate_runtime_reads_the_studio_by_level_treasure_table(store, tmp_path):
    studio = tmp_path / "studio"
    write_baked_treasure(studio, {"levels": [coin_row(1, 1, "1d8"), coin_row(4, 5, "1d8")],
                                  "source": "fixture-book p1"})
    rc, out = run_shipped_room_gen(store, studio)
    assert rc == 0 and out["complete"] is True and out["runtime_safe"] is True
    step = unguarded_step(out)
    coins = step["result"]["treasures"][0]["coins"]
    assert coins and all(c["amount"] % 100 == 0 for c in coins)
    src = step["result"]["treasures"][0]["source"]
    assert "studio:example-game/" in src and "#unguarded_treasure" in src


def test_a_studio_level_row_is_keyed_by_its_bounds(store, tmp_path):
    studio = tmp_path / "studio"
    write_baked_treasure(studio, {"levels": [coin_row(1, 1, "1d4"), coin_row(4, 5, "1d8"),
                                             coin_row(8, 99, "1d10")],
                                  "source": "fixture-book p1"})
    rc, out = run_shipped_room_at(store, studio, 5)
    assert rc == 0 and out["complete"] is True
    assert unguarded_step(out)["result"]["treasures"][0]["coins"][0]["expr"] == "1d8"
    rc, out = run_shipped_room_at(store, studio, 12)
    assert rc == 0 and out["complete"] is True
    assert unguarded_step(out)["result"]["treasures"][0]["coins"][0]["expr"] == "1d10"


def test_a_studio_level_table_with_no_source_is_a_gap(store, tmp_path):
    studio = tmp_path / "studio"
    write_baked_treasure(studio, {"levels": [coin_row(1, 1, "1d8")]})
    rc, out = run_shipped_room_gen(store, studio)
    assert rc == 1 and out["complete"] is False
    gaps = [g for g in out["gaps"] if g["step"] == "treasure_unguarded"]
    assert gaps and "unguarded treasure" in gaps[0]["gap"]


def gems_row(min_level: int, max_level: int) -> dict:
    """A studio level row that always rolls gems and never coin, jewellery or magic."""
    return {"min_level": min_level, "max_level": max_level,
            "cp": [0, "1d8"], "sp": [0, "1d8"], "ep": [0, "1d8"],
            "gp": [0, "1d8"], "pp": [0, "1d8"],
            "gems": [100, "1d4"], "jewellery": [0, "1d4"], "magic": [0, 1]}


def gem_value_row(lo: int, hi: int, value_gp: int | None) -> dict:
    """A studio gem row over a die range; no value_gp key at all when value_gp is None."""
    row = {"lo": lo, "hi": hi, "grade": "ornamental", "count": "1d4"}
    if value_gp is not None:
        row["value_gp"] = value_gp
    return row


def write_baked_gems(studio: Path, gems: dict) -> None:
    baked = studio / "example-game" / "data" / "baked"
    baked.mkdir(parents=True)
    data = {"stocking": {"die": "d100",
                         "rows": [{"lo": 1, "hi": 100, "contents": "treasure"}],
                         "source": "fixture-book p1"},
            "unguarded_treasure": {"levels": [gems_row(1, 1)], "source": "fixture-book p1"},
            "gems": gems}
    (baked / "dungeon_tables.json").write_text(json.dumps(data), encoding="utf-8")


def gem_field(out: dict) -> dict:
    return unguarded_step(out)["result"]["treasures"][0]["gems"]


def test_generate_runtime_reads_the_studio_gem_value_table(store, tmp_path):
    studio = tmp_path / "studio"
    write_baked_gems(studio, {"die": "d100", "rows": [gem_value_row(1, 100, 50)],
                              "source": "fixture-book p1"})
    rc, out = run_shipped_room_gen(store, studio)
    assert rc == 0 and out["complete"] is True and out["runtime_safe"] is True
    gems = gem_field(out)
    assert gems["count"] >= 1 and gems["value_gp"] == 50 * gems["count"]
    assert all(v["base_value_gp"] == 50 for v in gems["values"])
    assert gems["values"][0]["type"] == "Ornamental"
    assert any("#gems" in s for s in out["sources"])


def test_a_studio_gem_table_with_no_value_is_a_gap(store, tmp_path):
    studio = tmp_path / "studio"
    write_baked_gems(studio, {"die": "d100", "rows": [gem_value_row(1, 100, None)],
                              "source": "fixture-book p1"})
    rc, out = run_shipped_room_gen(store, studio)
    assert rc == 1 and out["complete"] is False
    gems = gem_field(out)
    assert gems["value_gp"] == 0 and "no gem value table" in gems["note"]
    gaps = [g for g in out["gaps"] if g["step"] == "treasure_unguarded"]
    assert gaps and "gem values are not rolled" in gaps[0]["gap"]


def test_name_matching_and_key_matching():
    assert gen.name_key("Jelly, Green*") == gen.name_key("Green Jelly")
    assert gen.key_matches("4-5", "5") and gen.key_matches("8+", "12")
    assert not gen.key_matches("4-5", "6") and gen.key_matches("B", "b")


def test_status_reports_extraction_counts(store, capsys):
    assert sb.main(["--store", str(store), "status"]) == 0
    out = capsys.readouterr().out
    assert "tables.ndjson: roll=" in out and "tables class copy:" in out
    assert "blocks kind monster:" in out and "procedures: 3" in out

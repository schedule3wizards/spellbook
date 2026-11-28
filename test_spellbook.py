"""Tests for spellbook.py. No real PDF and no poppler needed: the text extractor is injected."""

from __future__ import annotations

import json
import sqlite3
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import spellbook as sb  # noqa: E402

CATALOG = """\
# Fixture catalog

## Read this session (VERIFIED)

| File | What it is | Verdict | Note |
| --- | --- | --- | --- |
| `Alpha Rules.pdf` | the rules | VERIFIED | Creative Commons CC BY-SA, numbers only |
| `sub/Beta.PDF`, `.png` | a module | UNVERIFIED | CC0 claimed on the cover, not read |
| `Gamma_(1).pdf` | a primer | VERIFIED | "All text in this primer is released into the Public Domain." (page 2) |

## Licence read (INFERRED)

| File | What it is |
| --- | --- |
| `notes.md` | notes, **not** CC0, desk reference only |

## Loose files

- `art.png`, `pack.zip` - art and tokens
- `books/` - the whole folder
"""


class FakeBackend:
    """A fake "PDF" is a text file whose pages are separated by form feeds."""

    def __init__(self) -> None:
        self.text_calls = 0

    def version(self) -> str:
        return "fake-pdftotext 0"

    def text(self, path: Path, layout: bool):
        self.text_calls += 1
        body = path.read_text(encoding="utf-8")
        if layout:
            body = body.replace("\n", "\n  ")
        return body, []

    def info(self, path: Path) -> dict:
        pages = len(sb.split_pages(path.read_text(encoding="utf-8")))
        return {"pages": pages, "title": path.stem, "author": "A. Author", "creator": "fake",
                "source": "fake"}

    def outline(self, path: Path) -> list[dict]:
        return [{"title": "Start", "level": 0, "page": 1}]


def make_library(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "Alpha Rules.pdf").write_text(
        "Cover page\fThe weapon expertise table\nGrand Master tier\f", encoding="utf-8"
    )
    (root / "Gamma_(1).pdf").write_text(
        "Intro\fThe torchbearer checks morale\fAppendix\f", encoding="utf-8"
    )
    (root / "sub").mkdir()
    (root / "sub" / "Beta.PDF").write_text("\f\f\fonly the last page has text\f", encoding="utf-8")
    (root / "notes.md").write_bytes(b"line one\r\nthe torchbearer carries the light\r\n")
    (root / "art.png").write_bytes(b"\x89PNG not really")
    with zipfile.ZipFile(root / "pack.zip", "w") as z:
        z.writestr("tokens/orc.png", b"x")
        z.writestr("readme.txt", b"y")
    (root / ".git").mkdir()
    (root / ".git" / "config.txt").write_text("never extracted", encoding="utf-8")
    (root / "_extracted").mkdir()
    (root / "_extracted" / "old.txt").write_text("never extracted", encoding="utf-8")


def store_of(root: Path) -> Path:
    return root / "_extracted"


def ingest(root: Path, backend: FakeBackend, *extra: str, overrides: dict | None = None,
           catalog: str = CATALOG) -> int:
    cat = root.parent / "catalog.md"
    cat.write_text(catalog, encoding="utf-8")
    ov = root.parent / "overrides.json"
    if overrides is not None:
        ov.write_text(json.dumps(overrides), encoding="utf-8")
    elif ov.exists():
        ov.unlink()
    return sb.main(
        ["--store", str(store_of(root)), "ingest", str(root), "--catalog-file", str(cat),
         "--overrides", str(ov), "--jobs", "2", *extra],
        backend=backend,
    )


def cli(root: Path, *argv: str) -> int:
    # `names` reads the rulings of an overrides file: the fixture's, never the shipped one
    extra = ["--overrides", str(root.parent / "overrides.json")] if argv[:1] == ("names",) \
        and "--overrides" not in argv else []
    return sb.main(["--store", str(store_of(root)), *argv, *extra])


def page_file(root: Path, slug: str, page: int, mode: str = "raw") -> str:
    return (store_of(root) / "docs" / slug / mode / f"{page:04d}.txt").read_text(encoding="utf-8")


def meta_of(root: Path, slug: str) -> dict:
    return json.loads((store_of(root) / "docs" / slug / "meta.json").read_text(encoding="utf-8"))


@pytest.fixture
def lib(tmp_path):
    root = tmp_path / "lib"
    make_library(root)
    assert ingest(root, FakeBackend()) == 0
    return root


# --------------------------------------------------------------------------- pure functions


def test_split_pages_on_form_feed():
    assert sb.split_pages("a\fb\f") == ["a", "b"]
    assert sb.split_pages("a\fb") == ["a", "b"]
    assert sb.split_pages("a\f\fc\f") == ["a", "", "c"]
    assert sb.split_pages("") == []


@pytest.mark.parametrize(
    ("verdict", "note", "expected"),
    [
        ("VERIFIED", "Public domain outright", sb.COPY),
        ("VERIFIED", "CC0 text", sb.COPY),
        ("VERIFIED", "Creative Commons CC BY 4.0, credit required", sb.COPY),
        ("INFERRED", "CC BY-SA, so numbers only", sb.FACTS),
        ("VERIFIED", "OGL 1.0a, Chapters I-III Open Game Content", sb.FACTS),
        ("VERIFIED", "CC BY-NC-SA", sb.REFERENCE),
        ("UNVERIFIED", "CC0", sb.REFERENCE),
        ("VERIFIED", "a pamphlet with a copyright line", sb.REFERENCE),
        ("INFERRED", "(c) 2021 Sine Nomine, not CC0. Desk reference only", sb.REFERENCE),
        ("VERIFIED", "public domain text, OGL for borrowed terms", sb.FACTS),
    ],
)
def test_use_class_mapping(verdict, note, expected):
    assert sb.classify(verdict, note)[0] == expected


def test_marker_text_is_exact():
    assert sb.MARKER == "FOR REFERENCE ONLY! FORBIDDEN ILLEGAL"
    assert sb.marker_for(sb.REFERENCE) == sb.MARKER
    assert sb.marker_for(sb.FACTS) is None
    assert sb.marker_for(sb.COPY) is None


def test_catalog_parse_and_match():
    entries = sb.parse_catalog(CATALOG)
    by_token = {e["token"]: e for e in entries}
    assert by_token["Alpha Rules.pdf"]["verdict"] == "VERIFIED"
    assert by_token["sub/Beta.PDF"]["verdict"] == "UNVERIFIED"
    assert by_token["sub/Beta.png"]["verdict"] == "UNVERIFIED"
    assert by_token["notes.md"]["verdict"] == "INFERRED"
    assert by_token["art.png"]["verdict"] == "UNVERIFIED"
    assert by_token["books/"]["verdict"] == "UNVERIFIED"
    assert sb.match_catalog("Alpha Rules.pdf", entries)["token"] == "Alpha Rules.pdf"
    assert sb.match_catalog("deeper/sub/beta.pdf", entries)["token"] == "sub/Beta.PDF"
    assert sb.match_catalog("books/inner/x.pdf", entries)["token"] == "books/"
    assert sb.match_catalog("unlisted.pdf", entries) is None


def test_catalog_evidence_takes_longest_quote_and_pages():
    ev = sb.catalog_evidence('"Designation of Open Content": "All text here is Public Domain, '
                             'no credit." (pages 343-345)')
    assert ev["text"] == "All text here is Public Domain, no credit."
    assert ev["page"] == "343-345"
    assert sb.catalog_evidence("no quotes at all") is None


def test_resolve_page_ranges_splits_one_document_into_two_classes():
    ev = {"text": "Chapters I-III are Open Game Content", "page": 402}
    ranges, warnings = sb.resolve_page_ranges(
        10, sb.FACTS, ev, [{"pages": [7, 12], "class": "reference", "note": "IV-VI"}]
    )
    assert warnings == ["override range 7-12 exceeds 10 pages"]
    assert [(r["pages"], r["class"], r["marker"]) for r in ranges] == [
        ([1, 6], "facts", None),
        ([7, 10], "reference", sb.MARKER),
    ]
    assert ranges[0]["evidence"] == ev
    assert sb.page_classes(ranges, 10) == ["facts"] * 6 + ["reference"] * 4


def test_overrides_reject_bad_ranges(tmp_path):
    bad = tmp_path / "o.json"
    bad.write_text(json.dumps({"overrides": [
        {"path": "x.pdf", "ranges": [{"pages": [5, 2], "class": "facts"}]}]}), encoding="utf-8")
    with pytest.raises(ValueError):
        sb.load_overrides(bad)
    bad.write_text(json.dumps({"overrides": [{"path": "x.pdf", "class": "open"}]}),
                   encoding="utf-8")
    with pytest.raises(ValueError):
        sb.load_overrides(bad)


def test_shipped_overrides_file_loads():
    ov = sb.load_overrides(sb.DEFAULT_OVERRIDES)
    assert ov and all({"path", "licences", "verdict"} <= set(o) for o in ov), "THE TEMPLATE OVERRIDES DO NOT LOAD"


# --------------------------------------------------------------------------- ingest


def test_ingest_writes_verbatim_pages_meta_and_provenance(lib):
    out = store_of(lib)
    assert page_file(lib, "alpha-rules-pdf", 2) == "The weapon expertise table\nGrand Master tier"
    meta = meta_of(lib, "alpha-rules-pdf")
    assert meta["pages"] == 2
    assert meta["use_class"] == sb.FACTS
    assert meta["marker"] is None
    assert meta["tool_version"] == sb.TOOL_VERSION
    assert meta["sha256"] and meta["ingested_at"] and meta["source_path"].endswith("Alpha Rules.pdf")
    assert json.loads((out / "docs" / "alpha-rules-pdf" / "outline.json").read_text(
        encoding="utf-8"))[0]["title"] == "Start"
    beta = meta_of(lib, "sub-beta-pdf")
    assert beta["empty_pages"] == [1, 2, 3]
    assert beta["needs_ocr"] is True
    assert beta["use_class"] == sb.REFERENCE
    assert beta["evidence"] is None
    gamma = meta_of(lib, "gamma-1-pdf")
    assert gamma["evidence"]["text"].startswith("All text in this primer")
    assert gamma["evidence"]["page"] == "2"
    raw_notes = (out / "docs" / "notes-md" / "raw" / "0001.txt").read_bytes()
    assert raw_notes == (sb.MARKER + "\nline one\r\nthe torchbearer carries the light\r\n").encode()
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    files = next(iter(manifest["sources"].values()))["files"]
    paths = {f["path"]: f for f in files}
    assert set(paths) == {"Alpha Rules.pdf", "Gamma_(1).pdf", "sub/Beta.PDF", "notes.md",
                          "art.png", "pack.zip"}
    assert paths["pack.zip"]["zip_members"] == ["tokens/orc.png", "readme.txt"]
    assert paths["art.png"]["status"] == "listed"
    log = [json.loads(x) for x in (out / "provenance.ndjson").read_text(
        encoding="utf-8").splitlines()]
    assert [e["event"] for e in log] == ["licence-read"] * 4 + ["ingest"]
    assert {d["slug"] for d in log[-1]["docs"]} >= {"alpha-rules-pdf", "sub-beta-pdf"}
    assert log[-1]["catalog"]["sha256"]


def test_marker_on_every_page_of_a_reference_doc_and_none_of_a_copy_doc(lib):
    for mode in ("raw", "layout"):
        for slug, pages in (("sub-beta-pdf", 4), ("notes-md", 1)):
            if mode == "layout" and slug == "notes-md":
                continue
            for n in range(1, pages + 1):
                assert page_file(lib, slug, n, mode).split("\n", 1)[0] == sb.MARKER
    assert meta_of(lib, "sub-beta-pdf")["marker"] == sb.MARKER
    assert meta_of(lib, "notes-md")["marker"] == sb.MARKER
    for slug in ("gamma-1-pdf", "alpha-rules-pdf"):
        for mode in ("raw", "layout"):
            for n in range(1, meta_of(lib, slug)["pages"] + 1):
                assert sb.MARKER not in page_file(lib, slug, n, mode)
        assert meta_of(lib, slug)["marker"] is None
    assert meta_of(lib, "gamma-1-pdf")["use_class"] == sb.COPY


def test_second_run_skips_unchanged_documents(tmp_path, capsys):
    root = tmp_path / "lib"
    make_library(root)
    first = FakeBackend()
    assert ingest(root, first) == 0
    assert first.text_calls == 6
    capsys.readouterr()
    second = FakeBackend()
    assert ingest(root, second) == 0
    assert second.text_calls == 0
    assert "SKIP  alpha-rules-pdf" in capsys.readouterr().out
    forced = FakeBackend()
    assert ingest(root, forced, "--force") == 0
    assert forced.text_calls == 6
    (root / "Alpha Rules.pdf").write_text("changed\f", encoding="utf-8")
    changed = FakeBackend()
    assert ingest(root, changed) == 0
    assert changed.text_calls == 2


def test_changed_override_reextracts_and_rewrites_markers(tmp_path):
    root = tmp_path / "lib"
    make_library(root)
    assert ingest(root, FakeBackend()) == 0
    assert sb.MARKER not in page_file(root, "alpha-rules-pdf", 2)
    ov = {"overrides": [{"path": "Alpha Rules.pdf",
                         "ranges": [{"pages": [2, 2], "class": "reference"}]}]}
    backend = FakeBackend()
    assert ingest(root, backend, overrides=ov) == 0
    assert backend.text_calls == 2
    assert sb.MARKER not in page_file(root, "alpha-rules-pdf", 1)
    assert page_file(root, "alpha-rules-pdf", 2).split("\n", 1)[0] == sb.MARKER


def test_override_splits_one_document_into_two_classes(tmp_path):
    root = tmp_path / "lib"
    make_library(root)
    ov = {"overrides": [{
        "path": "Alpha Rules.pdf",
        "evidence": {"text": "Chapter I is Open Game Content", "page": 2},
        "ranges": [{"pages": [2, 2], "class": "reference", "note": "Product Identity"}],
    }]}
    assert ingest(root, FakeBackend(), overrides=ov) == 0
    meta = meta_of(root, "alpha-rules-pdf")
    assert [(r["pages"], r["class"]) for r in meta["page_class_ranges"]] == [
        ([1, 1], "facts"), ([2, 2], "reference")]
    assert meta["marker"] is None and meta["marked_pages"] == 1
    assert sb.MARKER not in page_file(root, "alpha-rules-pdf", 1)
    assert page_file(root, "alpha-rules-pdf", 2).split("\n", 1)[0] == sb.MARKER
    db = sqlite3.connect(store_of(root) / "library.sqlite")
    got = db.execute("SELECT page, cls FROM pages WHERE doc = 'alpha-rules-pdf' AND mode = 'raw' "
                     "ORDER BY page").fetchall()
    assert got == [(1, "facts"), (2, "reference")]


def test_only_limits_extraction(tmp_path):
    root = tmp_path / "lib"
    make_library(root)
    backend = FakeBackend()
    assert ingest(root, backend, "--only", "alpha") == 0
    assert backend.text_calls == 2
    manifest = json.loads((store_of(root) / "manifest.json").read_text(encoding="utf-8"))
    files = next(iter(manifest["sources"].values()))["files"]
    status = {f["path"]: f["status"] for f in files}
    assert status["Alpha Rules.pdf"] == "extracted"
    assert status["sub/Beta.PDF"] == "not-selected"


def test_single_file_ingest_reuses_the_slug(tmp_path):
    root = tmp_path / "lib"
    make_library(root)
    assert ingest(root, FakeBackend()) == 0
    cat = root.parent / "catalog.md"
    backend = FakeBackend()
    assert sb.main(["--store", str(store_of(root)), "ingest", str(root / "Alpha Rules.pdf"),
                    "--catalog-file", str(cat), "--overrides", "none.json"],
                   backend=backend) == 0
    assert backend.text_calls == 0
    db = sqlite3.connect(store_of(root) / "library.sqlite")
    assert db.execute("SELECT COUNT(*) FROM docs WHERE slug LIKE 'alpha-rules%'").fetchone()[0] == 1


def test_url_is_refused(tmp_path, capsys):
    rc = sb.main(["--store", str(tmp_path / "s"), "ingest", "https://example.com/x.pdf",
                  "--no-catalog"], backend=FakeBackend())
    assert rc == 2
    assert "local paths only" in capsys.readouterr().out


def test_failure_is_reported_and_exit_code_is_1(tmp_path, capsys):
    class Broken(FakeBackend):
        def text(self, path, layout):
            raise RuntimeError("pdftotext rc=1: Syntax Error")

    root = tmp_path / "lib"
    make_library(root)
    assert ingest(root, Broken()) == 1
    assert "FAIL  alpha-rules-pdf" in capsys.readouterr().out


def test_missing_catalog_is_a_setup_failure(tmp_path):
    root = tmp_path / "lib"
    make_library(root)
    rc = sb.main(["--store", str(store_of(root)), "ingest", str(root), "--catalog-file",
                  str(tmp_path / "nope.md")], backend=FakeBackend())
    assert rc == 2


# --------------------------------------------------------------------------- search, show


def test_search_returns_planted_phrase_with_class_and_marker(lib, capsys):
    capsys.readouterr()
    assert cli(lib, "search", "weapon expertise") == 0
    line = capsys.readouterr().out.strip().splitlines()[0]
    assert line.startswith("alpha-rules-pdf  p.2  [facts]")
    assert "[weapon] [expertise]" in line
    assert sb.MARKER not in line
    assert cli(lib, "search", "torchbearer", "--class", "reference") == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert out == [out[0]] and out[0].startswith(f"{sb.MARKER}  notes-md  p.1  [reference]")
    assert cli(lib, "search", "torchbearer") == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 2
    for line in lines:
        assert line.startswith(sb.MARKER) == ("[reference]" in line)
    assert cli(lib, "search", "torchbearer", "--class", "facts") == 1
    assert cli(lib, "search", "no-such-phrase-anywhere") == 1
    assert cli(lib, "search", "Grand Master", "--doc", "alpha", "--mode", "layout") == 0
    assert sb.main(["--store", str(lib / "missing"), "search", "x"]) == 2


def test_show_prints_record_and_page(lib, capsys):
    capsys.readouterr()
    assert cli(lib, "show", "beta") == 0
    out = capsys.readouterr().out.splitlines()
    assert out and all(line.startswith(sb.MARKER) for line in out)
    assert cli(lib, "show", "sub-beta-pdf", "4") == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith(f"{sb.MARKER}  sub-beta-pdf  p.4  [reference]")
    assert out[1] == sb.MARKER
    assert out[2] == "only the last page has text"
    assert cli(lib, "show", "gamma", "2") == 0
    out = capsys.readouterr().out
    assert sb.MARKER not in out and "torchbearer checks morale" in out
    assert cli(lib, "show", "sub-beta-pdf", "9") == 2


def test_search_falls_back_to_any_word_with_more_words_first(tmp_path, capsys):
    root = tmp_path / "lib"
    make_library(root)
    assert ingest(root, FakeBackend()) == 0
    capsys.readouterr()
    db = sb.open_ro(sb.Path(store_of(root)))
    raw = db.execute("SELECT COUNT(*) FROM pages WHERE pages MATCH ? AND pages.mode = ?",
                     ("torchbearer morale expertise", "raw")).fetchone()[0]
    assert raw == 0
    rows, fell = sb.search(db, "torchbearer morale expertise")
    assert fell is True
    assert [r[0] for r in rows] == ["gamma-1-pdf", "alpha-rules-pdf", "notes-md"]
    assert cli(root, "search", "torchbearer morale expertise") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "no page holds every word; showing pages that hold any of them"
    assert lines[1].startswith("gamma-1-pdf  p.2  [copy]")
    assert lines[2].startswith("alpha-rules-pdf  p.2  [facts]")
    assert lines[3].startswith(f"{sb.MARKER}  notes-md  p.1  [reference]")
    assert cli(root, "search", "torchbearer morale expertise", "--runtime") == 0
    kept = capsys.readouterr().out.splitlines()
    assert kept[0] == lines[0]
    assert len(kept) == 2 and all(sb.MARKER not in line for line in kept[1:])


def test_search_miss_names_the_prefix_that_finds_other_endings(tmp_path, capsys):
    root = tmp_path / "lib"
    make_library(root)
    assert ingest(root, FakeBackend()) == 0
    capsys.readouterr()
    assert cli(root, "search", "moral") == 1
    err = capsys.readouterr().err
    assert "no hits for 'moral'" in err and "mora*" in err
    assert cli(root, "search", "mora*") == 0
    assert "gamma-1-pdf  p.2  [copy]  The torchbearer checks [morale]" in capsys.readouterr().out


def test_search_fallback_keeps_quoted_phrases_and_clean_queries(tmp_path, capsys):
    root = tmp_path / "lib"
    make_library(root)
    assert ingest(root, FakeBackend()) == 0
    assert sb.query_terms('"weapon expertise" table') == ["weapon expertise", "table"]
    assert sb.query_terms("weapon expertise") == ["weapon", "expertise"]
    capsys.readouterr()
    assert cli(root, "search", '"weapon expertise"') == 0
    assert "no page holds every word" not in capsys.readouterr().out
    assert cli(root, "search", '"weapon expertise" torchbearer') == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "no page holds every word; showing pages that hold any of them"
    assert any(line.startswith("alpha-rules-pdf  p.2  [facts]") for line in lines[1:])
    assert any(line.startswith("gamma-1-pdf  p.2  [copy]") for line in lines[1:])
    db = sb.open_ro(sb.Path(store_of(root)))
    assert sb.search(db, '"weapon expertise"')[1] is False


COPY_REF_CATALOG = """
# Catalog

## Read this session (VERIFIED)

| File | What it is | Verdict | Note |
| --- | --- | --- | --- |
| `Copy Primer.pdf` | primer | VERIFIED | CC0 text |

## Licence read (INFERRED)

| File | What it is | Verdict | Note |
| --- | --- | --- | --- |
| `Ref Notes.md` | notes | INFERRED | desk reference only |
"""


def copy_and_reference_library(root: Path) -> None:
    # One sentence written once on a copy page and once on a reference page, so their bm25
    # scores are equal and only the class can break the tie.
    root.mkdir(parents=True, exist_ok=True)
    (root / "Copy Primer.pdf").write_text("the torchbearer holds the light", encoding="utf-8")
    (root / "Ref Notes.md").write_text("the torchbearer holds the light", encoding="utf-8")


def test_search_ranks_copy_before_reference_at_an_equal_match(tmp_path, capsys):
    root = tmp_path / "lib"
    copy_and_reference_library(root)
    assert ingest(root, FakeBackend(), catalog=COPY_REF_CATALOG) == 0
    capsys.readouterr()
    db = sb.open_ro(sb.Path(store_of(root)))
    rows, fell = sb.search(db, "torchbearer")
    assert fell is False
    assert [(r[0], r[2]) for r in rows] == [("copy-primer-pdf", "copy"),
                                            ("ref-notes-md", "reference")]
    assert cli(root, "search", "torchbearer") == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and "no page holds every word" not in lines[0]
    assert lines[0].startswith("copy-primer-pdf  p.1  [copy]")
    assert lines[1].startswith(f"{sb.MARKER}  ref-notes-md  p.1  [reference]")
    assert cli(root, "search", "torchbearer", "--class", "reference") == 0
    refs = capsys.readouterr().out.splitlines()
    assert len(refs) == 1 and refs[0].startswith(sb.MARKER)
    assert cli(root, "search", "torchbearer", "--runtime") == 0
    one = capsys.readouterr().out.splitlines()
    assert len(one) == 1 and one[0].startswith("copy-primer-pdf")


HYPHEN_CATALOG = """
# Catalog

## Read this session (VERIFIED)

| File | What it is | Verdict | Note |
| --- | --- | --- | --- |
| `Men Notes.md` | notes | VERIFIED | CC0 text |
| `Wages Primer.pdf` | primer | VERIFIED | CC0 text |
"""


def hyphen_library(root: Path) -> None:
    # One hyphenated word on one page, another word on another: no page holds both.
    root.mkdir(parents=True, exist_ok=True)
    (root / "Men Notes.md").write_text("the men-at-arms hold the gate", encoding="utf-8")
    (root / "Wages Primer.pdf").write_text("garrison wages are paid monthly", encoding="utf-8")


def test_search_fallback_survives_a_hyphenated_term(tmp_path, capsys):
    root = tmp_path / "lib"
    hyphen_library(root)
    assert ingest(root, FakeBackend(), catalog=HYPHEN_CATALOG) == 0
    capsys.readouterr()
    db = sb.open_ro(sb.Path(store_of(root)))
    rows, fell = sb.search(db, "men-at-arms garrison stronghold")
    assert fell is True
    assert sorted({r[0] for r in rows}) == ["men-notes-md", "wages-primer-pdf"]
    assert cli(root, "search", "men-at-arms garrison stronghold", "--limit", "5") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "no page holds every word; showing pages that hold any of them"
    assert len(lines) == 3


STOP_CATALOG = """
# Catalog

## Read this session (VERIFIED)

| File | What it is | Verdict | Note |
| --- | --- | --- | --- |
| `Keep Primer.pdf` | primer | VERIFIED | CC0 text |

## Licence read (INFERRED)

| File | What it is | Verdict | Note |
| --- | --- | --- | --- |
| `Route Notes.md` | notes | INFERRED | desk reference only |
"""


def stop_library(root: Path) -> None:
    # The reference page holds only stop words, so it must never answer a content query.
    root.mkdir(parents=True, exist_ok=True)
    (root / "Keep Primer.pdf").write_text("hold the stronghold and withdraw", encoding="utf-8")
    (root / "Route Notes.md").write_text("the keep is by the road from the north", encoding="utf-8")


def test_search_fallback_drops_stop_words(tmp_path, capsys):
    root = tmp_path / "lib"
    stop_library(root)
    assert ingest(root, FakeBackend(), catalog=STOP_CATALOG) == 0
    query = "stronghold the by from"
    assert sb.content_terms(sb.query_terms(query)) == ["stronghold"]
    assert sb.content_terms(sb.query_terms('"by the road" zzz')) == ["by the road", "zzz"]
    capsys.readouterr()
    db = sb.open_ro(sb.Path(store_of(root)))
    rows, fell = sb.search(db, query)
    assert fell is True
    assert [r[0] for r in rows] == ["keep-primer-pdf"]
    assert cli(root, "search", query) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "no page holds every word; showing pages that hold any of them"
    assert len(lines) == 2 and "route-notes-md" not in lines[1]


WIDE_CATALOG = """
# Catalog

## Read this session (VERIFIED)

| File | What it is | Verdict | Note |
| --- | --- | --- | --- |
| `Torch Pages.pdf` | pages | VERIFIED | CC0 text |
| `Lamp Pages.pdf` | pages | VERIFIED | CC0 text |
| `Gate Primer.pdf` | primer | VERIFIED | CC0 text |
"""


def wide_library(root: Path) -> None:
    # Twenty-four short pages each holding one query word, one long page holding two. bm25 ranks
    # the short pages ahead, so a limit taken before the grouping loses the two-word page.
    root.mkdir(parents=True, exist_ok=True)
    (root / "Torch Pages.pdf").write_text("\f".join(["torch road marker"] * 12), encoding="utf-8")
    (root / "Lamp Pages.pdf").write_text("\f".join(["lamp road marker"] * 12), encoding="utf-8")
    filler = " ".join(["road marker post stone fence ditch wall gate stock pale"] * 12)
    (root / "Gate Primer.pdf").write_text(
        f"{filler} the torch burns and the lamp waits {filler}", encoding="utf-8")


def test_search_fallback_groups_before_the_limit(tmp_path, capsys):
    root = tmp_path / "lib"
    wide_library(root)
    assert ingest(root, FakeBackend(), catalog=WIDE_CATALOG) == 0
    capsys.readouterr()
    db = sb.open_ro(sb.Path(store_of(root)))
    rows, fell = sb.search(db, "torch lamp zeppelin", limit=3)
    assert fell is True
    assert len(rows) == 3
    assert rows[0][0] == "gate-primer-pdf"
    assert cli(root, "search", "torch lamp zeppelin", "--limit", "3") == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    assert lines[1].startswith("gate-primer-pdf  p.1  [copy]")


COMMA_CATALOG = """
# Catalog

## Read this session (VERIFIED)

| File | What it is | Verdict | Note |
| --- | --- | --- | --- |
| `Stronghold Primer.pdf` | primer | VERIFIED | CC0 text |
| `Short Pages.pdf` | pages | VERIFIED | CC0 text |
"""


def comma_library(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "Stronghold Primer.pdf").write_text("the stronghold, the lamp", encoding="utf-8")
    (root / "Short Pages.pdf").write_text("\f".join(["torch road marker"] * 6), encoding="utf-8")


def test_search_counts_a_term_followed_by_punctuation(tmp_path, capsys):
    root = tmp_path / "lib"
    comma_library(root)
    assert ingest(root, FakeBackend(), catalog=COMMA_CATALOG) == 0
    capsys.readouterr()
    assert sb.terms_hit(["stronghold"], "a strongholdless outpost") == 0
    page = page_file(root, "stronghold-primer-pdf", 1)
    assert sb.terms_hit(["stronghold", "lamp"], page) == 2
    db = sb.open_ro(sb.Path(store_of(root)))
    rows, fell = sb.search(db, "stronghold lamp torch")
    assert fell is True
    assert rows[0][0] == "stronghold-primer-pdf"


# --------------------------------------------------------------------------- topics


TOPIC_CATALOG = """
# Catalog

## Read this session (VERIFIED)

| File | What it is | Verdict | Note |
| --- | --- | --- | --- |
| `Copy Primer.md` | primer | VERIFIED | CC0 text |
| `Open Rules.html` | rules | VERIFIED | Creative Commons CC BY-SA, numbers only |
"""

TOPIC_OUTLINES = {"Ref Dungeons.pdf": [
    {"title": "Dungeon Levels", "level": 0, "page": 2},
    {"title": "Stronghold  Exits", "level": 1, "page": 3},
    {"title": "Unplaced", "level": 1, "page": None}]}


class OutlineBackend(FakeBackend):
    """FakeBackend whose PDF bookmarks come from TOPIC_OUTLINES by file name."""

    def outline(self, path: Path) -> list[dict]:
        return TOPIC_OUTLINES.get(path.name, [])


def topic_library(root: Path) -> None:
    # Every page body holds the word secret: a topic built from page text would show it.
    root.mkdir(parents=True, exist_ok=True)
    nl, ff, fence = chr(10), chr(12), chr(96) * 3
    (root / "Ref Dungeons.pdf").write_text(
        ff.join(["secret cover", "secret dungeon prose", "secret stronghold prose"]),
        encoding="utf-8")
    (root / "Copy Primer.md").write_text(nl.join([
        "# Building a Stronghold", "secret prose", fence, "# secret code comment", fence,
        "## Level Connections {#sec-lc}", "secret prose"]), encoding="utf-8")
    (root / "Open Rules.html").write_text(
        "<h2 class=x>Dungeon and <em>Exits</em></h2><p>secret prose</p>", encoding="utf-8")


@pytest.fixture
def topic_lib(tmp_path):
    root = tmp_path / "lib"
    topic_library(root)
    assert ingest(root, OutlineBackend(), catalog=TOPIC_CATALOG) == 0
    return root


def test_topics_lists_heading_words_and_never_page_text(topic_lib, capsys):
    capsys.readouterr()
    assert cli(topic_lib, "topics") == 0
    out = capsys.readouterr().out
    assert "secret" not in out, "A TOPIC CAME FROM PAGE TEXT: %r" % out
    lines = out.splitlines()
    assert lines[:4] == ["dungeon  docs=2  headings=2", "exits  docs=2  headings=2",
                         "level  docs=2  headings=2", "stronghold  docs=2  headings=2"], lines
    assert lines[-1] == "TOPICS topics=6 headings=5 docs=3", lines[-1]
    assert not any(line.startswith("and ") for line in lines), lines
    assert cli(topic_lib, "topics", "secret") == 1


def test_topics_lists_headings_by_class_with_the_reference_marker(topic_lib, capsys):
    capsys.readouterr()
    assert cli(topic_lib, "topics", "strongholds") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "copy-primer-md  p.1  [copy]  Building a Stronghold", lines
    want = f"{sb.MARKER}  ref-dungeons-pdf  p.3  [reference]  Stronghold Exits"
    assert lines[1] == want, "A REFERENCE TOPIC LINE LOST THE MARKER: %r" % lines[1]
    assert lines[2] == "TOPICS topic='strongholds' headings=2 docs=2", lines[2]
    assert cli(topic_lib, "topics", "dungeon", "exit") == 0
    first = capsys.readouterr().out.splitlines()[0]
    assert first == "open-rules-html  p.1  [facts]  Dungeon and Exits", first
    assert cli(topic_lib, "topics", "level", "--class", "reference") == 0
    ref = capsys.readouterr().out.splitlines()
    assert ref[0] == f"{sb.MARKER}  ref-dungeons-pdf  p.2  [reference]  Dungeon Levels", ref
    assert len(ref) == 2, ref
    assert cli(topic_lib, "topics", "zeppelin") == 1
    assert sb.main(["--store", str(topic_lib / "missing"), "topics"]) == 2


# --------------------------------------------------------------------------- cite


def read_log(root: Path) -> list[dict]:
    return [json.loads(x) for x in (store_of(root) / "provenance.ndjson").read_text(
        encoding="utf-8").splitlines()]


def test_cite_refuses_copy_from_facts_and_reference_docs(lib, capsys):
    before = len(read_log(lib))
    assert cli(lib, "cite", "--doc", "alpha-rules-pdf", "--page", "2", "--into", "game/x.json",
               "--use", "copy", "--note", "table") == 3
    assert cli(lib, "cite", "--doc", "sub-beta-pdf", "--page", "4", "--into", "game/x.json",
               "--use", "copy", "--note", "text") == 3
    assert cli(lib, "cite", "--doc", "sub-beta-pdf", "--page", "4", "--into", "game/x.json",
               "--use", "facts", "--note", "numbers") == 3
    assert "REFUSED" in capsys.readouterr().out
    assert len(read_log(lib)) == before


def test_cite_accepts_allowed_uses_and_logs_them(lib):
    assert cli(lib, "cite", "--doc", "gamma-1-pdf", "--page", "2", "--into", "game/rules.md",
               "--use", "copy", "--note", "morale paragraph") == 0
    assert cli(lib, "cite", "--doc", "alpha-rules-pdf", "--page", "2", "--into", "game/w.json",
               "--use", "facts", "--note", "expertise table values") == 0
    assert cli(lib, "cite", "--doc", "sub-beta-pdf", "--page", "4", "--into", "game/idea.md",
               "--use", "idea", "--note", "keyed-room layout as inspiration") == 0
    assert cli(lib, "cite", "--doc", "sub-beta-pdf", "--page", "4", "--into", "game/idea.md",
               "--use", "idea") == 3
    log = [e for e in read_log(lib) if e["event"] == "cite"]
    assert len(log) == 3
    copy_line = log[0]
    assert copy_line["doc_id"] == "gamma-1-pdf" and copy_line["page"] == 2
    assert copy_line["class"] == "copy" and copy_line["use"] == "copy"
    assert copy_line["target_path"] == "game/rules.md"
    assert copy_line["source_sha256"] == meta_of(lib, "gamma-1-pdf")["sha256"]
    assert copy_line["evidence"]["page"] == "2"
    assert log[2]["marker"] == sb.MARKER and log[2]["class"] == "reference"


def test_cite_respects_a_page_level_override(tmp_path):
    root = tmp_path / "lib"
    make_library(root)
    ov = {"overrides": [{"path": "Alpha Rules.pdf",
                         "ranges": [{"pages": [2, 2], "class": "reference"}]}]}
    assert ingest(root, FakeBackend(), overrides=ov) == 0
    assert cli(root, "cite", "--doc", "alpha-rules-pdf", "--page", "1", "--into", "g.json",
               "--use", "facts", "--note", "n") == 0
    assert cli(root, "cite", "--doc", "alpha-rules-pdf", "--page", "2", "--into", "g.json",
               "--use", "facts", "--note", "n") == 3


def test_status_reports_classes_and_provenance(lib, capsys):
    capsys.readouterr()
    assert cli(lib, "status") == 0
    out = capsys.readouterr().out
    assert "docs=4" in out
    assert "class copy: docs=1 pages=3" in out
    assert "class facts: docs=1 pages=2" in out
    assert "class reference: docs=2 pages=5" in out
    assert "'ingest': 1" in out


def test_index_has_docs_and_fts_tables(lib):
    db = sqlite3.connect(store_of(lib) / "library.sqlite")
    assert db.execute("SELECT COUNT(*) FROM docs").fetchone()[0] == 4
    assert db.execute("SELECT COUNT(*) FROM pages WHERE mode='raw'").fetchone()[0] == 2 + 3 + 4 + 1
    assert db.execute("SELECT COUNT(*) FROM pages WHERE mode='layout'").fetchone()[0] == 2 + 3 + 4
    # the index holds the verbatim text, without the marker line
    assert db.execute("SELECT COUNT(*) FROM pages WHERE text LIKE '%FORBIDDEN%'").fetchone()[0] == 0


# --------------------------------------------------------------------------- overrides merge


def test_find_override_merges_folder_pattern_and_file_entries():
    overrides = [
        {"path": "books/", "publisher": "PubA", "names": ["Alpha"]},
        {"path": "*_tome.pdf", "runtime_ok": True},
        {"path": "books/x_tome.pdf", "publisher": "PubB", "names": ["Beta"],
         "ranges": [{"pages": [1, 2], "class": "reference"}]},
    ]
    got = sb.find_override("books/x_tome.pdf", overrides)
    assert got["publisher"] == "PubB"
    assert got["runtime_ok"] is True
    assert got["names"] == ["Alpha", "Beta"]
    assert got["ranges"] == [{"pages": [1, 2], "class": "reference"}]
    assert sb.find_override("books/other.pdf", overrides) == {
        "publisher": "PubA", "names": ["Alpha"]}
    assert sb.find_override("elsewhere.pdf", overrides) is None


def test_publisher_is_recorded_from_a_folder_override(tmp_path):
    root = tmp_path / "lib"
    make_library(root)
    ov = {"overrides": [{"path": "sub/", "publisher": "PubSub"}]}
    assert ingest(root, FakeBackend(), overrides=ov) == 0
    assert meta_of(root, "sub-beta-pdf")["publisher"] == "PubSub"
    assert meta_of(root, "alpha-rules-pdf")["publisher"] is None
    # a publisher-only override is not a licence override
    assert meta_of(root, "sub-beta-pdf")["override"] is False
    assert meta_of(root, "sub-beta-pdf")["licence_history"][0]["basis"] == "catalog"


# --------------------------------------------------------------------------- runtime_ok


def test_runtime_ok_defaults_and_search_show_runtime_flag(lib, capsys):
    assert meta_of(lib, "gamma-1-pdf")["runtime_ok"] is True
    assert meta_of(lib, "alpha-rules-pdf")["runtime_ok"] is False
    assert meta_of(lib, "sub-beta-pdf")["runtime_ok"] is False
    capsys.readouterr()
    assert cli(lib, "search", "torchbearer", "--runtime") == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and out[0].startswith("gamma-1-pdf  p.2  [copy]")
    assert cli(lib, "search", "weapon expertise", "--runtime") == 1
    assert cli(lib, "show", "gamma", "2", "--runtime") == 0
    assert cli(lib, "show", "alpha", "--runtime") == 1
    assert cli(lib, "show", "alpha", "2", "--runtime") == 1


def test_runtime_override_allowed_for_facts_refused_for_reference(tmp_path, capsys):
    root = tmp_path / "lib"
    make_library(root)
    ov = {"overrides": [{"path": "Alpha Rules.pdf", "runtime_ok": True}]}
    assert ingest(root, FakeBackend(), overrides=ov) == 0
    assert meta_of(root, "alpha-rules-pdf")["runtime_ok"] is True
    assert cli(root, "search", "weapon expertise", "--runtime") == 0
    capsys.readouterr()
    bad = {"overrides": [{"path": "notes.md", "runtime_ok": True}]}
    assert ingest(root, FakeBackend(), "--force", overrides=bad) == 2
    assert "never runtime_ok" in capsys.readouterr().out


def test_runtime_flag_drops_reference_pages_inside_a_runtime_doc(tmp_path):
    root = tmp_path / "lib"
    make_library(root)
    ov = {"overrides": [{"path": "Alpha Rules.pdf", "runtime_ok": True,
                         "ranges": [{"pages": [2, 2], "class": "reference"}]}]}
    assert ingest(root, FakeBackend(), overrides=ov) == 0
    assert cli(root, "search", "weapon expertise", "--runtime") == 1
    assert cli(root, "search", "weapon expertise") == 0


# --------------------------------------------------------------------------- cite data and date


def test_cite_records_data_date_and_prints_a_source_tag(lib, capsys):
    import hashlib
    import re

    capsys.readouterr()
    assert cli(lib, "cite", "--doc", "gamma-1-pdf", "--page", "2", "--into", "game/morale.md",
               "--use", "copy", "--note", "morale") == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert re.fullmatch(r"source: gamma-1-pdf p2 \(cited \d{4}-\d\d-\d\d\)", out[-1])
    line = [e for e in read_log(lib) if e["event"] == "cite"][-1]
    page = (store_of(lib) / "docs" / "gamma-1-pdf" / "raw" / "0002.txt").read_text(
        encoding="utf-8")
    assert line["text_sha256"] == hashlib.sha256(page.encode("utf-8")).hexdigest()
    assert line["text_scope"] == "page"
    assert line["doc_id"] == "gamma-1-pdf" and line["page"] == 2
    assert line["target_path"] == "game/morale.md"
    assert line["cited_at"].endswith("+00:00") and line["cited_at_local"][:4] == line["cited_at"][:4]
    assert line["licence_read_at"] == meta_of(lib, "gamma-1-pdf")["licence_read_at"]
    assert out[-1].endswith(f"(cited {line['cited_at_local'][:10]})")


def test_cite_quote_must_occur_verbatim_and_sets_the_hash(lib):
    import hashlib

    assert cli(lib, "cite", "--doc", "gamma-1-pdf", "--page", "2", "--into", "g.md", "--use",
               "copy", "--quote", "torchbearer checks morale") == 0
    line = [e for e in read_log(lib) if e["event"] == "cite"][-1]
    assert line["text_scope"] == "quote"
    assert line["text_sha256"] == hashlib.sha256(b"torchbearer checks morale").hexdigest()
    assert cli(lib, "cite", "--doc", "gamma-1-pdf", "--page", "2", "--into", "g.md", "--use",
               "copy", "--quote", "text that is not on the page") == 3


def test_cite_of_a_reference_page_hashes_the_text_without_the_marker(lib):
    import hashlib

    assert cli(lib, "cite", "--doc", "sub-beta-pdf", "--page", "4", "--into", "g.md", "--use",
               "idea", "--note", "layout") == 0
    line = [e for e in read_log(lib) if e["event"] == "cite"][-1]
    assert line["text_sha256"] == hashlib.sha256(b"only the last page has text").hexdigest()


# --------------------------------------------------------------------------- licence history


def test_licence_history_is_dated_appended_and_never_overwritten(tmp_path, capsys):
    root = tmp_path / "lib"
    make_library(root)
    assert ingest(root, FakeBackend()) == 0
    first = meta_of(root, "gamma-1-pdf")["licence_history"]
    assert len(first) == 1
    rec = first[0]
    assert rec["evidence"]["text"].startswith("All text in this primer")
    assert rec["evidence"]["page"] == "2"
    assert rec["source_sha256"] == meta_of(root, "gamma-1-pdf")["sha256"]
    assert rec["read_at"] == meta_of(root, "gamma-1-pdf")["licence_read_at"]
    # unchanged re-ingest: no new record
    assert ingest(root, FakeBackend()) == 0
    assert len(meta_of(root, "gamma-1-pdf")["licence_history"]) == 1
    # a changed override evidence: a second record, the first untouched
    ov = {"overrides": [{"path": "Gamma_(1).pdf",
                         "evidence": {"text": "Re-read: public domain.", "page": 3}}]}
    assert ingest(root, FakeBackend(), overrides=ov) == 0
    hist = meta_of(root, "gamma-1-pdf")["licence_history"]
    assert len(hist) == 2 and hist[0] == rec
    assert hist[1]["evidence"]["page"] == 3 and hist[1]["basis"] == "override"
    # --force is a re-read: a third record although nothing changed
    assert ingest(root, FakeBackend(), "--force", overrides=ov) == 0
    assert len(meta_of(root, "gamma-1-pdf")["licence_history"]) == 3
    events = [e for e in read_log(root) if e["event"] == "licence-read"
              and e["doc_id"] == "gamma-1-pdf"]
    assert len(events) == 3
    capsys.readouterr()
    assert cli(root, "show", "gamma") == 0
    shown = [x for x in capsys.readouterr().out.splitlines() if "licence read" in x]
    assert len(shown) == 3 and "page=2" in shown[0] and "page=3" in shown[1]


def test_licence_history_keeps_the_override_read_date(tmp_path):
    root = tmp_path / "lib"
    make_library(root)
    ov = {"overrides": [{"path": "Alpha Rules.pdf", "licence_read_at": "2026-10-29"}]}
    assert ingest(root, FakeBackend(), overrides=ov) == 0
    assert meta_of(root, "alpha-rules-pdf")["licence_read_at"] == "2026-10-29"
    ov["overrides"][0]["licence_read_at"] = "2026-11-02"
    assert ingest(root, FakeBackend(), overrides=ov) == 0
    hist = meta_of(root, "alpha-rules-pdf")["licence_history"]
    assert [h["read_at"] for h in hist] == ["2026-10-29", "2026-11-02"]


# --------------------------------------------------------------------------- names and lint


NAMES_CATALOG = """\
# Names fixture

## Read (VERIFIED)

| File | What it is | Verdict | Note |
| --- | --- | --- | --- |
| `open_doc.pdf` | an open primer | VERIFIED | Public domain |
"""

REF_A = (
    "Dangerous beasts roam here. We met a Beholder near the gate. The Beholder was calm; "
    "a Beholder sleeps. A Goblin ran by. Another Goblin hid, and a Goblin fled. Later a Shadow "
    "Weaver came; the Shadow Weaver left.\f"
)
REF_B = ("The Shadow Weaver haunts ruins. Beware the Shadow Weaver; a Shadow Weaver never "
         "rests.\f")
OPEN_DOC = "The goblin is weak and a goblin is dull. Every goblin dies.\f"


def make_names_library(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "ref_a.pdf").write_text(REF_A, encoding="utf-8")
    (root / "ref_b.pdf").write_text(REF_B, encoding="utf-8")
    (root / "open_doc.pdf").write_text(OPEN_DOC, encoding="utf-8")


NAMES_OVERRIDES = {"overrides": [
    {"path": "ref_a.pdf", "publisher": "PubA", "names": ["Beholder", "Goblin"]},
    {"path": "ref_b.pdf", "publisher": "PubB"},
    {"path": "open_doc.pdf", "publisher": "PubC"},
]}


@pytest.fixture
def names_lib(tmp_path):
    root = tmp_path / "nlib"
    make_names_library(root)
    assert ingest(root, FakeBackend(), overrides=NAMES_OVERRIDES, catalog=NAMES_CATALOG) == 0
    assert cli(root, "names") == 0
    return root


def names_of(root: Path) -> dict[str, dict]:
    rows = [json.loads(x) for x in (store_of(root) / "names.ndjson").read_text(
        encoding="utf-8").splitlines()]
    return {r["key"]: r for r in rows}


def test_scan_candidates_finds_multi_word_runs_only():
    multi = sb.scan_candidates(REF_A)
    assert multi == {"Shadow Weaver": 2}
    assert sb.scan_candidates("We fled the Lord of the Rings Tower. The Hit Points rule.") == {
        "Lord of the Rings Tower": 1, "Hit Points": 1}
    assert sb.scan_candidates("Alone. Beware.") == {}


def test_names_banned_contested_and_open(names_lib):
    names = names_of(names_lib)
    beholder = names["beholder"]
    assert beholder["status"] == "banned"
    assert beholder["reference_publishers"] == ["PubA"]
    assert beholder["doc_ids"] == ["ref-a-pdf"]
    shadow = names["shadow weaver"]
    assert shadow["status"] == "contested"
    assert shadow["reference_publishers"] == ["PubA", "PubB"]
    assert shadow["doc_ids"] == ["ref-a-pdf", "ref-b-pdf"]
    goblin = names["goblin"]
    assert goblin["status"] == "open"
    assert goblin["open_doc_ids"] == ["open-doc-pdf"]
    assert goblin["publishers"] == ["PubA", "PubC"]
    for row in names.values():
        assert row["computed_at"].endswith("+00:00")
    assert meta_of(names_lib, "open-doc-pdf")["use_class"] == sb.COPY


def test_names_unknown_publisher_counts_as_one_publisher(tmp_path):
    root = tmp_path / "nlib"
    make_names_library(root)
    assert ingest(root, FakeBackend(), catalog=NAMES_CATALOG) == 0
    assert cli(root, "names") == 0
    assert names_of(root)["shadow weaver"]["status"] == "banned"
    assert names_of(root)["shadow weaver"]["reference_publishers"] == ["(unknown)"]


def test_names_seed_list_adds_a_curated_name(tmp_path, capsys):
    root = tmp_path / "nlib"
    make_names_library(root)
    ov = {"overrides": [*NAMES_OVERRIDES["overrides"],
                        {"path": "ref_a.pdf", "names": ["Dangerous", "Unfound Name"]}]}
    assert ingest(root, FakeBackend(), overrides=ov, catalog=NAMES_CATALOG) == 0
    capsys.readouterr()
    assert cli(root, "names") == 0
    out = capsys.readouterr().out
    assert "seed name found in no document: Unfound Name" in out
    dangerous = names_of(root)["dangerous"]
    assert dangerous["origin"] == "seed" and dangerous["status"] == "banned"


def test_lint_exit_codes_and_output(names_lib, capsys, tmp_path):
    tree = tmp_path / "game"
    (tree / "data").mkdir(parents=True)
    (tree / "data" / "monsters.yaml").write_text(
        "monsters:\n  - id: m1\n    name: Beholder\n  - id: m2\n    name: goblin\n",
        encoding="utf-8")
    (tree / "notes.md").write_text("A Shadow Weaver lurks.\n", encoding="utf-8")
    (tree / "skip.bin").write_text("Beholder", encoding="utf-8")
    capsys.readouterr()
    assert cli(names_lib, "lint", str(tree)) == 1
    out = capsys.readouterr().out.splitlines()
    assert "data/monsters.yaml:3:Beholder" in out
    assert not any("Shadow Weaver" in x for x in out), "an auto-found name is not on the kept list"
    assert not any("goblin" in x.lower() for x in out[:-1])
    assert not any("skip.bin" in x for x in out)
    assert out[-1].startswith("LINT files=2 banned_hits=1 contested_hits=0 review_hits=0")
    assert cli(names_lib, "lint", str(tree), "--candidates") == 1
    out = capsys.readouterr().out.splitlines()
    assert "REVIEW notes.md:1:Shadow Weaver (auto-found, contested)" in out
    assert out[-1].startswith("LINT files=2 banned_hits=1 contested_hits=0 review_hits=1")
    (tree / "data" / "monsters.yaml").write_text("name: goblin\n", encoding="utf-8")
    assert cli(names_lib, "lint", str(tree)) == 0
    assert "banned_hits=0" in capsys.readouterr().out


def test_lint_an_auto_found_banned_name_is_review_only(tmp_path, capsys):
    root = tmp_path / "nlib"
    make_names_library(root)
    assert ingest(root, FakeBackend(), catalog=NAMES_CATALOG) == 0
    assert cli(root, "names") == 0
    assert names_of(root)["shadow weaver"]["status"] == "banned"
    assert names_of(root)["shadow weaver"]["origin"] != "seed"
    tree = tmp_path / "game"
    tree.mkdir()
    (tree / "notes.md").write_text("A Shadow Weaver lurks.\n", encoding="utf-8")
    capsys.readouterr()
    assert cli(root, "lint", str(tree)) == 0
    assert "Shadow Weaver" not in capsys.readouterr().out
    assert cli(root, "lint", str(tree), "--candidates") == 0
    out = capsys.readouterr().out
    assert "REVIEW notes.md:1:Shadow Weaver (auto-found, banned)" in out


def ruled_lib(tmp_path, rulings: list[dict]) -> Path:
    root = tmp_path / "nlib"
    make_names_library(root)
    ov = {**NAMES_OVERRIDES, "rulings": rulings}
    assert ingest(root, FakeBackend(), overrides=ov, catalog=NAMES_CATALOG) == 0
    return root


ALLOW_BEHOLDER = {"name": "Beholder", "ruling": "allowed", "by": "owner",
                  "at": "2026-10-29T10:43-06:00", "note": "until told to stop"}


def lint_tree_fixture(tmp_path: Path, text: str) -> Path:
    tree = tmp_path / "game"
    tree.mkdir()
    (tree / "monsters.yaml").write_text(text, encoding="utf-8")
    return tree


def test_ruling_is_written_on_the_row_and_the_status_stays_computed(tmp_path):
    root = ruled_lib(tmp_path, [ALLOW_BEHOLDER])
    assert cli(root, "names") == 0
    names = names_of(root)
    row = names["beholder"]
    assert row["status"] == "banned"
    assert (row["ruling"], row["ruled_by"], row["ruled_at"], row["ruling_note"]) == (
        "allowed", "owner", "2026-10-29T10:43-06:00", "until told to stop")
    assert names["goblin"]["ruling"] is None and names["goblin"]["ruled_by"] is None


def test_lint_skips_an_allowed_name_and_counts_its_hits(tmp_path, capsys):
    root = ruled_lib(tmp_path, [ALLOW_BEHOLDER])
    assert cli(root, "names") == 0
    tree = lint_tree_fixture(tmp_path, "- name: Beholder\n- name: Beholder\n- name: goblin\n")
    capsys.readouterr()
    assert cli(root, "lint", str(tree), "--overrides", str(root.parent / "overrides.json")) == 0
    out = capsys.readouterr().out.splitlines()
    assert not any("Beholder" in x for x in out[:-1])
    assert out[-1].startswith("LINT files=1 banned_hits=0 contested_hits=0 review_hits=0 "
                              "ruled_allowed_hits=2 ")
    # without the ruling the same tree is a banned hit
    root2 = ruled_lib(tmp_path / "b", [])
    assert cli(root2, "names") == 0
    assert cli(root2, "lint", str(tree)) == 1
    assert "ruled_allowed_hits=0" in capsys.readouterr().out


def test_lint_a_banned_ruling_wins_over_the_computed_status(tmp_path, capsys):
    unseen = {"name": "Lich King", "ruling": "banned", "by": "owner", "at": "2026-10-29"}
    goblin = {"name": "Goblin", "ruling": "banned", "by": "owner", "at": "2026-10-29"}
    root = ruled_lib(tmp_path, [goblin, unseen])
    assert cli(root, "names") == 0
    names = names_of(root)
    assert names["goblin"]["status"] == "open" and names["goblin"]["ruling"] == "banned"
    assert names["lich king"]["status"] == "unseen" and names["lich king"]["origin"] == "ruling"
    tree = lint_tree_fixture(tmp_path, "- name: goblin\n- name: Lich King\n- name: Orc\n")
    capsys.readouterr()
    assert cli(root, "lint", str(tree), "--overrides", str(root.parent / "overrides.json")) == 1
    out = capsys.readouterr().out.splitlines()
    assert "monsters.yaml:1:Goblin" in out and "monsters.yaml:2:Lich King" in out
    assert out[-1].startswith("LINT files=1 banned_hits=2 ")


def test_rulings_are_validated_and_stale_rulings_warn(tmp_path, capsys):
    bad = ruled_lib(tmp_path / "bad", [{"name": "Beholder", "ruling": "maybe"}])
    assert cli(bad, "names") == 2
    assert "not in ('allowed', 'banned')" in capsys.readouterr().out
    root = ruled_lib(tmp_path / "ok", [])
    assert cli(root, "names") == 0
    tree = lint_tree_fixture(tmp_path / "ok", "- name: goblin\n")
    # a ruling added to the file after `names` ran is reported, not silently ignored
    (root.parent / "overrides.json").write_text(json.dumps(
        {**NAMES_OVERRIDES, "rulings": [ALLOW_BEHOLDER]}), encoding="utf-8")
    capsys.readouterr()
    assert cli(root, "lint", str(tree), "--overrides", str(root.parent / "overrides.json")) == 0
    assert "WARN the rulings in the overrides file differ" in capsys.readouterr().out


def test_lint_without_a_names_list_is_a_setup_failure(lib, tmp_path):
    assert cli(lib, "lint", str(tmp_path)) == 2


# --------------------------------------------------------------------------- assets


def asset_add(root: Path, *argv: str) -> int:
    return cli(root, "asset", "add", *argv)


def test_asset_add_records_without_copying_and_counts_by_class(lib, capsys, tmp_path):
    art = tmp_path / "art" / "orc.png"
    art.parent.mkdir()
    art.write_bytes(b"\x89PNG orc")
    assert asset_add(lib, "--path", str(art), "--source-url", "https://example.com/orc",
                     "--licence", "CC BY 4.0", "--use-class", "copy", "--publisher",
                     "Artist X", "--runtime-ok") == 0
    gen = tmp_path / "art" / "gen.png"
    assert asset_add(lib, "--path", str(gen), "--source-url", "generated by model Y",
                     "--licence", "generated, no licence", "--use-class", "ai_fenced") == 0
    ref = tmp_path / "art" / "ref.ttf"
    assert asset_add(lib, "--path", str(ref), "--source-url", "https://example.com/f",
                     "--licence", "all rights reserved", "--use-class", "reference") == 0
    slug = next(p.name for p in (store_of(lib) / "docs").iterdir()
                if p.name.startswith("asset-orc"))
    assert sorted(x.name for x in (store_of(lib) / "docs" / slug).iterdir()) == ["meta.json"]
    meta = meta_of(lib, slug)
    assert meta["kind"] == "asset" and meta["asset_type"] == "image"
    assert meta["sha256"] and meta["runtime_ok"] is True and meta["publisher"] == "Artist X"
    assert meta["licence_history"][0]["licence"] == "CC BY 4.0"
    gen_meta = meta_of(lib, next(p.name for p in (store_of(lib) / "docs").iterdir()
                                 if p.name.startswith("asset-gen")))
    assert gen_meta["use_class"] == "ai_fenced" and gen_meta["runtime_ok"] is False
    assert "free builds only" in gen_meta["fence"] and gen_meta["marker"] is None
    ref_meta = meta_of(lib, next(p.name for p in (store_of(lib) / "docs").iterdir()
                                 if p.name.startswith("asset-ref")))
    assert ref_meta["asset_type"] == "font" and ref_meta["marker"] == sb.MARKER
    capsys.readouterr()
    assert cli(lib, "status") == 0
    out = capsys.readouterr().out
    assert "asset class copy: assets=1" in out
    assert "asset class ai_fenced: assets=1" in out
    assert "asset class reference: assets=1" in out
    assert "asset class facts: assets=0" in out
    assert "docs=4 " in out  # assets are not counted as documents
    events = [e["event"] for e in read_log(lib)]
    assert events.count("asset-add") == 3


def test_asset_add_refuses_a_class_the_licence_does_not_support(lib, tmp_path):
    p = str(tmp_path / "a.png")
    base = ["--path", p, "--source-url", "https://example.com/a"]
    assert asset_add(lib, *base, "--licence", "CC BY-SA 4.0", "--use-class", "copy") == 3
    assert asset_add(lib, *base, "--licence", "CC BY-NC 4.0", "--use-class", "copy") == 3
    assert asset_add(lib, *base, "--licence", "all rights reserved", "--use-class", "facts") == 3
    assert asset_add(lib, *base, "--licence", "CC BY-SA 4.0", "--use-class", "facts") == 0
    assert asset_add(lib, *base, "--licence", "x", "--use-class", "reference",
                     "--runtime-ok") == 3
    assert asset_add(lib, "--path", str(tmp_path / "a.xyz"), "--source-url", "u",
                     "--licence", "CC0", "--use-class", "copy") == 3


def test_asset_readd_appends_a_licence_record(lib, tmp_path):
    base = ["--path", str(tmp_path / "a.ogg"), "--source-url", "https://example.com/a",
            "--licence", "CC0", "--use-class", "copy"]
    assert asset_add(lib, *base) == 0
    assert asset_add(lib, *base, "--evidence-text", "Dedicated to the public domain via CC0",
                     "--evidence-page", "site footer") == 0
    slug = next(p.name for p in (store_of(lib) / "docs").iterdir() if p.name.startswith("asset-a"))
    hist = meta_of(lib, slug)["licence_history"]
    assert len(hist) == 2 and hist[0]["evidence"] is None
    assert hist[1]["evidence"]["page"] == "site footer" and hist[1]["verdict"] == "VERIFIED"
    assert meta_of(lib, slug)["asset_type"] == "audio"


def test_assets_survive_a_reingest_and_do_not_count_as_documents(tmp_path):
    root = tmp_path / "lib"
    make_library(root)
    assert ingest(root, FakeBackend()) == 0
    assert asset_add(root, "--path", str(tmp_path / "a.png"), "--source-url", "u",
                     "--licence", "CC0", "--use-class", "copy") == 0
    assert ingest(root, FakeBackend(), "--force") == 0
    db = sqlite3.connect(store_of(root) / "library.sqlite")
    assert db.execute("SELECT COUNT(*) FROM docs WHERE kind = 'asset'").fetchone()[0] == 1
    manifest = json.loads((store_of(root) / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["totals"]["docs"] == 4

#!/usr/bin/env python3
"""The spellbook: a licence-aware, searchable, citable extraction of game sources.

One CLI, subcommands:

  ingest <path>   extract a file, a folder, or a local git checkout into the store (local paths
                  only: a download needs the owner's approval per file, so a URL is never fetched)
  search <query>  full-text search over every extracted page (--runtime, --class)
  topics [words]  the topic index from PDF bookmarks and markdown/html headings, or the
                  headings that hold every word (never page text)
  show <doc> [n]  print a document's record and licence history, or page n of it
  cite            record that material from a page went into a product file (provenance log);
                  prints a one-line source tag
  names           build names.ndjson: banned / contested / open names, with their sources
  lint <path>     scan a tree for banned names (file:line:name, exit 1); contested warn
  asset add       record an image/audio/font/model in the same ledger (records only)
  status          what the store holds, by class, and what the provenance log holds

Store (default $SPELLBOOK_STORE, else ~/.spellbook/store; set with --store). The store stays out of
git: most sources are copyrighted purchases. Layout:
  docs/<slug>/meta.json            the document record
  docs/<slug>/raw/0001.txt         one file per page, reading order
  docs/<slug>/layout/0001.txt      one file per page, pdftotext -layout (PDF only)
  docs/<slug>/outline.json         PDF bookmarks (title, level, page), when present
  library.sqlite                   docs table and an FTS5 table pages(doc, page, mode, cls, text)
  manifest.json                    every file seen, extracted or only listed, per ingested source
  provenance.ndjson                append-only: ingest, licence-read, cite, asset-add lines
  names.ndjson                     the kept names list (rewritten by `names`)

Verbatim rule: page text is extracted, never summarised, trimmed or re-wrapped. Line endings are
normalised to LF by pdftotext (-eol unix). A page of a reference-class document carries the
MARKER as the first line of its page file; the line below the marker is the verbatim text.

Use classes, per page, from the licence verdict (see LICENCE_CLASS, classify, overrides.json):
  copy       public domain, CC0, CC BY with credit: text may be copied, credit line recorded
  facts      CC BY-SA, OGL Open Game Content: numbers and mechanics may be transcribed, prose not
             copied into product files
  reference  everything else, including every UNVERIFIED document: ideas, trends and influence
             only. The marker applies.

Names rule (`names`): open = appears in any copy- or facts-class page, not banned; contested =
appears only in reference pages of 2 or more distinct publishers, not banned, listed for a
human ruling; banned = appears only in one publisher's reference pages.

Runtime separation: every document carries runtime_ok, default true for copy and false for
facts and reference; an override may set it, but never true for a reference document.
Assets (kind asset) take the same classes plus ai_fenced (generated art, free builds only).

Exit codes: 0 ok; 1 search found nothing, lint found a banned name, or a document failed to
ingest; 2 setup or usage failure; 3 cite or asset add refused.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import fnmatch
from functools import cmp_to_key
import hashlib
import json
import logging
import os
import random
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import spellbook_blocks as bl  # noqa: E402
import spellbook_gen as gen  # noqa: E402
import spellbook_tables as tb  # noqa: E402

TOOL_VERSION = "0.3.0"
SCHEMA = 3
DEFAULT_STORE = os.environ.get("SPELLBOOK_STORE") or str(Path.home() / ".spellbook" / "store")
CATALOG_PATH = os.environ.get("SPELLBOOK_CATALOG_PATH", "catalog.md")
#: Root of the studio repositories a `studio` selector reads.
DEFAULT_STUDIO_ROOT = os.environ.get("SPELLBOOK_STUDIO_ROOT") or str(
    Path.home() / "git" / "gaming")
DEFAULT_OVERRIDES = Path(__file__).resolve().parent / "overrides.json"
SKIP_DIRS = {"_extracted", ".git"}
TEXT_EXT = {".md", ".qmd", ".txt", ".html", ".htm"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".xcf", ".svg"}
ZIP_EXT = {".zip"}
PDF_TIMEOUT_S = 1800
LICENCE_FILE_RE = re.compile(r"^(licen[cs]e|copying|ogl|cc[-_ ]?by|notice)", re.IGNORECASE)
# A page with fewer non-whitespace characters than this is "sparse": a scanned page carries only
# a page number or a stray glyph. Most pages empty or most pages sparse sets needs_ocr.
SPARSE_CHARS = 100
# The bm25 difference that still counts as an equal match, so class order can break the tie.
_CLASS_TIE_BM25 = 0.05
# Words a query is about rather than asks for. Dropped from the any-word query; a quoted
# phrase is never dropped.
_STOP_WORDS = frozenset({
    "a", "an", "the",
    "about", "after", "at", "before", "between", "by", "from", "in", "into", "of", "on",
    "to", "under", "with",
    "am", "are", "be", "can", "could", "do", "has", "have", "is", "may", "must", "should",
    "was", "were", "will", "would",
    "how", "what", "when", "where", "which", "who", "why",
    "he", "her", "him", "i", "it", "me", "she", "that", "this", "they", "we", "you",
})

MARKER = "FOR REFERENCE ONLY! FORBIDDEN ILLEGAL"
COPY = "copy"
FACTS = "facts"
REFERENCE = "reference"
CLASSES = (COPY, FACTS, REFERENCE)
RESTRICTIVENESS = {COPY: 0, FACTS: 1, REFERENCE: 2}
CITE_USES = ("copy", "facts", "idea")
# Generated art: free builds only, replaced or disclosed before any paid build. Assets only.
AI_FENCED = "ai_fenced"
ASSET_CLASSES = (*CLASSES, AI_FENCED)
ASSET_TYPES = {
    "image": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".tif", ".tiff", ".xcf"},
    "audio": {".wav", ".ogg", ".mp3", ".flac", ".opus", ".m4a"},
    "font": {".ttf", ".otf", ".woff", ".woff2"},
    "model": {".glb", ".gltf", ".fbx", ".obj", ".blend", ".stl"},
}
UNKNOWN_PUBLISHER = "(unknown)"
NAME_STATUSES = ("open", "contested", "banned")
LINT_EXT = (".yaml", ".yml", ".json", ".gd", ".md", ".txt", ".tres", ".tscn", ".cfg", ".csv",
            ".toml", ".rpy")
LINT_SKIP_DIRS = {".git", "_extracted", "node_modules", "__pycache__", ".venv"}
LINT_MAX_BYTES = 5_000_000

# Licence token -> use class. A document with several tokens takes the most restrictive class.
LICENCE_CLASS = {
    "public-domain": COPY,
    "cc0": COPY,
    "cc-by": COPY,
    "cc-by-sa": FACTS,
    "ogl": FACTS,
    "cc-by-nc": REFERENCE,
}

# Licence detection over a catalog note: (token, pattern), searched case-insensitively.
LICENCE_PATTERNS = [
    ("cc-by-nc", r"CC[ -]BY[ -]NC|NonCommercial"),
    ("cc-by-sa", r"CC[ -]BY[ -]SA|ShareAlike"),
    ("cc-by", r"CC[ -]BY(?![ -]?(?:NC|SA))"),
    ("cc0", r"\bCC0\b"),
    ("public-domain", r"public domain"),
    ("ogl", r"\bOGL\b|Open Game Licen[cs]e"),
]

# A note carrying one of these is reference whatever else it names (a note saying "not CC0"
# names CC0).
NEGATIVE_CUES = re.compile(
    r"\bnot\s+CC0|desk reference|reference only|no open-content|never a copy source"
    r"|not a rules source",
    re.IGNORECASE,
)

VERDICT_RE = re.compile(r"\b(UNVERIFIED|VERIFIED|INFERRED)\b")


# --------------------------------------------------------------------------- pure helpers


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def studio_clock() -> datetime:
    """The local time a cite records its date in: this machine's local time zone."""
    return datetime.now().astimezone()


def split_pages(text: str) -> list[str]:
    """Split pdftotext output on form feed. The final form feed ends the last page and does not
    open an empty one."""
    if not text:
        return []
    pages = text.split("\f")
    if pages and pages[-1] == "":
        pages.pop()
    return pages


def clean_note(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("**", "").replace("`", "")).strip()


def query_terms(query: str) -> list[str]:
    """The words a search query is built from: a quoted phrase stays one term, and every
    quote character is dropped."""
    terms = []
    current = []
    for ch in query.split():
        if ch.startswith('"') and not ch.endswith('"') and len(ch) > 1:
            current.append(ch[1:])
        elif ch.endswith('"') and not ch.startswith('"'):
            current.append(ch[:-1])
            terms.append(" ".join(current))
            current = []
        elif current:
            current.append(ch)
        else:
            terms.append(ch.replace('"', ""))
    if current:
        terms.append(" ".join(current))
    return [t for t in terms if t]


def terms_hit(terms: list[str], text: str) -> int:
    """How many query terms appear in the page text: a quoted phrase verbatim, a plain word as a
    whole word ignoring case and surrounding punctuation."""
    lowered = text.lower()
    hits = 0
    for term in terms:
        if " " in term:
            if term.lower() in lowered:
                hits += 1
        elif re.search(f"(?<![0-9A-Za-z]){re.escape(term.lower())}(?![0-9A-Za-z])", lowered):
            hits += 1
    return hits


def content_terms(terms: list[str]) -> list[str]:
    """The terms worth searching for: a quoted phrase always stays; a bare stop word and a bare
    term shorter than three characters are dropped."""
    return [t for t in terms
            if " " in t or (t.lower() not in _STOP_WORDS and len(t) > 2)]


def detect_licences(note: str) -> list[str]:
    note = clean_note(note)
    return [tok for tok, pat in LICENCE_PATTERNS if re.search(pat, note, re.IGNORECASE)]


def classify(verdict: str, note: str) -> tuple[str, list[str]]:
    """Return (use class, licence tokens). Only a catalog verdict of VERIFIED or INFERRED with a
    licence named in the note can leave reference."""
    if verdict not in ("VERIFIED", "INFERRED"):
        return REFERENCE, []
    if NEGATIVE_CUES.search(clean_note(note)):
        return REFERENCE, []
    licences = detect_licences(note)
    if not licences:
        return REFERENCE, []
    classes = [LICENCE_CLASS[t] for t in licences]
    return max(classes, key=lambda c: RESTRICTIVENESS[c]), licences


def catalog_evidence(note: str) -> dict | None:
    """The longest quoted sentence in a catalog note, with the pages it names, else None."""
    quotes = re.findall(r'"([^"]{20,})"', clean_note(note))
    if not quotes:
        return None
    m = re.search(r"pages? (\d+(?:-\d+)?)", clean_note(note))
    return {"source": "catalog", "text": max(quotes, key=len), "page": m.group(1) if m else None}


def file_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext in TEXT_EXT:
        return "text"
    if ext in IMAGE_EXT:
        return "image"
    if ext in ZIP_EXT:
        return "zip"
    return "other"


def slug_base(relpath: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", relpath.lower()).strip("-")
    return base[:70].strip("-") or "doc"


def assign_slugs(relpaths: list[str]) -> dict[str, str]:
    """Readable, deterministic slugs; a collision or truncation adds an 8-hex path hash to every
    member of the colliding group."""
    groups: dict[str, list[str]] = {}
    for rel in relpaths:
        groups.setdefault(slug_base(rel), []).append(rel)
    out = {}
    for base, members in groups.items():
        for rel in members:
            truncated = len(re.sub(r"[^a-z0-9]+", "-", rel.lower()).strip("-")) > 70
            if len(members) > 1 or truncated:
                out[rel] = f"{base}-{hashlib.sha1(rel.encode('utf-8')).hexdigest()[:8]}"
            else:
                out[rel] = base
    return out


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def decode_text(data: bytes) -> tuple[str, str]:
    for enc in ("utf-8", "cp1252"):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1"), "latin-1"


def chars_summary(pages: list[str]) -> dict:
    counts = [len(p) for p in pages]
    if not counts:
        return {"total": 0, "min": 0, "median": 0, "max": 0, "mean": 0}
    return {
        "total": sum(counts),
        "min": min(counts),
        "median": int(statistics.median(counts)),
        "max": max(counts),
        "mean": int(sum(counts) / len(counts)),
    }


def marker_for(cls: str) -> str | None:
    return MARKER if cls == REFERENCE else None


def page_text_out(text: str, cls: str) -> str:
    """The page file content: the marker line first on a reference page, else the verbatim text."""
    return f"{MARKER}\n{text}" if cls == REFERENCE else text


def path_matches(relpath: str, token: str) -> bool:
    """A relative path matches a path token when it equals it or ends with it at a path-component
    boundary, case-insensitively. A token ending in "/" names a folder (a prefix at a component
    boundary); a token with "*" is an fnmatch pattern on the base name (or on the whole path
    when the token holds a "/")."""
    rel = relpath.replace("\\", "/").lower()
    tok = token.replace("\\", "/").lower()
    if tok.endswith("/"):
        return rel.startswith(tok) or ("/" + tok) in ("/" + rel)
    if "*" in tok:
        return fnmatch.fnmatch(rel if "/" in tok else rel.rsplit("/", 1)[-1], tok)
    return rel == tok or rel.endswith("/" + tok)


# --------------------------------------------------------------------------- catalog


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _file_tokens(cell: str) -> list[str]:
    """Backticked file or folder names in a catalog cell. A bare extension (`.xcf`) borrows the
    stem of the previous token."""
    out: list[str] = []
    for tok in re.findall(r"`([^`]+)`", cell):
        tok = tok.strip()
        if re.fullmatch(r"\.\w+", tok) and out:
            tok = os.path.splitext(out[-1])[0] + tok
        if tok.endswith(("\\", "/")) or re.search(r"\.\w{2,5}$", tok):
            out.append(tok)
    return out


def parse_catalog(text: str) -> list[dict]:
    """Parse the catalog markdown into entries {token, verdict, note, section}.

    Tables: the file cell is the first column; the verdict comes from a "Verdict" column when
    present, else from the section heading; the note is the remaining columns. Bullets: every
    backticked file name in the bullet; verdict from the section heading, else UNVERIFIED; the
    note is the bullet text. Verdict words are matched whole, so UNVERIFIED is not read as
    VERIFIED."""
    entries: list[dict] = []
    section = ""
    section_verdict = None
    header: list[str] | None = None
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if stripped.startswith("#"):
            section = stripped.lstrip("#").strip()
            m = VERDICT_RE.search(section)
            section_verdict = m.group(1) if m else None
            header = None
            i += 1
            continue
        if stripped.startswith("|"):
            cells = _cells(stripped)
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cells):
                i += 1
                continue
            if header is None:
                header = [c.lower() for c in cells]
                i += 1
                continue
            vcol = next((k for k, h in enumerate(header) if "verdict" in h), None)
            verdict = None
            if vcol is not None and vcol < len(cells):
                m = VERDICT_RE.search(cells[vcol])
                verdict = m.group(1) if m else None
            if verdict is None:
                verdict = section_verdict
            note = clean_note(" | ".join(cells[1:]))
            for tok in _file_tokens(cells[0]):
                entries.append(
                    {"token": tok, "verdict": verdict or "UNVERIFIED", "note": note,
                     "section": section}
                )
            i += 1
            continue
        header = None
        if stripped.startswith("- "):
            block = [stripped[2:]]
            j = i + 1
            while j < len(lines) and lines[j].strip() and not lines[j].strip().startswith(
                ("- ", "|", "#")
            ):
                block.append(lines[j].strip())
                j += 1
            joined = " ".join(block)
            for tok in _file_tokens(joined):
                entries.append(
                    {"token": tok, "verdict": section_verdict or "UNVERIFIED",
                     "note": clean_note(joined), "section": section}
                )
            i = j
            continue
        i += 1
    return entries


def match_catalog(relpath: str, entries: list[dict]) -> dict | None:
    """Match a library-relative path to a catalog entry by file name. Precedence: a path or file
    name entry, then a "..." suffix entry, then the longest folder entry."""
    rel = relpath.replace("\\", "/").lower()
    base = rel.rsplit("/", 1)[-1]
    best_folder = None
    suffix_hit = None
    for e in entries:
        tok = e["token"].replace("\\", "/").lower()
        if tok.endswith("/"):
            if (rel.startswith(tok) or f"/{tok}" in f"/{rel}") and (
                best_folder is None or len(tok) > len(best_folder["token"])
            ):
                best_folder = e
        elif tok.startswith("..."):
            if base.endswith(tok[3:]) and suffix_hit is None:
                suffix_hit = e
        elif "/" in tok:
            if rel == tok or rel.endswith("/" + tok):
                return e
        elif base == tok:
            return e
    return suffix_hit or best_folder


def git_toplevel(start: str) -> str:
    top = subprocess.run(
        ["git", "-C", start, "rev-parse", "--show-toplevel"], capture_output=True, text=True
    )
    if top.returncode != 0:
        raise RuntimeError(f"git rev-parse failed in {start}: {top.stderr.strip()}")
    return top.stdout.strip()


def load_catalog_text(args: argparse.Namespace) -> tuple[str, dict]:
    if args.catalog_file:
        p = Path(args.catalog_file)
        return p.read_text(encoding="utf-8"), {"file": str(p), "sha256": sha256_file(p)}
    toplevel = git_toplevel(args.ops_repo or str(Path(__file__).resolve().parent))
    show = subprocess.run(
        ["git", "-C", toplevel, "show", f"{args.catalog_ref}:{args.catalog_path}"],
        capture_output=True,
    )
    if show.returncode != 0:
        raise RuntimeError(
            f"git show {args.catalog_ref}:{args.catalog_path} failed: "
            f"{show.stderr.decode('utf-8', 'replace').strip()}"
        )
    sha = subprocess.run(
        ["git", "-C", toplevel, "rev-parse", args.catalog_ref], capture_output=True, text=True
    ).stdout.strip()
    return show.stdout.decode("utf-8"), {
        "ref": args.catalog_ref, "ref_sha": sha, "path": args.catalog_path,
        "sha256": hashlib.sha256(show.stdout).hexdigest(),
    }


# --------------------------------------------------------------------------- overrides


def load_overrides(path: Path | None) -> list[dict]:
    """Read the per-document overrides data file (JSON) and validate it.

    {"overrides": [{"path": "OSRIC.pdf", "class": "facts", "licences": [...], "verdict": "...",
                    "evidence": {"text": "...", "page": 402}, "credit": "...",
                    "ranges": [{"pages": [1, 16], "class": "reference", "note": "...",
                                "evidence": {...}}]}]}
    Page ranges are 1-based and inclusive; a later range wins over an earlier one. Further
    fields: "publisher" (string), "runtime_ok" (bool), "licence_read_at" (ISO date or time the
    licence sentence was read), "names" (curated seed names for `names`). A path token may name a
    folder ("dir/"), hold a "*" pattern, or name a file; every matching entry applies, in file
    order (a later scalar wins; ranges and names accumulate)."""
    if path is None or not Path(path).is_file():
        return []
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    out = data.get("overrides", [])
    for ov in out:
        if not ov.get("path"):
            raise ValueError("override without a path")
        if ov.get("class") is not None and ov["class"] not in CLASSES:
            raise ValueError(f"{ov['path']}: class {ov['class']!r} not in {CLASSES}")
        if "runtime_ok" in ov and not isinstance(ov["runtime_ok"], bool):
            raise ValueError(f"{ov['path']}: runtime_ok must be true or false")
        if ov.get("publisher") is not None and not isinstance(ov["publisher"], str):
            raise ValueError(f"{ov['path']}: publisher must be a string")
        if not all(isinstance(n, str) for n in ov.get("names", [])):
            raise ValueError(f"{ov['path']}: names must be a list of strings")
        for rg in ov.get("ranges", []):
            pages = rg.get("pages")
            if (
                not isinstance(pages, list) or len(pages) != 2
                or not all(isinstance(p, int) for p in pages) or pages[0] < 1
                or pages[1] < pages[0]
            ):
                raise ValueError(f"{ov['path']}: bad page range {pages!r}")
            if rg.get("class") not in CLASSES:
                raise ValueError(f"{ov['path']}: range class {rg.get('class')!r}")
    return out


RULINGS = ("allowed", "banned")


def load_rulings(path: Path | None) -> list[dict]:
    """The owner's rulings on names: the top-level "rulings" list of the overrides file, each
    {"name", "ruling": "allowed" | "banned", "by", "at", "note"}. `allowed` takes a name off the
    lint list; `banned` puts it on whatever its computed status. The computed status of a row is
    never changed by a ruling."""
    if path is None or not Path(path).is_file():
        return []
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    out = data.get("rulings", [])
    seen: set[str] = set()
    for r in out:
        if not isinstance(r.get("name"), str) or not r["name"].strip():
            raise ValueError("ruling without a name")
        if r.get("ruling") not in RULINGS:
            raise ValueError(f"{r['name']}: ruling {r.get('ruling')!r} not in {RULINGS}")
        key = " ".join(norm_tokens(r["name"]))
        if key in seen:
            raise ValueError(f"{r['name']}: ruled twice")
        seen.add(key)
    return out


def find_override(relpath: str, overrides: list[dict]) -> dict | None:
    """Merge every override entry that matches the path, in file order."""
    merged: dict = {}
    hit = False
    for ov in overrides:
        if not path_matches(relpath, ov["path"]):
            continue
        hit = True
        for key, val in ov.items():
            if key == "path":
                continue
            if key in ("ranges", "names"):
                merged[key] = [*merged.get(key, []), *val]
            else:
                merged[key] = val
    return merged if hit else None


def resolve_page_ranges(
    npages: int, doc_class: str, doc_evidence: dict | None, ranges: list[dict]
) -> tuple[list[dict], list[str]]:
    """Per-page classes compressed into ranges [{pages, class, marker, evidence, note}] that
    cover pages 1..npages. A later override range wins; a range with no evidence inherits the
    document's."""
    per: list[tuple[str, int]] = [(doc_class, 0)] * npages
    evid: list[dict | None] = [doc_evidence]
    notes: list[str | None] = [None]
    warnings: list[str] = []
    for rg in ranges:
        a, b = rg["pages"]
        if b > npages:
            warnings.append(f"override range {a}-{b} exceeds {npages} pages")
        evid.append(rg.get("evidence") or doc_evidence)
        notes.append(rg.get("note"))
        idx = len(evid) - 1
        for p in range(a - 1, min(b, npages)):
            per[p] = (rg["class"], idx)
    out: list[dict] = []
    last = None
    for p, key in enumerate(per, 1):
        if key == last:
            out[-1]["pages"][1] = p
            continue
        last = key
        out.append(
            {"pages": [p, p], "class": key[0], "marker": marker_for(key[0]),
             "evidence": evid[key[1]], "note": notes[key[1]]}
        )
    return out, warnings


def page_classes(ranges: list[dict], npages: int) -> list[str]:
    out = [REFERENCE] * npages
    for rg in ranges:
        for p in range(rg["pages"][0] - 1, rg["pages"][1]):
            out[p] = rg["class"]
    return out


def class_of_page(meta: dict, page: int) -> dict | None:
    for rg in meta.get("page_class_ranges", []):
        if rg["pages"][0] <= page <= rg["pages"][1]:
            return rg
    return None


def norm_json(obj):
    return json.loads(json.dumps(obj))


def default_runtime_ok(cls: str) -> bool:
    """Copy documents may be read at runtime; facts and reference documents may not unless an
    override says so (reference never)."""
    return cls == COPY


def check_runtime_ok(label: str, cls: str, runtime_ok: bool) -> None:
    if runtime_ok and cls == REFERENCE:
        raise ValueError(
            f"{label}: runtime_ok=true refused: a reference document is never runtime_ok"
        )


# Fields of a licence record that decide whether a re-read changed anything.
LICENCE_KEYS = ("verdict", "licences", "use_class", "evidence", "source_sha256", "basis")


def licence_record(rec: dict, read_at: str | None = None) -> dict:
    """One dated licence-read record: the quoted sentence and page (null when neither the
    catalog nor an override supplies one), the verdict and the source file sha256."""
    ev = rec["evidence"]
    return {
        "read_at": read_at or rec.get("licence_read_at") or now_utc(),
        "verdict": rec["verdict"],
        "licences": rec["licences"],
        "use_class": rec["use_class"],
        "evidence": norm_json(ev) if ev else None,
        "source_sha256": rec["sha256"],
        "basis": "override" if rec.get("override") else ("catalog" if rec.get("catalog_entry")
                                                          else "none"),
    }


def merge_history(history: list[dict], record: dict, force: bool, dated: bool) -> tuple[list, bool]:
    """Append `record` to the licence history when it differs from the last record, when the
    caller forces a re-read, or (dated=True, an override gave the read date) when the read date
    changed. Existing records are never altered."""
    if history and not force:
        last = history[-1]
        keys = (*LICENCE_KEYS, "read_at") if dated else LICENCE_KEYS
        if all(last.get(k) == record.get(k) for k in keys):
            return history, False
    return [*history, record], True


# --------------------------------------------------------------------------- PDF backend


class PopplerBackend:
    """pdftotext from poppler; metadata and bookmarks via pypdf (pdfinfo when installed)."""

    def __init__(self) -> None:
        self.pdftotext = self._find("pdftotext")
        try:
            self.pdfinfo: str | None = self._find("pdfinfo")
        except FileNotFoundError:
            self.pdfinfo = None

    @staticmethod
    def _find(name: str) -> str:
        found = shutil.which(name)
        if found:
            return found
        for cand in (f"C:/Program Files/Git/mingw64/bin/{name}.exe", f"/mingw64/bin/{name}"):
            if os.path.exists(cand):
                return cand
        raise FileNotFoundError(f"{name} not found on PATH")

    def version(self) -> str:
        r = subprocess.run([self.pdftotext, "-v"], capture_output=True)
        out = (r.stderr or r.stdout).decode("utf-8", "replace").splitlines()
        return out[0].strip() if out else "unknown"

    def text(self, path: Path, layout: bool) -> tuple[str, list[str]]:
        cmd = [self.pdftotext, "-enc", "UTF-8", "-eol", "unix"]
        if layout:
            cmd.append("-layout")
        cmd += [str(path), "-"]
        r = subprocess.run(cmd, capture_output=True, timeout=PDF_TIMEOUT_S)
        err = r.stderr.decode("utf-8", "replace").splitlines()
        if r.returncode != 0:
            raise RuntimeError(f"pdftotext rc={r.returncode}: {' / '.join(err[-3:])}")
        return r.stdout.decode("utf-8", "replace"), err

    def _pypdf_info(self, path: Path) -> dict:
        from pypdf import PdfReader

        logging.getLogger("pypdf").setLevel(logging.ERROR)
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            reader.decrypt("")
        md = reader.metadata
        return {
            "pages": len(reader.pages),
            "title": (md.title if md else None) or None,
            "author": (md.author if md else None) or None,
            "creator": (md.creator if md else None) or None,
            "source": "pypdf",
        }

    def info(self, path: Path) -> dict:
        """Page count, title, author, creator: pdfinfo when installed, else pypdf."""
        if self.pdfinfo is None:
            return self._pypdf_info(path)
        r = subprocess.run(
            [self.pdfinfo, "-enc", "UTF-8", str(path)], capture_output=True, timeout=300
        )
        if r.returncode != 0:
            raise RuntimeError(
                f"pdfinfo rc={r.returncode}: "
                f"{r.stderr.decode('utf-8', 'replace').strip()[-200:]}"
            )
        out = {}
        for line in r.stdout.decode("utf-8", "replace").splitlines():
            key, sep, val = line.partition(":")
            if sep:
                out[key.strip().lower()] = val.strip()
        pages = out.get("pages")
        return {
            "pages": int(pages) if pages and pages.isdigit() else None,
            "title": out.get("title") or None,
            "author": out.get("author") or None,
            "creator": out.get("creator") or None,
            "source": "pdfinfo",
        }

    def outline(self, path: Path) -> list[dict]:
        from pypdf import PdfReader

        logging.getLogger("pypdf").setLevel(logging.ERROR)
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            reader.decrypt("")
        found: list[dict] = []

        def walk(items: list, level: int) -> None:
            for it in items:
                if isinstance(it, list):
                    walk(it, level + 1)
                    continue
                try:
                    page = reader.get_destination_page_number(it) + 1
                except Exception:
                    page = None
                found.append({"title": str(it.title), "level": level, "page": page})

        walk(reader.outline, 0)
        return found


# --------------------------------------------------------------------------- extraction


def inspect_file(root: Path, path: Path) -> dict:
    rec = {
        "path": path.relative_to(root).as_posix(),
        "source_abs": path.resolve().as_posix(),
        "kind": file_kind(path),
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
    }
    if rec["kind"] == "zip":
        try:
            with zipfile.ZipFile(path) as z:
                rec["zip_members"] = z.namelist()
        except (zipfile.BadZipFile, OSError) as exc:
            rec["zip_members"] = []
            rec["zip_error"] = str(exc)
    return rec


def rmtree_retry(path: Path, tries: int = 6) -> None:
    """Remove a directory tree, retrying while a sync client or scanner holds a handle."""
    for attempt in range(tries):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(0.5 * (attempt + 1))


def write_pages(dest: Path, pages: list[str], classes: list[str]) -> None:
    dest.mkdir(parents=True)
    width = max(4, len(str(len(pages))))
    for n, text in enumerate(pages, 1):
        with open(dest / f"{n:0{width}d}.txt", "w", encoding="utf-8", newline="") as f:
            f.write(page_text_out(text, classes[n - 1]))


def classification_fields(rec: dict, npages: int) -> dict:
    """Class fields derived from the record's catalog match and override: ranges, marker."""
    ranges, warnings = resolve_page_ranges(
        npages, rec["use_class"], rec["evidence"], rec.get("override_ranges", [])
    )
    classes = page_classes(ranges, npages)
    return {
        "verdict": rec["verdict"],
        "note": rec["note"],
        "catalog_entry": rec["catalog_entry"],
        "catalog_section": rec["catalog_section"],
        "licences": rec["licences"],
        "use_class": rec["use_class"],
        "evidence": rec["evidence"],
        "credit": rec["credit"],
        "override": rec["override"],
        "publisher": rec["publisher"],
        "runtime_ok": rec["runtime_ok"],
        "seed_names": rec["seed_names"],
        "page_class_ranges": norm_json(ranges),
        "marker": MARKER if npages and all(c == REFERENCE for c in classes) else None,
        "marked_pages": sum(1 for c in classes if c == REFERENCE),
        "_range_warnings": warnings,
    }


def extract_doc(rec: dict, root: Path, docs_dir: Path, backend, version: str) -> dict:
    """Extract one document; returns {meta, pages: {mode: [text]}, classes}. Runs in a worker."""
    path = root / rec["path"]
    warnings: list[str] = []
    meta = {
        "schema": SCHEMA,
        "tool_version": TOOL_VERSION,
        "path": rec["path"],
        "source_path": rec["source_abs"],
        "source_root": rec["source_root"],
        "kind": rec["kind"],
        "slug": rec["slug"],
        "sha256": rec["sha256"],
        "bytes": rec["bytes"],
        "pdftotext_version": version if rec["kind"] == "pdf" else None,
        "title": None,
        "author": None,
        "creator": None,
    }
    modes: dict[str, list[str]] = {}
    outline: list[dict] = []
    if rec["kind"] == "pdf":
        raw_text, raw_err = backend.text(path, False)
        lay_text, lay_err = backend.text(path, True)
        modes["raw"] = split_pages(raw_text)
        modes["layout"] = split_pages(lay_text)
        if raw_err or lay_err:
            warnings.append(f"pdftotext stderr lines: raw={len(raw_err)} layout={len(lay_err)}")
            meta["pdftotext_stderr_head"] = (raw_err + lay_err)[:5]
        if "\ufffd" in raw_text:
            warnings.append(f"raw text holds {raw_text.count(chr(0xFFFD))} U+FFFD characters")
        try:
            info = backend.info(path)
        except Exception as exc:
            info = {"pages": None, "title": None, "author": None, "creator": None,
                    "source": None}
            warnings.append(f"metadata read failed: {type(exc).__name__}: {exc}"[:300])
        meta.update({k: info[k] for k in ("title", "author", "creator")})
        meta["info_pages"] = info["pages"]
        meta["info_source"] = info.get("source")
        if info["pages"] is not None and info["pages"] != len(modes["raw"]):
            warnings.append(
                f"page count mismatch: {info.get('source')}={info['pages']} "
                f"raw={len(modes['raw'])}"
            )
        if len(modes["layout"]) != len(modes["raw"]):
            warnings.append(
                f"page count mismatch: raw={len(modes['raw'])} layout={len(modes['layout'])}"
            )
        try:
            outline = backend.outline(path)
        except Exception as exc:
            meta["outline_error"] = f"{type(exc).__name__}: {exc}"[:300]
    else:
        text, enc = decode_text(path.read_bytes())
        modes["raw"] = [text]
        meta["encoding"] = enc
    raw = modes["raw"]
    empty = [n for n, p in enumerate(raw, 1) if not p.strip()]
    sparse = [n for n, p in enumerate(raw, 1) if len("".join(p.split())) < SPARSE_CHARS]
    cls_fields = classification_fields(rec, len(raw))
    warnings += cls_fields.pop("_range_warnings")
    meta.update(cls_fields)
    history, appended = merge_history(
        rec["prior_history"], licence_record(rec), rec["reread"],
        bool(rec.get("licence_read_at")),
    )
    meta["licence_history"] = history
    meta["licence_read_at"] = history[-1]["read_at"]
    meta.update(
        {
            "pages": len(raw),
            "chars_raw": chars_summary(raw),
            "chars_layout_total": chars_summary(modes["layout"])["total"] if "layout" in modes
            else None,
            "empty_pages": empty,
            "sparse_pages": len(sparse),
            "needs_ocr": rec["kind"] == "pdf"
            and len(raw) > 0
            and (len(empty) * 2 > len(raw) or len(sparse) * 2 > len(raw)),
            "outline_entries": len(outline),
            "ingested_at": now_utc(),
            "warnings": warnings,
        }
    )
    classes = page_classes(meta["page_class_ranges"], len(raw))
    final = docs_dir / rec["slug"]
    rmtree_retry(final)
    for mode, pages in modes.items():
        write_pages(final / mode, pages, classes)
    if outline:
        (final / "outline.json").write_text(
            json.dumps(outline, indent=1, ensure_ascii=False), encoding="utf-8"
        )
    # meta.json is written last: its presence marks the document directory complete.
    (final / "meta.json").write_text(
        json.dumps(meta, indent=1, ensure_ascii=False), encoding="utf-8"
    )
    return {"meta": meta, "pages": modes, "classes": classes,
            "licence_record": history[-1] if appended else None}


# --------------------------------------------------------------------------- index


DOC_COLUMNS = (
    "slug", "source_abs", "source_root", "path", "kind", "sha256", "bytes", "page_count",
    "title", "author", "creator", "use_class", "verdict", "note", "marker", "marked_pages",
    "needs_ocr", "empty_pages", "chars_raw", "ingested_at", "tool_version", "publisher",
    "runtime_ok", "licence_read_at",
)


def open_db(path: Path) -> sqlite3.Connection:
    """Open the store index, recreating its tables when they carry an older schema. Asset
    records live only in meta.json files, so they are re-indexed after a recreate."""
    db = sqlite3.connect(path)
    recreated = db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA
    if recreated:
        db.execute("DROP TABLE IF EXISTS docs")
        db.execute("DROP TABLE IF EXISTS pages")
        db.execute(f"PRAGMA user_version = {SCHEMA}")
    db.execute(
        "CREATE TABLE IF NOT EXISTS docs (slug TEXT PRIMARY KEY, source_abs TEXT, "
        "source_root TEXT, path TEXT, kind TEXT, sha256 TEXT, bytes INTEGER, "
        "page_count INTEGER, title TEXT, author TEXT, creator TEXT, use_class TEXT, "
        "verdict TEXT, note TEXT, marker TEXT, marked_pages INTEGER, needs_ocr INTEGER, "
        "empty_pages INTEGER, chars_raw INTEGER, ingested_at TEXT, tool_version TEXT, "
        "publisher TEXT, runtime_ok INTEGER, licence_read_at TEXT)"
    )
    db.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS pages USING fts5(doc UNINDEXED, page UNINDEXED, "
        "mode UNINDEXED, cls UNINDEXED, text, tokenize='unicode61 remove_diacritics 2')"
    )
    if recreated:
        for mp in sorted((path.parent / "docs").glob("*/meta.json")):
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if meta.get("kind") == "asset" and meta.get("schema") == SCHEMA:
                upsert_doc(db, meta)
        db.commit()
    return db


def upsert_doc(db: sqlite3.Connection, meta: dict) -> None:
    row = (
        meta["slug"], meta["source_path"], meta["source_root"], meta["path"], meta["kind"],
        meta["sha256"], meta["bytes"], meta["pages"], meta["title"], meta["author"],
        meta["creator"], meta["use_class"], meta["verdict"], meta["note"], meta["marker"],
        meta["marked_pages"], int(meta["needs_ocr"]), len(meta["empty_pages"]),
        meta["chars_raw"]["total"], meta["ingested_at"], meta["tool_version"],
        meta.get("publisher"), int(bool(meta.get("runtime_ok"))), meta.get("licence_read_at"),
    )
    db.execute(
        f"INSERT OR REPLACE INTO docs ({','.join(DOC_COLUMNS)}) "
        f"VALUES ({','.join('?' * len(DOC_COLUMNS))})",
        row,
    )


def index_pages(
    db: sqlite3.Connection, slug: str, modes: dict[str, list[str]], classes: list[str]
) -> None:
    db.execute("DELETE FROM pages WHERE doc = ?", (slug,))
    rows = [
        (slug, n, mode, classes[n - 1], text)
        for mode, pages in modes.items()
        for n, text in enumerate(pages, 1)
    ]
    db.executemany("INSERT INTO pages (doc, page, mode, cls, text) VALUES (?, ?, ?, ?, ?)", rows)


def prune_doc(db: sqlite3.Connection, docs_dir: Path, slug: str) -> None:
    db.execute("DELETE FROM pages WHERE doc = ?", (slug,))
    db.execute("DELETE FROM docs WHERE slug = ?", (slug,))
    rmtree_retry(docs_dir / slug)


def log_event(store: Path, event: dict) -> None:
    """Append one line to the provenance log. The log is only ever appended to."""
    store.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"at": now_utc(), "tool_version": TOOL_VERSION, **event}, ensure_ascii=False)
    with open(store / "provenance.ndjson", "a", encoding="utf-8", newline="\n") as f:
        f.write(line + "\n")


def read_meta(docs_dir: Path, slug: str) -> dict | None:
    try:
        return json.loads((docs_dir / slug / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------- ingest


def git_info(root: Path) -> dict | None:
    if not (root / ".git").exists():
        return None

    def git(*a: str) -> str | None:
        r = subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else None

    return {
        "head": git("rev-parse", "HEAD"),
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "remote_origin": git("config", "--get", "remote.origin.url"),
        "dirty": bool(git("status", "--porcelain")),
    }


def collect_files(src: Path) -> tuple[Path, list[Path], bool]:
    """(root, files, is_dir). A file ingests as itself with its folder as the root."""
    if src.is_file():
        return src.parent, [src], False
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        files += [Path(dirpath) / f for f in sorted(filenames)]
    return src, files, True


def ingest(args: argparse.Namespace, backend=None) -> int:
    t0 = time.monotonic()
    raw_src = str(args.path)
    if re.match(r"^[a-z][a-z0-9+.-]*://", raw_src, re.IGNORECASE):
        print("SETUP FAIL ingest takes local paths only; a URL is never fetched "
              "(a download needs the owner's approval per file)")
        return 2
    src = Path(raw_src)
    if not src.exists():
        print(f"SETUP FAIL path does not exist: {src}")
        return 2
    root, files, is_dir = collect_files(src)
    store = Path(args.store)
    try:
        overrides = load_overrides(Path(args.overrides) if args.overrides else None)
    except (ValueError, OSError) as exc:
        print(f"SETUP FAIL overrides: {exc}")
        return 2
    entries: list[dict] = []
    catalog_src: dict = {"none": True}
    if not args.no_catalog:
        try:
            catalog_text, catalog_src = load_catalog_text(args)
        except (RuntimeError, OSError) as exc:
            print(f"SETUP FAIL catalog: {exc} (pass --no-catalog to ingest every source as "
                  "UNVERIFIED)")
            return 2
        entries = parse_catalog(catalog_text)
    if backend is None:
        try:
            backend = PopplerBackend()
        except FileNotFoundError as exc:
            print(f"SETUP FAIL {exc}")
            return 2
    version = backend.version()

    docs_dir = store / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    db = open_db(store / "library.sqlite")

    jobs = max(1, args.jobs)
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        records = list(pool.map(lambda p: inspect_file(root, p), files))

    doc_recs = [r for r in records if r["kind"] in ("pdf", "text")]
    known = dict(db.execute("SELECT source_abs, slug FROM docs").fetchall())
    taken = {slug: abs_ for abs_, slug in known.items()}
    fresh = assign_slugs([r["path"] for r in doc_recs])
    for r in doc_recs:
        slug = known.get(r["source_abs"]) or fresh[r["path"]]
        if taken.get(slug, r["source_abs"]) != r["source_abs"]:
            slug = f"{slug}-{hashlib.sha1(r['source_abs'].encode('utf-8')).hexdigest()[:8]}"
        r["slug"] = slug
        taken[slug] = r["source_abs"]

    root_abs = root.resolve().as_posix()
    for r in records:
        r["source_root"] = root_abs
        hit = match_catalog(r["path"], entries)
        r["verdict"] = hit["verdict"] if hit else "UNVERIFIED"
        r["note"] = hit["note"] if hit else "not in the catalog"
        r["catalog_entry"] = hit["token"] if hit else None
        r["catalog_section"] = hit["section"] if hit else None
        r["use_class"], r["licences"] = classify(r["verdict"], r["note"])
        r["evidence"] = catalog_evidence(r["note"]) if hit else None
        r["credit"] = None
        r["override"] = False
        r["override_ranges"] = []
        r["publisher"] = None
        r["licence_read_at"] = None
        r["seed_names"] = []
        ov = find_override(r["path"], overrides)
        if ov is not None:
            r["override"] = any(k in ov for k in ("class", "verdict", "licences", "evidence",
                                                  "ranges"))
            r["publisher"] = ov.get("publisher")
            r["licence_read_at"] = ov.get("licence_read_at")
            r["seed_names"] = ov.get("names", [])
            r["verdict"] = ov.get("verdict", r["verdict"])
            r["use_class"] = ov.get("class") or r["use_class"]
            r["licences"] = ov.get("licences", r["licences"])
            r["evidence"] = ov.get("evidence", r["evidence"])
            r["credit"] = ov.get("credit")
            r["override_ranges"] = ov.get("ranges", [])
            if ov.get("note"):
                r["note"] = clean_note(ov["note"])
        r["runtime_ok"] = (ov or {}).get("runtime_ok", default_runtime_ok(r["use_class"]))

    refused = []
    for r in doc_recs:
        try:
            check_runtime_ok(r["path"], r["use_class"], r["runtime_ok"])
        except ValueError as exc:
            refused.append(str(exc))
    if refused:
        for msg in refused:
            print(f"SETUP FAIL override {msg}")
        return 2

    stats = {"extracted": 0, "skipped": 0, "failed": 0, "not_selected": 0, "pruned": 0}
    todo = []
    for r in doc_recs:
        selected = not args.only or args.only.lower() in r["path"].lower()
        prior = read_meta(docs_dir, r["slug"])
        indexed = db.execute("SELECT sha256 FROM docs WHERE slug = ?", (r["slug"],)).fetchone()
        unchanged = (
            prior is not None
            and prior.get("sha256") == r["sha256"]
            and prior.get("schema") == SCHEMA
            and indexed is not None
            and indexed[0] == r["sha256"]
        )
        r["prior_history"] = (prior or {}).get("licence_history", [])
        r["reread"] = bool(args.force)
        fields = None
        if unchanged:
            fields = classification_fields(r, prior["pages"])
            fields.pop("_range_warnings")
            unchanged = norm_json(fields["page_class_ranges"]) == prior.get("page_class_ranges")
        if unchanged and not (selected and args.force):
            prior.update(fields)
            prior["source_root"] = root_abs
            history, appended = merge_history(
                r["prior_history"], licence_record(r), False, bool(r["licence_read_at"])
            )
            prior["licence_history"] = history
            prior["licence_read_at"] = history[-1]["read_at"]
            if appended:
                log_event(store, {"event": "licence-read", "doc_id": r["slug"],
                                  "record": history[-1]})
            (docs_dir / r["slug"] / "meta.json").write_text(
                json.dumps(prior, indent=1, ensure_ascii=False), encoding="utf-8"
            )
            upsert_doc(db, prior)
            r["status"] = "skipped"
            r["pages"] = prior["pages"]
            stats["skipped"] += 1
            print(f"SKIP  {r['slug']}  sha256 unchanged  class={r['use_class']}")
        elif selected:
            todo.append(r)
        else:
            r["status"] = "not-selected"
            stats["not_selected"] += 1
    db.commit()

    failures: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {
            pool.submit(extract_doc, r, root, docs_dir, backend, version): r for r in todo
        }
        for fut in concurrent.futures.as_completed(futures):
            r = futures[fut]
            try:
                result = fut.result()
                if result["licence_record"] is not None:
                    log_event(store, {"event": "licence-read", "doc_id": r["slug"],
                                      "record": result["licence_record"]})
                upsert_doc(db, result["meta"])
                index_pages(db, r["slug"], result["pages"], result["classes"])
                db.commit()
            except Exception as exc:
                msg = f"{type(exc).__name__}: {exc}"[:400]
                r["status"] = "failed"
                r["error"] = msg
                stats["failed"] += 1
                failures.append(f"{r['path']}: {msg}")
                prune_doc(db, docs_dir, r["slug"])
                db.commit()
                print(f"FAIL  {r['slug']}  {msg}")
                continue
            m = result["meta"]
            r["status"] = "extracted"
            r["pages"] = m["pages"]
            stats["extracted"] += 1
            warn = f"  WARN={len(m['warnings'])}" if m["warnings"] else ""
            print(
                f"OK    {r['slug']}  pages={m['pages']}  chars={m['chars_raw']['total']}  "
                f"empty={len(m['empty_pages'])}  needs_ocr={str(m['needs_ocr']).lower()}  "
                f"class={m['use_class']}  marked_pages={m['marked_pages']}  "
                f"verdict={m['verdict']}{warn}"
            )

    if is_dir and not args.only:
        live = {r["slug"] for r in doc_recs}
        stale = db.execute(
            "SELECT slug FROM docs WHERE source_root = ?", (root_abs,)
        ).fetchall()
        for (slug,) in stale:
            if slug not in live:
                prune_doc(db, docs_dir, slug)
                stats["pruned"] += 1
                print(f"PRUNE {slug}  source file gone")
    db.commit()

    for r in records:
        r.setdefault("status", "listed")
    totals = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(page_count),0), COALESCE(SUM(chars_raw),0), "
        "COALESCE(SUM(needs_ocr),0), COALESCE(SUM(marked_pages),0) FROM docs "
        "WHERE kind != 'asset'"
    ).fetchone()
    ocr = [row[0] for row in db.execute("SELECT path FROM docs WHERE needs_ocr = 1 ORDER BY path")]
    db.execute("INSERT INTO pages(pages) VALUES('optimize')")
    db.commit()
    db.close()

    licence_files = sorted(
        r["path"] for r in records if "/" not in r["path"] and LICENCE_FILE_RE.match(r["path"])
    )
    ingested = [
        {"slug": r["slug"], "path": r["path"], "sha256": r["sha256"], "class": r["use_class"],
         "verdict": r["verdict"], "status": r["status"]}
        for r in doc_recs if r["status"] in ("extracted", "skipped", "failed")
    ]
    ingest_record = {
        "source": root_abs if is_dir else src.resolve().as_posix(),
        "source_root": root_abs,
        "git": git_info(root) if is_dir else None,
        "licence_files_at_root": licence_files,
        "catalog": catalog_src,
        "overrides_file": str(args.overrides) if args.overrides else None,
        "overrides_sha256": sha256_file(Path(args.overrides))
        if args.overrides and Path(args.overrides).is_file() else None,
        "pdftotext_version": version,
        "stats": stats,
        "docs": ingested,
    }
    log_event(store, {"event": "ingest", **ingest_record})

    manifest_path = store / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = {"schema": SCHEMA, "sources": {}}
    if manifest.get("schema") != SCHEMA or not isinstance(manifest.get("sources"), dict):
        manifest = {"schema": SCHEMA, "sources": {}}
    manifest["sources"][ingest_record["source"]] = {
        "generated_at": now_utc(),
        "tool_version": TOOL_VERSION,
        "git": ingest_record["git"],
        "catalog": catalog_src,
        "pdftotext_version": version,
        "stats": stats,
        "files": records,
    }
    manifest["totals"] = {
        "docs": totals[0], "pages": totals[1], "chars_raw": totals[2],
        "needs_ocr": totals[3], "marked_pages": totals[4],
    }
    manifest["needs_ocr"] = ocr
    manifest_path.write_text(json.dumps(manifest, indent=1, ensure_ascii=False), encoding="utf-8")

    elapsed = time.monotonic() - t0
    listed = sum(1 for r in records if r["status"] == "listed")
    print(
        f"TOTAL files={len(records)} docs_in_index={totals[0]} extracted={stats['extracted']} "
        f"skipped={stats['skipped']} failed={stats['failed']} listed={listed} "
        f"not_selected={stats['not_selected']} pruned={stats['pruned']} pages={totals[1]} "
        f"chars={totals[2]} needs_ocr={totals[3]} marked_pages={totals[4]} "
        f"elapsed={elapsed:.1f}s"
    )
    for f in failures:
        print(f"FAILED {f}")
    return 1 if failures else 0


# --------------------------------------------------------------------------- search, show


def open_ro(store: Path) -> sqlite3.Connection | None:
    path = store / "library.sqlite"
    if not path.is_file():
        print(f"store not found: {path}", file=sys.stderr)
        return None
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)


def result_prefix(cls: str) -> str:
    return f"{MARKER}  " if cls == REFERENCE else ""


def search(
    db: sqlite3.Connection,
    query: str,
    doc: str | None = None,
    cls: str | None = None,
    mode: str = "raw",
    limit: int = 20,
    runtime: bool = False,
) -> tuple[list[tuple], bool]:
    """Return ((doc, page, class, snippet) rows, fell_back), ranked by bm25. A copy page beats
    a facts page and a facts page beats a reference page when their bm25 scores are within
    _CLASS_TIE_BM25 of each other. fell_back is True when no page held every word and the rows
    come from the any-word query, grouped by how many of the content words a page holds: that
    query drops stop words and short words, and is cut to the limit after the grouping. With
    runtime=True, rows from a document that is not runtime_ok, and reference pages, are
    dropped."""
    sql = (
        "SELECT pages.doc, pages.page, pages.cls, "
        "snippet(pages, 4, '[', ']', ' ... ', 20), rank "
        "FROM pages JOIN docs d ON d.slug = pages.doc "
        "WHERE pages MATCH ? AND pages.mode = ?"
    )
    params: list = [query, mode]
    if doc:
        sql += " AND (pages.doc LIKE ? OR d.path LIKE ?)"
        params += [f"%{doc}%", f"%{doc}%"]
    if cls:
        sql += " AND pages.cls = ?"
        params.append(cls)
    if runtime:
        sql += " AND d.runtime_ok = 1 AND pages.cls != 'reference'"
    sql += " ORDER BY rank LIMIT ?"
    params.append(limit)
    try:
        rows = db.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        params[0] = '"' + query.replace('"', '""') + '"'
        rows = db.execute(sql, params).fetchall()
    terms = query_terms(query)
    content = content_terms(terms)
    fell_back = False
    if not rows and content:
        params[0] = " OR ".join('"' + t.replace('"', '""') + '"' for t in content)
        params[-1] = max(limit * 10, 200)
        sql = sql.replace("', 20), rank", "', 20), pages.text, rank", 1)
        rows = db.execute(sql, params).fetchall()
        fell_back = bool(rows)
    keyed = []
    for row in rows:
        if fell_back:
            keyed.append((-terms_hit(content, row[4]), RESTRICTIVENESS[row[2]], row[5],
                          row[0], row[1], row[2], row[3]))
        else:
            keyed.append((0, RESTRICTIVENESS[row[2]], row[4],
                          row[0], row[1], row[2], row[3]))
    keyed.sort(key=cmp_to_key(
        lambda a, b: (a[0] - b[0]) if a[0] != b[0]
        else (a[2] - b[2]) if abs(a[2] - b[2]) > _CLASS_TIE_BM25
        else a[1] - b[1]))
    rows = [r[3:] for r in keyed]
    return rows[:limit] if fell_back else rows, fell_back


def cmd_search(args: argparse.Namespace) -> int:
    db = open_ro(Path(args.store))
    if db is None:
        return 2
    try:
        rows, fell_back = search(db, args.query, args.doc, args.cls, args.mode, args.limit,
                             args.runtime)
    except sqlite3.Error as exc:
        print(f"index error: {exc}", file=sys.stderr)
        return 2
    if fell_back:
        print("no page holds every word; showing pages that hold any of them")
    for doc, page, cls, snip in rows:
        print(f"{result_prefix(cls)}{doc}  p.{page}  [{cls}]  {' '.join(snip.split())}")
    if not rows:
        print(miss_hint(args.query), file=sys.stderr)
    return 0 if rows else 1


def miss_hint(query: str) -> str:
    """The line a search with no hits prints: words match whole, so name the prefix that reaches other endings."""
    words = [w for w in re.findall(r"[^\W\d_]+", query) if len(w) >= 5 and not query.endswith(w + "*")]
    tip = " ".join(w[:max(4, len(w) - 2)] + "*" for w in words)
    return (f"no hits for {query!r}. Words match whole, so {tip} also reaches other endings."
            if tip else f"no hits for {query!r}. Fewer words, or a prefix ending in *, widens it.")


def resolve_doc(db: sqlite3.Connection, name: str) -> tuple[str | None, list[str]]:
    exact = db.execute("SELECT slug FROM docs WHERE slug = ?", (name,)).fetchone()
    if exact:
        return exact[0], []
    like = [
        r[0] for r in db.execute(
            "SELECT slug FROM docs WHERE slug LIKE ? OR path LIKE ? ORDER BY slug",
            (f"%{name}%", f"%{name}%"),
        )
    ]
    return (like[0], []) if len(like) == 1 else (None, like)


def cmd_show(args: argparse.Namespace) -> int:
    store = Path(args.store)
    db = open_ro(store)
    if db is None:
        return 2
    slug, candidates = resolve_doc(db, args.doc)
    if slug is None:
        print(f"no unique document for {args.doc!r}; candidates: {candidates[:10]}",
              file=sys.stderr)
        return 2
    meta = read_meta(store / "docs", slug)
    if meta is None:
        print(f"no meta.json for {slug}", file=sys.stderr)
        return 2
    if args.runtime and not meta.get("runtime_ok"):
        print(f"{slug} is not runtime_ok; dropped by --runtime", file=sys.stderr)
        return 1
    if args.page is None:
        mk = result_prefix(REFERENCE if meta.get("marker") else "")
        is_asset = meta["kind"] == "asset"
        print(f"{mk}{slug}  [{meta['use_class']}]  "
              f"{'asset ' + meta['asset_type'] if is_asset else str(meta['pages']) + ' pages'}")
        for key in ("source_path", "source_url", "sha256", "bytes", "ingested_at", "tool_version",
                    "publisher", "runtime_ok", "verdict", "note", "licences", "licence",
                    "credit", "title", "author", "needs_ocr", "marker", "licence_read_at"):
            if key in meta:
                print(f"{mk}{key}: {meta.get(key)}")
        for rg in meta.get("page_class_ranges", []):
            ev = rg["evidence"]["text"][:120] if rg.get("evidence") else None
            print(f"{result_prefix(rg['class'])}pages {rg['pages'][0]}-{rg['pages'][1]}: "
                  f"{rg['class']}  evidence={ev}")
        for rec in meta.get("licence_history", []):
            ev = rec.get("evidence") or {}
            print(f"{mk}licence read {rec['read_at']}: verdict={rec['verdict']} "
                  f"class={rec['use_class']} licences={rec['licences']} basis={rec['basis']} "
                  f"page={ev.get('page')} source_sha256={str(rec['source_sha256'])[:12]} "
                  f"sentence={(ev.get('text') or '')[:120]!r}")
        return 0
    if meta["kind"] == "asset":
        print(f"{slug} is an asset: it has no pages", file=sys.stderr)
        return 2
    rg = class_of_page(meta, args.page)
    if rg is None:
        print(f"{slug} has no page {args.page} (pages: {meta['pages']})", file=sys.stderr)
        return 2
    if args.runtime and rg["class"] == REFERENCE:
        print(f"{slug} p.{args.page} is a reference page; dropped by --runtime", file=sys.stderr)
        return 1
    width = max(4, len(str(meta["pages"])))
    page_file = store / "docs" / slug / args.mode / f"{args.page:0{width}d}.txt"
    if not page_file.is_file():
        print(f"missing page file: {page_file}", file=sys.stderr)
        return 2
    print(f"{result_prefix(rg['class'])}{slug}  p.{args.page}  [{rg['class']}]  mode={args.mode}")
    sys.stdout.write(page_file.read_text(encoding="utf-8"))
    sys.stdout.write("\n")
    return 0


# --------------------------------------------------------------------------- cite, status


def cmd_cite(args: argparse.Namespace) -> int:
    store = Path(args.store)
    db = open_ro(store)
    if db is None:
        return 2
    slug, candidates = resolve_doc(db, args.doc)
    if slug is None:
        print(f"no unique document for {args.doc!r}; candidates: {candidates[:10]}",
              file=sys.stderr)
        return 2
    meta = read_meta(store / "docs", slug)
    if meta is None:
        print(f"no meta.json for {slug}", file=sys.stderr)
        return 2
    if meta["kind"] == "asset":
        print(f"{slug} is an asset: cite takes a page of a document", file=sys.stderr)
        return 2
    rg = class_of_page(meta, args.page)
    if rg is None:
        print(f"{slug} has no page {args.page} (pages: {meta['pages']})", file=sys.stderr)
        return 2
    cls = rg["class"]
    allowed = {COPY: ("copy", "facts", "idea"), FACTS: ("facts", "idea"), REFERENCE: ("idea",)}
    if args.use not in allowed[cls]:
        print(
            f"{result_prefix(cls)}REFUSED: {slug} p.{args.page} is class {cls}; "
            f"use {args.use} is not allowed (allowed: {', '.join(allowed[cls])})"
        )
        return 3
    if args.use == "idea" and not (args.note or "").strip():
        print("REFUSED: an idea citation needs --note naming the idea taken")
        return 3
    width = max(4, len(str(meta["pages"])))
    page_file = store / "docs" / slug / "raw" / f"{args.page:0{width}d}.txt"
    try:
        page_text = page_file.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read {page_file}: {exc}", file=sys.stderr)
        return 2
    if cls == REFERENCE and page_text.startswith(MARKER + "\n"):
        page_text = page_text[len(MARKER) + 1:]
    if args.quote is not None and args.quote not in page_text:
        print(f"REFUSED: --quote does not occur verbatim on {slug} p.{args.page}")
        return 3
    cited = args.quote if args.quote is not None else page_text
    local = studio_clock()
    cited_at = now_utc()
    log_event(
        store,
        {
            "event": "cite",
            "cited_at": cited_at,
            "cited_at_local": local.isoformat(timespec="seconds"),
            "doc_id": slug,
            "page": args.page,
            "text_sha256": hashlib.sha256(cited.encode("utf-8")).hexdigest(),
            "text_scope": "quote" if args.quote is not None else "page",
            "target_path": args.into,
            "licence_read_at": meta.get("licence_read_at"),
            "source_path": meta["source_path"],
            "source_sha256": meta["sha256"],
            "class": cls,
            "marker": rg["marker"],
            "use": args.use,
            "note": args.note,
            "verdict": meta["verdict"],
            "licences": meta["licences"],
            "evidence": rg["evidence"],
            "credit": meta.get("credit"),
            "publisher": meta.get("publisher"),
        },
    )
    print(f"CITED {slug} p.{args.page} [{cls}] use={args.use} into={args.into}")
    print(f"source: {slug} p{args.page} (cited {local.date().isoformat()})")
    return 0


# --------------------------------------------------------------------------- names, lint

TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z'’-]*")
NAME_CONNECTORS = frozenset({"of", "the", "de", "du", "von", "van", "la", "le", "der", "del"})
# Words that open sentences or labels and are capitalised for that reason alone.
NAME_STOP = frozenset(
    "the a an in on at for if when each any all this that these those you your he she it they "
    "their them as but and or not with from by to is are was were be then there here chapter "
    "table page level figure note example also see some many most one two three four five six "
    "once after before while where what who how why which every no only such other another "
    "both either neither until since because although however though unless whether its his "
    "her our we i my can may must should will would could has have had do does did so than "
    "monday tuesday wednesday thursday friday saturday sunday january february march april "
    "june july august september october november december".split()
)
MIN_MULTI_COUNT = 2


def norm_tokens(text: str) -> list[str]:
    """Lower-case word tokens, apostrophes unified, edge hyphens and apostrophes trimmed."""
    out = []
    for t in TOKEN_RE.findall(text):
        t = t.lower().replace("’", "'").strip("-'")
        if t:
            out.append(t)
    return out


def _is_cap(word: str) -> bool:
    core = word.replace("'", "").replace("’", "").replace("-", "")
    return len(core) >= 3 and word[0].isupper() and core[1:].islower()


def scan_candidates(text: str) -> collections.Counter:
    """Capitalised multi-word runs in one page, counted. Heuristic, stdlib only: a run is 2-4
    capitalised words (small connectors allowed between them) with sentence-opening words
    trimmed from its ends. Single words are not auto-detected (sentence-initial capitals and
    headings make them noise); a single-word name enters the list through a curated seed."""
    t = re.sub(r"\n\s*\n", " ¶ ", text).replace("\n", " ")
    multi: collections.Counter = collections.Counter()
    run: list[str] = []

    def flush() -> None:
        words = list(run)
        while words and words[0].lower() in NAME_CONNECTORS | NAME_STOP:
            words.pop(0)
        while words and words[-1].lower() in NAME_CONNECTORS | NAME_STOP:
            words.pop()
        caps = [w for w in words if w.lower() not in NAME_CONNECTORS]
        if 2 <= len(caps) <= 4:
            multi[" ".join(words)] += 1
        run.clear()

    prev_end = 0
    for m in TOKEN_RE.finditer(t):
        w = m.group()
        adjacent = t[prev_end:m.start()] == " "
        prev_end = m.end()
        if _is_cap(w):
            if not (run and adjacent):
                flush()
            run.append(w)
        elif w.lower() in NAME_CONNECTORS and run and adjacent:
            run.append(w)
        else:
            flush()
    flush()
    return multi


def collect_name_candidates(
    pages: list[tuple[str, int, str, str]], seeds: dict[str, list[str]]
) -> dict[str, dict]:
    """Candidate proper names from the reference-class pages: {key: {"name", "origin",
    "docs"}}. Auto candidates are multi-word capitalised runs seen MIN_MULTI_COUNT times in one
    document; curated seed names (per document, from the override file) are added as given."""
    per_doc: dict[str, collections.Counter] = {}
    for doc, _page, cls, text in pages:
        if cls == REFERENCE:
            per_doc.setdefault(doc, collections.Counter()).update(scan_candidates(text))
    cands: dict[str, dict] = {}

    def add(display: str, doc: str, origin: str) -> None:
        key = " ".join(norm_tokens(display))
        if not key:
            return
        c = cands.setdefault(key, {"name": display, "origin": origin, "docs": set()})
        c["docs"].add(doc)
        if origin == "seed":
            c["origin"] = "seed"

    for doc, multi in per_doc.items():
        for display, n in multi.items():
            if n >= MIN_MULTI_COUNT:
                add(display, doc, "auto")
    for doc, names in seeds.items():
        for display in names:
            add(display, doc, "seed")
    return cands


def find_in_text(text: str, first_tokens: set[str], keys: set[str], max_n: int):
    """Yield (token index, key, n tokens) for every key occurrence in `text`, longest first at
    each position, non-overlapping."""
    tokens = norm_tokens(text)
    i = 0
    while i < len(tokens):
        hit = None
        if tokens[i] in first_tokens:
            for n in range(min(max_n, len(tokens) - i), 0, -1):
                g = " ".join(tokens[i:i + n])
                if g in keys:
                    hit = (i, g, n)
                    break
        if hit:
            yield hit
            i += hit[2]
        else:
            i += 1


def compute_names(
    pages: list[tuple[str, int, str, str]],
    docs: dict[str, dict],
    seeds: dict[str, list[str]],
    computed_at: str,
    rulings: dict[str, dict] | None = None,
) -> tuple[list[dict], list[str]]:
    """Build the name list. Status: open = appears in any copy- or facts-class page; else
    contested = appears in reference pages of 2 or more distinct publishers; else banned.
    A ruling (key -> {ruling, by, at, note}) is written onto the row and never changes the
    computed status; a ruled name found in no page gets a row of status "unseen". Returns
    (rows, seed names found nowhere that carry no ruling)."""
    rulings = rulings or {}
    cands = collect_name_candidates(pages, seeds)
    keys = set(cands)
    first_tokens = {k.split(" ", 1)[0] for k in keys}
    max_n = max((k.count(" ") + 1 for k in keys), default=1)
    found: dict[str, dict[str, set[str]]] = {}
    for doc, _page, cls, text in pages:
        for _i, key, _n in find_in_text(text, first_tokens, keys, max_n):
            found.setdefault(key, {}).setdefault(doc, set()).add(cls)
    rows = []
    for key, by_doc in found.items():
        info = cands[key]
        publishers = {docs[d].get("publisher") or UNKNOWN_PUBLISHER for d in by_doc}
        ref_pubs = {
            docs[d].get("publisher") or UNKNOWN_PUBLISHER
            for d, classes in by_doc.items() if REFERENCE in classes
        }
        open_docs = sorted(d for d, classes in by_doc.items() if classes & {COPY, FACTS})
        if open_docs:
            status = "open"
        elif len(ref_pubs) >= 2:
            status = "contested"
        elif ref_pubs:
            status = "banned"
        else:
            continue
        rows.append({
            "name": info["name"], "key": key, "status": status,
            "publishers": sorted(publishers), "reference_publishers": sorted(ref_pubs),
            "open_doc_ids": open_docs, "doc_ids": sorted(by_doc), "origin": info["origin"],
            "computed_at": computed_at,
        })
    for key, rul in rulings.items():
        if key not in found:
            rows.append({
                "name": rul["name"], "key": key, "status": "unseen", "publishers": [],
                "reference_publishers": [], "open_doc_ids": [], "doc_ids": [],
                "origin": "ruling", "computed_at": computed_at,
            })
    for row in rows:
        rul = rulings.get(row["key"])
        row["ruling"] = rul["ruling"] if rul else None
        row["ruled_by"] = rul.get("by") if rul else None
        row["ruled_at"] = rul.get("at") if rul else None
        row["ruling_note"] = rul.get("note") if rul else None
    rows.sort(key=lambda r: (NAME_STATUSES.index(r["status"]) if r["status"] in NAME_STATUSES
                             else len(NAME_STATUSES), r["key"]))
    missing = sorted(
        info["name"] for key, info in cands.items()
        if key not in found and info["origin"] == "seed" and key not in rulings
    )
    return rows, missing


def cmd_names(args: argparse.Namespace) -> int:
    store = Path(args.store)
    db = open_ro(store)
    if db is None:
        return 2
    docs = {
        slug: {"publisher": pub, "path": path}
        for slug, pub, path in db.execute(
            "SELECT slug, publisher, path FROM docs WHERE kind != 'asset'"
        )
    }
    pages = db.execute(
        "SELECT doc, page, cls, text FROM pages WHERE mode = 'raw' ORDER BY doc, page"
    ).fetchall()
    seeds: dict[str, list[str]] = {}
    for slug in docs:
        meta = read_meta(store / "docs", slug)
        if meta and meta.get("seed_names"):
            seeds[slug] = meta["seed_names"]
    try:
        ruled = load_rulings(Path(args.overrides) if args.overrides else None)
    except (ValueError, OSError) as exc:
        print(f"SETUP FAIL rulings: {exc}")
        return 2
    rulings = {" ".join(norm_tokens(r["name"])): r for r in ruled}
    if rulings:
        seeds["(rulings)"] = [r["name"] for r in ruled]
    t0 = time.monotonic()
    rows, missing = compute_names(pages, docs, seeds, now_utc(), rulings)
    out = store / "names.ndjson"
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    counts = collections.Counter(r["status"] for r in rows)
    for name in missing:
        print(f"WARN seed name found in no document: {name}")
    print(
        f"NAMES rows={len(rows)} open={counts['open']} contested={counts['contested']} "
        f"banned={counts['banned']} ruled={sum(1 for r in rows if r['ruling'])} "
        f"file={out} computed_at={rows[0]['computed_at'] if rows else None}"
        f" elapsed={time.monotonic() - t0:.1f}s"
    )
    return 0


def load_names(store: Path) -> list[dict] | None:
    path = store / "names.ndjson"
    if not path.is_file():
        return None
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def lint_tree(target: Path, rows: list[dict], exts: tuple[str, ...],
              include_auto: bool = False) -> tuple[list, int, int]:
    """Scan files under `target` (or the one file) for banned and contested names: the kept
    list (seed names) only, plus the auto-found candidates when `include_auto`. A name ruled
    "allowed" is not a hit (its occurrences are counted); a name ruled "banned" is a banned hit
    whatever its computed status. Returns (hits as (path, line number, name, status, origin),
    files scanned, occurrences of allowed names)."""
    watch: dict[str, dict] = {}
    allowed: set[str] = set()
    for r in rows:
        ruling = r.get("ruling")
        if ruling == "allowed":
            allowed.add(r["key"])
        elif ruling == "banned":
            watch[r["key"]] = {**r, "status": "banned", "origin": "seed"}
        elif r["status"] in ("banned", "contested") and (
                include_auto or r.get("origin") == "seed"):
            watch[r["key"]] = r
    keys = set(watch) | allowed
    first_tokens = {k.split(" ", 1)[0] for k in keys}
    max_n = max((k.count(" ") + 1 for k in keys), default=1)
    if target.is_file():
        files = [target]
    else:
        files = []
        for dirpath, dirnames, filenames in os.walk(target):
            dirnames[:] = sorted(d for d in dirnames if d not in LINT_SKIP_DIRS)
            files += [Path(dirpath) / f for f in sorted(filenames)
                      if f.lower().endswith(exts)]
    hits = []
    scanned = 0
    allowed_hits = 0
    base = target if target.is_dir() else target.parent
    for f in files:
        try:
            if f.stat().st_size > LINT_MAX_BYTES:
                continue
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        scanned += 1
        rel = f.relative_to(base).as_posix()
        for n, line in enumerate(text.splitlines(), 1):
            for _i, key, _len in find_in_text(line, first_tokens, keys, max_n):
                if key in allowed:
                    allowed_hits += 1
                    continue
                hits.append((rel, n, watch[key]["name"], watch[key]["status"],
                             watch[key].get("origin", "auto")))
    return hits, scanned, allowed_hits


def cmd_lint(args: argparse.Namespace) -> int:
    rows = load_names(Path(args.store))
    if rows is None:
        print(f"no names list in {args.store}; run `names` first", file=sys.stderr)
        return 2
    target = Path(args.path)
    if not target.exists():
        print(f"path does not exist: {target}", file=sys.stderr)
        return 2
    exts = tuple(e if e.startswith(".") else "." + e for e in args.ext) if args.ext else LINT_EXT
    hits, scanned, allowed_hits = lint_tree(target, rows, exts, include_auto=args.candidates)
    try:
        filed = {" ".join(norm_tokens(r["name"])): r["ruling"]
                 for r in load_rulings(Path(args.overrides) if args.overrides else None)}
    except (ValueError, OSError):
        filed = None
    held = {r["key"]: r["ruling"] for r in rows if r.get("ruling")}
    if filed is not None and filed != held:
        print("WARN the rulings in the overrides file differ from the rulings on names.ndjson; "
              "rerun `names`")
    kept = [h for h in hits if h[4] == "seed"]
    banned = [h for h in kept if h[3] == "banned"]
    contested = [h for h in kept if h[3] == "contested"]
    review = [h for h in hits if h[4] != "seed"]
    shown = 0
    for rel, n, name, status, origin in hits:
        if args.limit and shown >= args.limit:
            break
        shown += 1
        if origin != "seed":
            print(f"REVIEW {rel}:{n}:{name} (auto-found, {status})")
        elif status == "banned":
            print(f"{rel}:{n}:{name}")
        else:
            print(f"WARN {rel}:{n}:{name} (contested)")
    computed = rows[0]["computed_at"] if rows else None
    print(f"LINT files={scanned} banned_hits={len(banned)} contested_hits={len(contested)} "
          f"review_hits={len(review)} ruled_allowed_hits={allowed_hits} "
          f"names_computed_at={computed}")
    return 1 if banned else 0


# --------------------------------------------------------------------------- assets


def asset_type_of(path: Path) -> str | None:
    ext = path.suffix.lower()
    return next((t for t, exts in ASSET_TYPES.items() if ext in exts), None)


def cmd_asset_add(args: argparse.Namespace) -> int:
    """Record an asset (image, audio, font, model) in the ledger. Nothing is copied or fetched."""
    store = Path(args.store)
    path = Path(args.path)
    abs_ = path.resolve().as_posix()
    cls = args.use_class
    atype = args.asset_type or asset_type_of(path)
    if atype is None:
        print(f"REFUSED: cannot tell the asset type of {path.suffix!r}; pass --asset-type "
              f"({', '.join(ASSET_TYPES)})")
        return 3
    if cls in (COPY, FACTS):
        detected, tokens = classify("VERIFIED", args.licence)
        if not tokens:
            print(f"REFUSED: licence {args.licence!r} names no recognised open licence; "
                  f"use-class {cls} needs one (use reference, or ai_fenced for generated art)")
            return 3
        if RESTRICTIVENESS[detected] > RESTRICTIVENESS[cls]:
            print(f"REFUSED: licence {args.licence!r} reads as {detected}; use-class {cls} is "
                  "less restrictive")
            return 3
    runtime_ok = bool(args.runtime_ok)
    try:
        check_runtime_ok(str(path), cls, runtime_ok)
    except ValueError as exc:
        print(f"REFUSED: {exc}")
        return 3
    docs_dir = store / "docs"
    db = open_db(store / "library.sqlite")
    row = db.execute("SELECT slug FROM docs WHERE source_abs = ?", (abs_,)).fetchone()
    slug = row[0] if row else (
        f"asset-{slug_base(path.name)[:50]}-{hashlib.sha1(abs_.encode('utf-8')).hexdigest()[:8]}"
    )
    prior = read_meta(docs_dir, slug) or {}
    exists = path.is_file()
    sha = sha256_file(path) if exists else None
    if not exists:
        print(f"WARN {path} does not exist on disk; recorded without a sha256")
    evidence = (
        {"source": "asset add", "text": args.evidence_text, "page": args.evidence_page}
        if args.evidence_text else None
    )
    verdict = ("VERIFIED" if args.evidence_text else
               "INFERRED" if cls in (COPY, FACTS) else "UNVERIFIED")
    licences = detect_licences(args.licence)
    read_at = now_utc()
    record = {
        "read_at": read_at, "verdict": verdict, "licences": licences, "use_class": cls,
        "evidence": evidence, "source_sha256": sha, "basis": "asset-add",
        "licence": args.licence, "source_url": args.source_url,
    }
    history = [*prior.get("licence_history", []), record]
    meta = {
        "schema": SCHEMA, "tool_version": TOOL_VERSION, "path": path.as_posix(),
        "source_path": abs_, "source_root": "(asset)", "kind": "asset", "asset_type": atype,
        "slug": slug, "sha256": sha, "bytes": path.stat().st_size if exists else None,
        "source_url": args.source_url, "licence": args.licence, "publisher": args.publisher,
        "title": None, "author": None, "creator": None, "verdict": verdict, "note": args.licence,
        "licences": licences, "use_class": cls, "evidence": evidence, "credit": None,
        "runtime_ok": runtime_ok, "marker": marker_for(cls), "marked_pages": 0,
        "fence": "free builds only; replace or disclose before any paid build"
        if cls == AI_FENCED else None,
        "pages": 0, "page_class_ranges": [], "needs_ocr": False, "empty_pages": [],
        "chars_raw": {"total": 0}, "ingested_at": read_at, "licence_history": history,
        "licence_read_at": read_at, "warnings": [],
    }
    (docs_dir / slug).mkdir(parents=True, exist_ok=True)
    (docs_dir / slug / "meta.json").write_text(
        json.dumps(meta, indent=1, ensure_ascii=False), encoding="utf-8"
    )
    upsert_doc(db, meta)
    db.commit()
    db.close()
    log_event(store, {"event": "asset-add", "doc_id": slug, "asset_type": atype,
                      "source_path": abs_, "source_url": args.source_url, "record": record,
                      "publisher": args.publisher, "runtime_ok": runtime_ok})
    print(f"ASSET {slug} type={atype} class={cls} runtime_ok={str(runtime_ok).lower()} "
          f"licence_history={len(history)}")
    return 0


def print_extraction_status(store: Path) -> None:
    """Counts of tables (unique roll tables by class and coverage), blocks (unique, by kind and
    class) and generator procedures."""
    tables = load_tables(store)
    if tables is None:
        print("tables.ndjson: absent (run `tables`)")
    else:
        roll = [t for t in tables if t["kind"] == "roll"]
        uniq = [t for t in roll if not t.get("dup_of")]
        print(f"tables.ndjson: roll={len(roll)} unique={len(uniq)} "
              f"keyed={sum(1 for t in tables if t['kind'] == 'keyed')} "
              f"duplicates={len(roll) - len(uniq)}")
        for cls in CLASSES:
            mine = [t for t in uniq if t["use_class"] == cls]
            print(f"tables class {cls}: unique={len(mine)} "
                  f"complete={sum(1 for t in mine if t['coverage'] == 'complete')} "
                  f"partial={sum(1 for t in mine if t['coverage'] == 'partial')} "
                  f"runtime_ok={sum(1 for t in mine if t['runtime_ok'])}")
    blocks = read_ndjson(store / BLOCKS_FILE)
    if blocks is None:
        print("blocks.ndjson: absent (run `blocks`)")
    else:
        uniq_b = [b for b in blocks if not b.get("dup_of")]
        print(f"blocks.ndjson: total={len(blocks)} unique={len(uniq_b)}")
        for kind in BLOCK_KINDS:
            parts = " ".join(
                f"{cls}={sum(1 for b in uniq_b if b['kind'] == kind and b['use_class'] == cls)}"
                for cls in CLASSES)
            print(f"blocks kind {kind}: {parts}")
    try:
        procs = load_procedures(DEFAULT_PROCEDURES)
        print(f"procedures: {len(procs)} ({', '.join(sorted(procs))})")
    except (OSError, ValueError, KeyError):
        print("procedures: procedures.json unreadable")


def dir_size(path: Path) -> int:
    total = 0
    for dirpath, _dirs, names in os.walk(path):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(dirpath, n))
            except OSError:
                pass
    return total


def cmd_status(args: argparse.Namespace) -> int:
    store = Path(args.store)
    db = open_ro(store)
    if db is None:
        return 2
    docs, pages, chars, ocr = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(page_count),0), COALESCE(SUM(chars_raw),0), "
        "COALESCE(SUM(needs_ocr),0) FROM docs WHERE kind != 'asset'"
    ).fetchone()
    print(f"store: {store}")
    print(f"docs={docs} pages={pages} chars={chars} needs_ocr={ocr}")
    for cls in CLASSES:
        n_docs = db.execute(
            "SELECT COUNT(*) FROM docs WHERE kind != 'asset' AND use_class = ?", (cls,)
        ).fetchone()[0]
        n_pages = db.execute(
            "SELECT COUNT(*) FROM pages WHERE mode = 'raw' AND cls = ?", (cls,)
        ).fetchone()[0]
        print(f"class {cls}: docs={n_docs} pages={n_pages}")
    for verdict, n in db.execute(
        "SELECT verdict, COUNT(*) FROM docs WHERE kind != 'asset' GROUP BY verdict"
    ):
        print(f"verdict {verdict}: docs={n}")
    rt_docs = db.execute(
        "SELECT COUNT(*) FROM docs WHERE kind != 'asset' AND runtime_ok = 1"
    ).fetchone()[0]
    with_pub = db.execute(
        "SELECT COUNT(*) FROM docs WHERE kind != 'asset' AND publisher IS NOT NULL"
    ).fetchone()[0]
    pubs = db.execute(
        "SELECT COUNT(DISTINCT publisher) FROM docs WHERE kind != 'asset'"
    ).fetchone()[0]
    print(f"runtime_ok docs={rt_docs} docs_with_publisher={with_pub} distinct_publishers={pubs}")
    for cls in ASSET_CLASSES:
        n = db.execute(
            "SELECT COUNT(*) FROM docs WHERE kind = 'asset' AND use_class = ?", (cls,)
        ).fetchone()[0]
        print(f"asset class {cls}: assets={n}")
    names = load_names(store)
    if names is None:
        print("names.ndjson: absent (run `names`)")
    else:
        by = collections.Counter(r["status"] for r in names)
        print(f"names.ndjson: rows={len(names)} open={by['open']} contested={by['contested']} "
              f"banned={by['banned']} computed_at={names[0]['computed_at'] if names else None}")
    print_extraction_status(store)
    counts: dict[str, int] = {}
    bad = 0
    last_ingest = None
    log = store / "provenance.ndjson"
    if log.is_file():
        for line in log.read_text(encoding="utf-8").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                bad += 1
                continue
            counts[ev.get("event", "?")] = counts.get(ev.get("event", "?"), 0) + 1
            if ev.get("event") == "ingest":
                last_ingest = ev.get("at")
    print(f"provenance.ndjson: {counts or 'empty'} unparseable_lines={bad} "
          f"last_ingest={last_ingest}")
    print(f"size_on_disk_bytes={dir_size(store)}")
    return 0


# --------------------------------------------------------------------------- tables, roll

TABLES_FILE = "tables.ndjson"
TABLES_META = "tables.meta.json"
BLOCKS_FILE = "blocks.ndjson"
BLOCKS_META = "blocks.meta.json"
TEXT_TABLE_EXT = {".md": "pipe", ".qmd": "pipe", ".txt": "pipe", ".html": "html", ".htm": "html"}
# A Quarto project renders every .qmd to docs/*.html: those html files repeat the .qmd tables.
RENDERED_DIR = "docs"


def read_page_body(store: Path, meta: dict, mode: str, page: int) -> str | None:
    """Page text without the marker line, or None when the page file is missing."""
    width = max(4, len(str(meta["pages"])))
    f = store / "docs" / meta["slug"] / mode / f"{page:0{width}d}.txt"
    try:
        text = f.read_text(encoding="utf-8")
    except OSError:
        return None
    if text.startswith(MARKER + "\n"):
        text = text[len(MARKER) + 1:]
    return text


def is_rendered_duplicate(meta: dict) -> bool:
    """An html file under docs/ beside a Quarto project's _quarto.yml: a rendering of the .qmd
    sources, which are extracted themselves."""
    p = Path(meta["source_path"])
    return (
        p.suffix.lower() in (".html", ".htm") and p.parent.name == RENDERED_DIR
        and (p.parent.parent / "_quarto.yml").is_file()
    )


def outline_section(outline: list[dict], page: int) -> str | None:
    """The deepest PDF bookmark title at or before `page` (the last one listed on that page)."""
    best = None
    for e in outline:
        if e.get("page") and e["page"] <= page:
            best = e["title"]
    return best


def load_outline(store: Path, slug: str) -> list[dict]:
    try:
        return json.loads((store / "docs" / slug / "outline.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def doc_tables(store: Path, meta: dict) -> tuple[list[dict], dict, str]:
    """Detect the tables of one extracted document. Returns (tables, skip counts, reason the
    document was not scanned or "")."""
    slug = meta["slug"]
    skipped: dict[str, int] = {}
    if meta["kind"] == "asset":
        return [], skipped, "asset"
    ext = Path(meta["path"]).suffix.lower()
    out: list[dict] = []
    if meta["kind"] == "pdf":
        outline = load_outline(store, slug)
        scans = [(n, read_page_body(store, meta, "layout", n)) for n in range(1, meta["pages"] + 1)]
        mode = "layout"
    else:
        if is_rendered_duplicate(meta):
            return [], skipped, "rendered duplicate of the .qmd sources"
        outline = []
        mode = TEXT_TABLE_EXT.get(ext)
        if mode is None:
            return [], skipped, f"extension {ext}"
        scans = [(1, read_page_body(store, meta, "raw", 1))]
    stamp = now_utc()
    for page, text in scans:
        if not text or not text.strip():
            continue
        cls = (class_of_page(meta, page) or {"class": REFERENCE})["class"]
        if mode == "layout":
            raws, sk = tb.detect_layout(text)
            raws += tb.detect_treasure_layout(text)
            for k, v in sk.items():
                skipped[k] = skipped.get(k, 0) + v
        elif mode == "pipe":
            raws = tb.detect_pipe(text)
        else:
            raws = tb.detect_html(text)
        section = outline_section(outline, page) if outline else None
        for idx, raw in enumerate(raws, 1):
            t = tb.finish(raw)
            title_source = "caption" if raw.get("label") or raw.get("title") else "none"
            if not t.get("title") and (t.get("section") or section):
                t["title"] = t.get("section") or section
                title_source = "section"
            t.pop("_strip", None)
            t.update({
                "id": f"{slug}:p{page}:t{idx}", "doc": slug, "page": page, "index": idx,
                "title_source": title_source,
                "section": t.get("section") or section,
                "use_class": cls,
                "runtime_ok": bool(meta.get("runtime_ok")) and cls != REFERENCE,
                "marker": MARKER if cls == REFERENCE else None,
                "source": f"source: {slug} p{page}",
                "publisher": meta.get("publisher"),
                "extracted_at": stamp,
            })
            out.append(t)
    return out, skipped, ""


def table_text_sha(t: dict) -> str:
    rows = [(r.get("lo"), r.get("hi"), " ".join(r["text"].lower().split())) for r in t["rows"]] \
        if t["kind"] == "roll" else [(r["key"], " ".join(c.lower() for c in r["cells"]))
                                     for r in t["rows"]]
    return hashlib.sha256(json.dumps([t.get("die"), rows], ensure_ascii=False).encode()).hexdigest()


def mark_duplicates(tables: list[dict], doc_kind: dict[str, str]) -> None:
    """Flag a table identical to an earlier one (class copy first, then facts, then reference;
    text sources before PDFs) with dup_of=<id of the first>."""
    order = sorted(
        range(len(tables)),
        key=lambda i: (RESTRICTIVENESS[tables[i]["use_class"]],
                       0 if doc_kind[tables[i]["doc"]] != "pdf" else 1, tables[i]["doc"],
                       tables[i]["page"], tables[i]["index"]),
    )
    first: dict[str, str] = {}
    for i in order:
        t = tables[i]
        t["text_sha256"] = table_text_sha(t)
        t["dup_of"] = None
        if len(t["rows"]) >= 3:
            key = t["text_sha256"]
            if key in first:
                t["dup_of"] = first[key]
            else:
                first[key] = t["id"]


def write_ndjson(path: Path, rows: list[dict]) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def read_ndjson(path: Path) -> list[dict] | None:
    if not path.is_file():
        return None
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def load_tables(store: Path) -> list[dict] | None:
    return read_ndjson(store / TABLES_FILE)


def table_filter(tables: list[dict], args) -> list[dict]:
    out = tables
    if getattr(args, "cls", None):
        out = [t for t in out if t["use_class"] == args.cls]
    if getattr(args, "doc", None):
        out = [t for t in out if args.doc in t["doc"]]
    if getattr(args, "complete", False):
        out = [t for t in out if t["coverage"] == "complete"]
    if getattr(args, "runtime", False):
        out = [t for t in out if t["runtime_ok"]]
    kind = getattr(args, "kind", "roll")
    out = [t for t in out if t["kind"] == kind]
    if not getattr(args, "dups", False):
        out = [t for t in out if not t.get("dup_of")]
    return out


def cmd_tables(args: argparse.Namespace) -> int:
    store = Path(args.store)
    if args.list:
        tables = load_tables(store)
        if tables is None:
            print(f"no {TABLES_FILE} in {store}; run `tables` first", file=sys.stderr)
            return 2
        rows = table_filter(tables, args)
        if args.sort == "size":
            rows = sorted(rows, key=lambda t: (-len(t["rows"]), t["id"]))
        if args.limit:
            rows = rows[: args.limit]
        for t in rows:
            pre = f"{MARKER}  " if t["marker"] else ""
            print(f"{pre}{t['id']}  [{t['use_class']}]  {t['die'] or '-'}  rows={len(t['rows'])}  "
                  f"{t['coverage']}  runtime={str(t['runtime_ok']).lower()}  "
                  f"{(t.get('title') or '(untitled)')[:70]}")
        print(f"TABLES listed={len(rows)}")
        return 0 if rows else 1
    db = open_ro(store)
    if db is None:
        return 2
    t0 = time.monotonic()
    slugs = [r[0] for r in db.execute("SELECT slug FROM docs WHERE kind != 'asset' ORDER BY slug")]
    if args.only:
        slugs = [s for s in slugs if args.only in s]
    tables: list[dict] = []
    skipped: dict[str, int] = {}
    skipped_docs: dict[str, str] = {}
    doc_kind: dict[str, str] = {}
    for slug in slugs:
        meta = read_meta(store / "docs", slug)
        if meta is None:
            continue
        doc_kind[slug] = meta["kind"]
        got, sk, why = doc_tables(store, meta)
        if why:
            skipped_docs[slug] = why
        for k, v in sk.items():
            skipped[k] = skipped.get(k, 0) + v
        tables += got
    mark_duplicates(tables, doc_kind)
    write_ndjson(store / TABLES_FILE, tables)
    summary = {
        "built_at": now_utc(), "tool_version": TOOL_VERSION, "docs_scanned": len(slugs),
        "docs_skipped": skipped_docs, "layout_skipped": skipped, "tables": len(tables),
    }
    (store / TABLES_META).write_text(json.dumps(summary, indent=1), encoding="utf-8")
    roll = [t for t in tables if t["kind"] == "roll"]
    uniq = [t for t in roll if not t["dup_of"]]
    print(f"TABLES file={store / TABLES_FILE} roll={len(roll)} unique_roll={len(uniq)} "
          f"keyed={sum(1 for t in tables if t['kind'] == 'keyed')} "
          f"complete={sum(1 for t in uniq if t['coverage'] == 'complete')} "
          f"partial={sum(1 for t in uniq if t['coverage'] == 'partial')} "
          f"layout_skipped={skipped} docs_skipped={len(skipped_docs)} "
          f"elapsed={time.monotonic() - t0:.1f}s")
    return 0


def find_table(tables: list[dict], ident: str) -> tuple[dict | None, list[str]]:
    for t in tables:
        if t["id"] == ident:
            return t, []
    like = [t["id"] for t in tables if ident in t["id"]]
    if len(like) == 1:
        return next(t for t in tables if t["id"] == like[0]), []
    return None, like[:10]


def to_oracle(t: dict) -> list[dict]:
    """The engine's OracleTable.from_config shape, one config per column of a multi-column
    table. An open end becomes -999 / 999. `dice` is the table's die: the engine reads only the
    sides, so a multi-die table (2d6) needs the host to roll the sum."""
    spec = tb.parse_die(t["die"]) if t.get("die") else None
    dice = f"{spec['n']}d{spec['sides']}" if spec else None
    cols = t.get("columns") or []
    multi = len(cols) > 1
    out = []
    for ci in range(len(cols) if multi else 1):
        rows = []
        for r in t["rows"]:
            rows.append({"low": -999 if r["lo"] is None else r["lo"],
                         "high": 999 if r["hi"] is None else r["hi"],
                         "result": r["cells"][ci] if multi else r["text"]})
        name = (t.get("title") or t["id"]) + (f" - {cols[ci]}" if multi else "")
        out.append({"name": name, "dice": dice, "sides": spec["sides"] if spec else None,
                    "id": t["id"] + (f"#{cols[ci]}" if multi else ""), "source": t["source"],
                    "use_class": t["use_class"], "runtime_ok": t["runtime_ok"], "rows": rows})
    return out


def cmd_table(args: argparse.Namespace) -> int:
    tables = load_tables(Path(args.store))
    if tables is None:
        print(f"no {TABLES_FILE} in {args.store}; run `tables` first", file=sys.stderr)
        return 2
    t, cands = find_table(tables, args.id)
    if t is None:
        print(f"no unique table for {args.id!r}; candidates: {cands}", file=sys.stderr)
        return 2
    if args.runtime and not t["runtime_ok"]:
        print(f"REFUSED: {t['id']} is not runtime_ok (class {t['use_class']})")
        return 3
    if args.oracle:
        print(json.dumps(to_oracle(t), indent=1, ensure_ascii=False))
        return 0
    pre = f"{MARKER}  " if t["marker"] else ""
    print(f"{pre}{t['id']}  [{t['use_class']}]  die={t['die']}  {t['coverage']}  "
          f"runtime_ok={str(t['runtime_ok']).lower()}")
    print(f"{pre}title: {t.get('title')}  section: {t.get('section')}  label: {t.get('label')}")
    print(f"{pre}{t['source']}  dup_of: {t.get('dup_of')}")
    if t["kind"] == "roll":
        print(f"{pre}columns: {t.get('columns')}  gaps: {t['gaps']}  overlaps: {t['overlaps']}")
        for r in t["rows"]:
            lo = "<" if r["lo"] is None else r["lo"]
            hi = ">" if r["hi"] is None else r["hi"]
            print(f"{pre}{lo}-{hi}: {r['text']}")
    else:
        print(f"{pre}columns: {t['columns']}")
        for r in t["rows"]:
            print(f"{pre}{r['key']}: {' | '.join(r['cells'])}")
    return 0


def cmd_roll(args: argparse.Namespace) -> int:
    tables = load_tables(Path(args.store))
    if tables is None:
        print(f"no {TABLES_FILE} in {args.store}; run `tables` first", file=sys.stderr)
        return 2
    t, cands = find_table(tables, args.id)
    if t is None:
        print(f"no unique table for {args.id!r}; candidates: {cands}", file=sys.stderr)
        return 2
    try:
        res = roll_checked(t, args.runtime, random.Random(args.seed), args.column, args.die,
                           args.modifier)
    except tb.RollError as exc:
        print(f"{MARKER + '  ' if t['marker'] and not args.runtime else ''}REFUSED "
              f"[{exc.code}]: {exc}")
        return 3
    if args.json:
        print(json.dumps({**res, "table": t["id"], "source": t["source"],
                          "marker": t["marker"]}, ensure_ascii=False))
        return 0
    if t["marker"]:
        print(MARKER)
    print(f"{t['id']} {res['die']} rolled {res['roll']}"
          f"{' (adjusted ' + str(res['adjusted']) + ')' if res['adjusted'] != res['roll'] else ''}"
          f" -> {res['text']}")
    print(t["source"])
    return 0


def roll_checked(t: dict, runtime: bool, rng, column=None, die=None, modifier=0) -> dict:
    """The runtime rule in one place: with runtime=True a table that is not runtime_ok, or that
    sits on a reference page, is refused before any die is rolled."""
    if runtime and (not t["runtime_ok"] or t["use_class"] == REFERENCE):
        raise tb.RollError(
            "runtime", f"{t['id']} is {t['use_class']}-class and runtime_ok="
                       f"{str(t['runtime_ok']).lower()}; refused under --runtime")
    return tb.roll_table(t, rng, column=column, die=die, modifier=modifier)


# --------------------------------------------------------------------------- blocks

# Structured sources beside the extracted documents of a mirror: file name -> kind, and the
# stem of the sibling document that stands in for it in the source tag (the json itself is not
# a store document).
JSON_SOURCES = {
    "monsters.json": ("monster", "monstersall"),
    "equipment.json": ("item", "equipment"),
}
BLOCK_KINDS = ("monster", "class", "item")


def _block_base(meta: dict, page: int, cls: str, stamp: str) -> dict:
    return {
        "doc": meta["slug"], "page": page, "use_class": cls,
        "runtime_ok": bool(meta.get("runtime_ok")) and cls != REFERENCE,
        "marker": MARKER if cls == REFERENCE else None,
        "source": f"source: {meta['slug']} p{page}", "publisher": meta.get("publisher"),
        "extracted_at": stamp,
    }


def doc_blocks(store: Path, meta: dict, stamp: str) -> tuple[list[dict], dict]:
    """Stat blocks of one extracted document (layout text for a PDF, raw text for markdown)."""
    out: list[dict] = []
    counts = {"dd_name_unresolved": 0}
    if meta["kind"] == "pdf":
        for page in range(1, meta["pages"] + 1):
            text = read_page_body(store, meta, "layout", page)
            if not text or ("Armor Class:" not in text and "Type:" not in text):
                continue
            cls = (class_of_page(meta, page) or {"class": REFERENCE})["class"]
            found = []
            for r in bl.parse_bfrpg_layout(text):
                found.append((bl.monster_from_fields(r["name"], r["fields"], "bfrpg"), r,
                              "bfrpg-layout"))
            dd, unresolved = bl.parse_dd_layout(text)
            counts["dd_name_unresolved"] += unresolved
            for r in dd:
                found.append((bl.monster_from_fields(r["name"], r["fields"], "dd"), r,
                              "dd-layout"))
            for n, (rec, r, style) in enumerate(found, 1):
                rec.update(_block_base(meta, page, cls, stamp))
                rec.update({"kind": "monster", "style": style, "line": r["line"],
                            "id": f"{meta['slug']}:p{page}:m{n}"})
                out.append(rec)
    elif Path(meta["path"]).suffix.lower() in (".md", ".qmd"):
        text = read_page_body(store, meta, "raw", 1)
        if text and "Exp. Points" in text:
            cls = (class_of_page(meta, 1) or {"class": REFERENCE})["class"]
            for n, rec in enumerate(bl.parse_classes_qmd(text), 1):
                rec.update(_block_base(meta, 1, cls, stamp))
                rec.update({"kind": "class", "style": "bfrpg-qmd", "line": None,
                            "id": f"{meta['slug']}:p1:c{n}"})
                out.append(rec)
    return out, counts


def json_blocks(store: Path, db: sqlite3.Connection, stamp: str) -> list[dict]:
    """monsters.json and equipment.json beside extracted documents. The block carries the file
    path and its sha256; its class and runtime_ok are those of the sibling document named in
    JSON_SOURCES, so the licence verdict is the mirror's."""
    out: list[dict] = []
    rows = db.execute("SELECT slug, source_abs FROM docs WHERE kind != 'asset'").fetchall()
    dirs: dict[str, list[str]] = {}
    for slug, src in rows:
        dirs.setdefault(str(Path(src).parent), []).append(slug)
    for d, slugs in sorted(dirs.items()):
        for fname, (kind, stem) in JSON_SOURCES.items():
            f = Path(d) / fname
            if not f.is_file():
                continue
            sib = next((s for s in sorted(slugs) if stem in s), None) or sorted(slugs)[0]
            meta = read_meta(store / "docs", sib)
            if meta is None or is_rendered_duplicate(meta) or Path(d).name == RENDERED_DIR:
                continue
            cls = (class_of_page(meta, 1) or {"class": REFERENCE})["class"]
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            recs = [bl.monster_from_json(e) for e in data] if kind == "monster" \
                else bl.items_from_json(data)
            sha = sha256_file(f)
            for n, rec in enumerate(recs, 1):
                rec.update(_block_base(meta, 1, cls, stamp))
                rec.update({"kind": kind, "style": "bfrpg-json", "line": None,
                            "id": f"{sib}:{Path(fname).stem}:{kind[0]}{n}",
                            "source_file": f.as_posix(), "source_sha256": sha,
                            "source": f"source: {sib} p1 ({fname} #{n})"})
                out.append(rec)
    return out


def block_key(b: dict) -> str:
    name = re.sub(r"[^a-z0-9]+", " ", (b.get("name") or "").lower()).strip()
    sig = [b.get(k) for k in ("ac", "hd", "xp", "damage", "cost_gp", "weight")]
    return json.dumps([b["kind"], name, sig], ensure_ascii=False)


def mark_block_duplicates(blocks: list[dict]) -> None:
    """dup_of=<id of the first> for a block with the same kind, name and key stats as an earlier
    one (copy first, then facts, then reference; structured json before layout text)."""
    order = sorted(
        range(len(blocks)),
        key=lambda i: (RESTRICTIVENESS[blocks[i]["use_class"]],
                       0 if blocks[i]["style"] in ("bfrpg-json", "bfrpg-qmd") else 1,
                       blocks[i]["doc"], blocks[i]["page"], blocks[i]["id"]),
    )
    first: dict[str, str] = {}
    for i in order:
        b = blocks[i]
        key = block_key(b)
        b["dup_of"] = first.get(key)
        first.setdefault(key, b["id"])


def cmd_blocks(args: argparse.Namespace) -> int:
    store = Path(args.store)
    if args.list:
        blocks = read_ndjson(store / BLOCKS_FILE)
        if blocks is None:
            print(f"no {BLOCKS_FILE} in {store}; run `blocks` first", file=sys.stderr)
            return 2
        rows = blocks
        if args.kind:
            rows = [b for b in rows if b["kind"] == args.kind]
        if args.cls:
            rows = [b for b in rows if b["use_class"] == args.cls]
        if args.runtime:
            rows = [b for b in rows if b["runtime_ok"]]
        if args.doc:
            rows = [b for b in rows if args.doc in b["doc"]]
        if args.name:
            rows = [b for b in rows if args.name.lower() in (b.get("name") or "").lower()]
        if not args.dups:
            rows = [b for b in rows if not b.get("dup_of")]
        if args.limit:
            rows = rows[: args.limit]
        for b in rows:
            pre = f"{MARKER}  " if b["marker"] else ""
            print(f"{pre}{b['id']}  [{b['use_class']}]  {b['kind']}  {b.get('name')}  "
                  f"runtime={str(b['runtime_ok']).lower()}  missing={len(b['missing'])}")
        print(f"BLOCKS listed={len(rows)}")
        return 0 if rows else 1
    db = open_ro(store)
    if db is None:
        return 2
    t0 = time.monotonic()
    stamp = now_utc()
    blocks: list[dict] = []
    counts: dict[str, int] = {"dd_name_unresolved": 0}
    slugs = [r[0] for r in db.execute("SELECT slug FROM docs WHERE kind != 'asset' ORDER BY slug")]
    for slug in slugs:
        meta = read_meta(store / "docs", slug)
        if meta is None or is_rendered_duplicate(meta):
            continue
        got, c = doc_blocks(store, meta, stamp)
        blocks += got
        for k, v in c.items():
            counts[k] = counts.get(k, 0) + v
    blocks += json_blocks(store, db, stamp)
    mark_block_duplicates(blocks)
    write_ndjson(store / BLOCKS_FILE, blocks)
    uniq = [b for b in blocks if not b["dup_of"]]
    by = collections.Counter((b["kind"], b["use_class"]) for b in uniq)
    (store / BLOCKS_META).write_text(json.dumps({
        "built_at": stamp, "tool_version": TOOL_VERSION, "blocks": len(blocks),
        "unique": len(uniq), "counts": counts,
        "by_kind_class": {f"{k}/{c}": n for (k, c), n in sorted(by.items())}}, indent=1),
        encoding="utf-8")
    print(f"BLOCKS file={store / BLOCKS_FILE} total={len(blocks)} unique={len(uniq)} "
          + " ".join(f"{k}/{c}={n}" for (k, c), n in sorted(by.items()))
          + f" {counts} elapsed={time.monotonic() - t0:.1f}s")
    return 0


def cmd_block(args: argparse.Namespace) -> int:
    blocks = read_ndjson(Path(args.store) / BLOCKS_FILE)
    if blocks is None:
        print(f"no {BLOCKS_FILE} in {args.store}; run `blocks` first", file=sys.stderr)
        return 2
    hit = [b for b in blocks if b["id"] == args.id] or [b for b in blocks if args.id in b["id"]]
    if len(hit) != 1:
        print(f"no unique block for {args.id!r}; candidates: {[b['id'] for b in hit[:10]]}",
              file=sys.stderr)
        return 2
    b = hit[0]
    if args.runtime and (not b["runtime_ok"] or b["use_class"] == REFERENCE):
        print(f"REFUSED: {b['id']} is {b['use_class']}-class, runtime_ok={b['runtime_ok']}")
        return 3
    if b["marker"]:
        print(MARKER)
    print(json.dumps(b, indent=1, ensure_ascii=False))
    return 0


# --------------------------------------------------------------------------- generate

DEFAULT_PROCEDURES = Path(__file__).resolve().parent / "procedures.json"


def load_procedures(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["procedures"]


def cmd_generate(args: argparse.Namespace) -> int:
    store = Path(args.store)
    try:
        procs = load_procedures(Path(args.procedures))
    except (OSError, ValueError, KeyError) as exc:
        print(f"SETUP FAIL procedures: {exc}")
        return 2
    proc = procs.get(args.procedure)
    if proc is None:
        print(f"no procedure {args.procedure!r}; available: {sorted(procs)}", file=sys.stderr)
        return 2
    values = {"level": args.level, "type": args.type}
    missing = [a for a in proc["args"] if values.get(a) is None]
    if missing:
        print(f"REFUSED: procedure {args.procedure} needs --{', --'.join(missing)}")
        return 3
    tables = load_tables(store)
    blocks = read_ndjson(store / BLOCKS_FILE)
    if tables is None or blocks is None:
        print(f"no {TABLES_FILE} / {BLOCKS_FILE} in {store}; run `tables` and `blocks` first",
              file=sys.stderr)
        return 2
    db = open_ro(store)
    if db is None:
        return 2
    docs = {slug: {"use_class": cls, "runtime_ok": bool(rt)} for slug, cls, rt in db.execute(
        "SELECT slug, use_class, runtime_ok FROM docs WHERE kind != 'asset'")}
    out = gen.run_procedure(proc, {a: values[a] for a in proc["args"]}, tables, blocks, docs,
                            args.seed, args.runtime, Path(args.studio_root))
    print(json.dumps(out, indent=1, ensure_ascii=False))
    return 0 if out["complete"] else 1


# --------------------------------------------------------------------------- topics


def topic_words(text: str) -> list[str]:
    """Lower-case words of 3+ letters, stop words and conjunctions dropped, each once."""
    return list(dict.fromkeys(w for w in norm_tokens(text) if len(w) > 2
                              and w not in _STOP_WORDS and w not in ("and", "for", "but", "not")))


def topic_key(word: str) -> str:
    """A topic word without its trailing s: a plural and its singular are one topic."""
    return word.rstrip("s") or word


def markdown_headings(text: str) -> list[str]:
    """ATX heading titles outside fenced code; an attribute block and closing hashes dropped."""
    fence = chr(96) * 3
    out = []
    in_code = False
    for line in text.splitlines():
        if line.strip().startswith((fence, "~~~")):
            in_code = not in_code
            continue
        rest = line.rstrip().lstrip("#")
        hashes = len(line.rstrip()) - len(rest)
        if in_code or not 1 <= hashes <= 6 or not rest.startswith(" "):
            continue
        title = rest.split(" {")[0].strip().rstrip("#").strip()
        if title:
            out.append(title)
    return out


def html_headings(text: str) -> list[str]:
    """The h1-h6 element texts, inner tags and entities removed."""
    out = []
    for m in re.finditer("<h[1-6][^>]*>(.*?)</h[1-6]>", text, re.IGNORECASE | re.DOTALL):
        title = " ".join(re.sub("<[^>]+>|&[#0-9A-Za-z]+;", " ", m.group(1)).split())
        if title:
            out.append(title)
    return out


def doc_headings(store: Path, meta: dict) -> list[dict]:
    """{doc, page, cls, title} per heading: PDF bookmarks (never page text) or text headings."""
    slug = meta["slug"]
    if meta["kind"] == "pdf":
        found = [(e.get("page"), e.get("title")) for e in load_outline(store, slug)]
    elif meta["kind"] != "text" or is_rendered_duplicate(meta):
        return []
    else:
        text = read_page_body(store, meta, "raw", 1) or ""
        is_html = Path(meta["path"]).suffix.lower() in (".html", ".htm")
        titles = html_headings(text) if is_html else markdown_headings(text)
        found = [(1, t) for t in titles]
    out = []
    for page, title in found:
        title = " ".join(str(title or "").split())
        rg = class_of_page(meta, page) if isinstance(page, int) else None
        if title and rg:
            out.append({"doc": slug, "page": page, "cls": rg["class"], "title": title})
    return out


def cmd_topics(args: argparse.Namespace) -> int:
    store = Path(args.store)
    db = open_ro(store)
    if db is None:
        return 2
    entries: list[dict] = []
    for (slug,) in db.execute("SELECT slug FROM docs WHERE kind != 'asset' ORDER BY slug"):
        meta = read_meta(store / "docs", slug)
        if meta is not None and (not args.doc or args.doc in slug):
            entries += [e for e in doc_headings(store, meta)
                        if not args.cls or e["cls"] == args.cls]
    if args.topic:
        want = [topic_key(w) for w in topic_words(" ".join(args.topic))]
        hits = [e for e in entries if want and set(want) <= {
            topic_key(w) for w in topic_words(e["title"])}]
        hits.sort(key=lambda e: (RESTRICTIVENESS[e["cls"]], e["doc"], e["page"]))
        for e in hits[: args.limit or None]:
            print(f"{result_prefix(e['cls'])}{e['doc']}  p.{e['page']}  [{e['cls']}]  "
                  f"{e['title']}")
        print(f"TOPICS topic={' '.join(args.topic)!r} headings={len(hits)} "
              f"docs={len({e['doc'] for e in hits})}")
        return 0 if hits else 1
    docs_of: dict[str, set] = {}
    forms: dict[str, collections.Counter] = {}
    for e in entries:
        for w in topic_words(e["title"]):
            docs_of.setdefault(topic_key(w), set()).add(e["doc"])
            forms.setdefault(topic_key(w), collections.Counter())[w] += 1
    keys = sorted(docs_of, key=lambda k: (-len(docs_of[k]), k))
    for k in keys[: args.limit or None]:
        print(f"{forms[k].most_common(1)[0][0]}  docs={len(docs_of[k])}  "
              f"headings={sum(forms[k].values())}")
    print(f"TOPICS topics={len(keys)} headings={len(entries)} "
          f"docs={len({e['doc'] for e in entries})}")
    return 0 if keys else 1


# --------------------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="spellbook",
        description="Licence-aware extraction, search and citation of game sources.",
    )
    ap.add_argument("--store", default=DEFAULT_STORE, help="store dir (default %(default)s)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name: str, help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_, description=help_)
        p.add_argument("--store", default=argparse.SUPPRESS, help="store dir")
        return p

    p = add("ingest", "extract a local file, folder or git checkout (local paths only: a "
                      "download needs the owner's approval per file, so URLs are refused)")
    p.add_argument("path", help="a file, a folder, or a local git checkout")
    p.add_argument("--catalog-ref", default="origin/master",
                   help="git ref holding the licence catalog (default %(default)s)")
    p.add_argument("--catalog-path", default=CATALOG_PATH, help="catalog path inside the ref")
    p.add_argument("--catalog-file", default=None, help="read the catalog from a file, not git")
    p.add_argument("--no-catalog", action="store_true",
                   help="no catalog: every source is UNVERIFIED unless an override says otherwise")
    p.add_argument("--ops-repo", default=None, help="repo for git show (default: this checkout)")
    p.add_argument("--overrides", default=str(DEFAULT_OVERRIDES),
                   help="per-document overrides data file (default %(default)s)")
    p.add_argument("--force", action="store_true", help="re-extract unchanged documents")
    p.add_argument("--only", default=None, help="extract only paths containing this substring")
    p.add_argument("--jobs", type=int, default=8, help="worker threads (default %(default)s)")

    p = add("search", "full-text search; reference-class results start with the marker")
    p.add_argument("query", help="FTS5 query (words ANDed; \"a phrase\"; prefix*)")
    p.add_argument("--doc", default=None, help="only documents whose slug or path contains this")
    p.add_argument("--class", dest="cls", choices=CLASSES, default=None, help="only this class")
    p.add_argument("--mode", choices=("raw", "layout"), default="raw")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--runtime", action="store_true",
                   help="drop results from documents that are not runtime_ok, and reference pages")

    p = add("show", "print a document's record and licence history, or one page of it")
    p.add_argument("doc", help="slug, or a substring that names one document")
    p.add_argument("page", nargs="?", type=int, default=None, help="page number")
    p.add_argument("--mode", choices=("raw", "layout"), default="raw")
    p.add_argument("--runtime", action="store_true",
                   help="exit 1 instead of showing a document or page that is not runtime_ok")

    p = add("cite", "record that material from a page went into a product file")
    p.add_argument("--doc", required=True)
    p.add_argument("--page", required=True, type=int)
    p.add_argument("--into", required=True, help="the product path the material went into")
    p.add_argument("--use", required=True, choices=CITE_USES,
                   help="copy needs a copy-class page; facts a copy or facts page; a reference "
                        "page takes idea only")
    p.add_argument("--note", default=None, help="what was taken (required for idea)")
    p.add_argument("--quote", default=None,
                   help="the exact text taken (must occur verbatim on the page); its sha256 is "
                        "logged, else the sha256 of the whole page")

    p = add("names", "build the kept list of banned, contested and open names from the "
                     "extracted pages, into names.ndjson in the store")
    p.add_argument("--overrides", default=str(DEFAULT_OVERRIDES),
                   help="overrides file; its top-level rulings are written onto the rows "
                        "(default %(default)s)")

    p = add("lint", "scan a tree (game data, yaml, gd, md) for the kept list of banned names "
                    "(the seed names in overrides.json): prints file:line:name, exit 1 on any "
                    "banned hit; contested names are warnings")
    p.add_argument("path", help="a file or a folder")
    p.add_argument("--candidates", action="store_true",
                   help="also print hits on auto-found names as REVIEW lines (never exit 1): "
                        "candidates for the kept list, not part of it")
    p.add_argument("--overrides", default=str(DEFAULT_OVERRIDES),
                   help="overrides file, read only to warn when its rulings differ from the "
                        "rulings on names.ndjson (default %(default)s)")
    p.add_argument("--ext", action="append", default=None,
                   help=f"extension to scan, repeatable (default {' '.join(LINT_EXT)})")
    p.add_argument("--limit", type=int, default=0, help="print at most this many hits (0 = all)")

    p = add("asset", "record art, audio, fonts and models in the same ledger (records only; "
                     "no file is copied or fetched)")
    asub = p.add_subparsers(dest="asset_cmd", required=True)
    a = asub.add_parser("add", help="record one asset")
    a.add_argument("--store", default=argparse.SUPPRESS, help="store dir")
    a.add_argument("--path", required=True, help="where the asset file lives")
    a.add_argument("--source-url", required=True, help="where it came from (recorded, not fetched)")
    a.add_argument("--licence", required=True, help="the licence as stated by the source")
    a.add_argument("--use-class", required=True, choices=ASSET_CLASSES,
                   help="ai_fenced = generated art: free builds only, replace or disclose "
                        "before any paid build")
    a.add_argument("--publisher", default=None)
    a.add_argument("--asset-type", choices=tuple(ASSET_TYPES), default=None,
                   help="default: from the file extension")
    a.add_argument("--evidence-text", default=None, help="the quoted licence sentence")
    a.add_argument("--evidence-page", default=None, help="where the sentence was read")
    a.add_argument("--runtime-ok", action="store_true",
                   help="usable by the game runtime (never for a reference asset)")

    p = add("topics", "the topic index: words of PDF bookmarks and markdown or html headings, "
                      "never page text; with topic words, the headings that hold every one")
    p.add_argument("topic", nargs="*", help="topic words; a heading must hold every one")
    p.add_argument("--class", dest="cls", choices=CLASSES, default=None, help="only this class")
    p.add_argument("--doc", default=None, help="only documents whose slug contains this")
    p.add_argument("--limit", type=int, default=0, help="print at most this many (0 = all)")

    p = add("tables", "detect random tables in the extracted pages and write tables.ndjson; "
                      "with --list, list them")
    p.add_argument("--list", action="store_true", help="list tables.ndjson instead of building it")
    p.add_argument("--only", default=None, help="build: only documents whose slug contains this")
    p.add_argument("--class", dest="cls", choices=CLASSES, default=None)
    p.add_argument("--doc", default=None, help="only documents whose slug contains this")
    p.add_argument("--complete", action="store_true", help="only tables with complete coverage")
    p.add_argument("--runtime", action="store_true", help="only runtime_ok tables")
    p.add_argument("--kind", choices=("roll", "keyed"), default="roll")
    p.add_argument("--dups", action="store_true",
                   help="include tables identical to an earlier one (flagged dup_of)")
    p.add_argument("--sort", choices=("id", "size"), default="id")
    p.add_argument("--limit", type=int, default=0)

    p = add("table", "print one table (the marker first on a reference table)")
    p.add_argument("id", help="table id, or a substring that names one table")
    p.add_argument("--runtime", action="store_true", help="refuse (exit 3) a table not runtime_ok")
    p.add_argument("--oracle", action="store_true",
                   help="print the table(s) in the ai-gm-engine OracleTable.from_config shape")

    p = add("roll", "roll the die and print the row")
    p.add_argument("id", help="table id, or a substring that names one table")
    p.add_argument("--runtime", action="store_true",
                   help="refuse (exit 3) a table that is not runtime_ok or sits on a reference page")
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--column", default=None, help="a column of a multi-column table")
    p.add_argument("--die", default=None, help="the die, for a table that has none (2d6)")
    p.add_argument("--modifier", type=int, default=0, help="added to the roll")
    p.add_argument("--json", action="store_true")

    p = add("blocks", "extract stat blocks (monster, class, item) into blocks.ndjson; with "
                      "--list, list them")
    p.add_argument("--list", action="store_true")
    p.add_argument("--kind", choices=BLOCK_KINDS, default=None)
    p.add_argument("--class", dest="cls", choices=CLASSES, default=None)
    p.add_argument("--runtime", action="store_true", help="only runtime_ok blocks")
    p.add_argument("--doc", default=None)
    p.add_argument("--name", default=None, help="only names containing this")
    p.add_argument("--dups", action="store_true")
    p.add_argument("--limit", type=int, default=0)

    p = add("block", "print one stat block as json (the marker first on a reference block)")
    p.add_argument("id")
    p.add_argument("--runtime", action="store_true", help="refuse (exit 3) a non-runtime block")

    p = add("generate", "run a generator procedure (room, encounter, treasure) from copy and "
                        "facts tables and blocks; prints json with every roll and its source")
    p.add_argument("procedure", help="a name in procedures.json")
    p.add_argument("--level", type=int, default=None, help="dungeon level")
    p.add_argument("--type", default=None, help="treasure type letter")
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--runtime", action="store_true",
                   help="use runtime_ok sources only; a step with none is a gap")
    p.add_argument("--procedures", default=str(DEFAULT_PROCEDURES),
                   help="procedures data file (default %(default)s)")
    p.add_argument("--studio-root", default=DEFAULT_STUDIO_ROOT,
                   help="studio repo root for studio selectors (default %(default)s)")

    add("status", "what the store holds, by class, and what the provenance log holds")
    return ap


def main(argv: list[str] | None = None, backend=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    if args.cmd == "ingest":
        return ingest(args, backend=backend)
    if args.cmd == "asset":
        return cmd_asset_add(args)
    return {"search": cmd_search, "show": cmd_show, "cite": cmd_cite, "names": cmd_names,
            "lint": cmd_lint, "status": cmd_status, "tables": cmd_tables, "table": cmd_table,
            "roll": cmd_roll, "blocks": cmd_blocks, "block": cmd_block,
            "generate": cmd_generate, "topics": cmd_topics}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())

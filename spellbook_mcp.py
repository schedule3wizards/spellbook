"""spellbook_mcp.py -- the spellbook as an MCP server over stdio: read tools, plus cite where writing is on.

Each read tool runs one read command of tools/spellbook/spellbook.py (search, show, topics, tables --list,
table, roll, blocks --list, block, generate, lint, status) and returns its output unchanged, so every
licence-class marker the CLI prints reaches the model. `tables` and `blocks` run only with --list, so no index
is ever built. Arguments are checked before they reach the command line; a value that starts with "-" is
refused, so no tool can carry an extra flag.

The one write tool, spellbook_cite, is offered only when SPELLBOOK_MCP_WRITE=1, which Claude Code's
registration should set only for a trusted assistant; a shared or local-model chat should not. It records provenance through `spellbook
cite`, which enforces the licence: copy needs a copy page, facts a copy or facts page, a reference page takes
idea only with a note, and a quote must occur verbatim on the page. Nothing here ingests.

    python tools/spellbook/spellbook_mcp.py              serve
    python tools/spellbook/spellbook_mcp.py --self-test
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

CLI = Path(__file__).resolve().parent / "spellbook.py"
VERSION = "1.1.0"
WRITE = os.environ.get("SPELLBOOK_MCP_WRITE") == "1"
PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")
MAX_CHARS = 20000
CLASSES = ["copy", "facts", "reference"]
INSTRUCTIONS = (
    "The studio's licence-aware rules corpus (every game source you own, extracted and classed). Search before "
    "answering a rules question from memory, and cite the document and page. Licence classes: copy pages may be "
    "quoted verbatim; facts pages give numbers only, never their prose; reference pages (their results start with "
    "the marker) are for ideas only and are never copied into a product or game data. When book material goes "
    "into a product file, record it with spellbook_cite where that tool is offered. Ingesting is done through the "
    "command line.")


class ToolError(Exception):
    pass


def text(v, name, required=True):
    if v is None or v == "":
        if required:
            raise ToolError("%s is required" % name)
        return None
    if not isinstance(v, str) or v.startswith("-") or "\n" in v or len(v) > 300:
        raise ToolError("%s must be a plain string under 300 characters that does not start with '-'" % name)
    return v


def number(v, name, lo, hi):
    if v is None:
        return None
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise ToolError("%s must be an integer from %d to %d" % (name, lo, hi))
    return str(v)


def choice(v, name, options):
    if v is None:
        return None
    if v not in options:
        raise ToolError("%s must be one of %s" % (name, ", ".join(options)))
    return v


def build(tool, a):
    """The CLI argv for one tool call (without the interpreter and script), after every argument is checked."""
    opts = []

    def opt(flag, value):
        if value is not None:
            opts.extend([flag, value])

    def flag(on, name):
        if on:
            opts.append(name)

    if tool == "spellbook_search":
        opt("--class", choice(a.get("class"), "class", CLASSES))
        opt("--doc", text(a.get("doc"), "doc", False))
        opt("--limit", number(a.get("limit", 10), "limit", 1, 50))
        flag(a.get("runtime"), "--runtime")
        return ["search"] + opts + ["--", text(a.get("query"), "query")]
    if tool == "spellbook_show":
        page = number(a.get("page"), "page", 1, 100000)
        flag(a.get("runtime"), "--runtime")
        return ["show"] + opts + ["--", text(a.get("doc"), "doc")] + ([page] if page else [])
    if tool == "spellbook_topics":
        words = a.get("words") or []
        if not isinstance(words, list) or len(words) > 8:
            raise ToolError("words must be a list of at most 8 words")
        opt("--class", choice(a.get("class"), "class", CLASSES))
        opt("--doc", text(a.get("doc"), "doc", False))
        opt("--limit", number(a.get("limit", 30), "limit", 1, 200))
        return ["topics"] + opts + ["--"] + [text(w, "word") for w in words]
    if tool == "spellbook_tables":
        opt("--class", choice(a.get("class"), "class", CLASSES))
        opt("--doc", text(a.get("doc"), "doc", False))
        opt("--kind", choice(a.get("kind"), "kind", ["roll", "keyed"]))
        opt("--limit", number(a.get("limit", 40), "limit", 1, 300))
        flag(a.get("runtime"), "--runtime")
        flag(a.get("complete"), "--complete")
        return ["tables", "--list"] + opts
    if tool == "spellbook_table":
        flag(a.get("runtime"), "--runtime")
        return ["table"] + opts + ["--", text(a.get("id"), "id")]
    if tool == "spellbook_roll":
        opt("--seed", number(a.get("seed"), "seed", 0, 2 ** 31))
        opt("--column", text(a.get("column"), "column", False))
        opt("--die", text(a.get("die"), "die", False))
        opt("--modifier", number(a.get("modifier"), "modifier", -100, 100))
        flag(a.get("runtime"), "--runtime")
        return ["roll", "--json"] + opts + ["--", text(a.get("id"), "id")]
    if tool == "spellbook_blocks":
        opt("--kind", choice(a.get("kind"), "kind", ["monster", "class", "item"]))
        opt("--class", choice(a.get("class"), "class", CLASSES))
        opt("--doc", text(a.get("doc"), "doc", False))
        opt("--name", text(a.get("name"), "name", False))
        opt("--limit", number(a.get("limit", 40), "limit", 1, 300))
        flag(a.get("runtime"), "--runtime")
        return ["blocks", "--list"] + opts
    if tool == "spellbook_block":
        flag(a.get("runtime"), "--runtime")
        return ["block"] + opts + ["--", text(a.get("id"), "id")]
    if tool == "spellbook_generate":
        opt("--level", number(a.get("level"), "level", 1, 20))
        opt("--type", text(a.get("type"), "type", False))
        opt("--seed", number(a.get("seed"), "seed", 0, 2 ** 31))
        flag(a.get("runtime"), "--runtime")
        return ["generate"] + opts + ["--", text(a.get("procedure"), "procedure")]
    if tool == "spellbook_lint":
        path = text(a.get("path"), "path")
        if not Path(path).exists():
            raise ToolError("path does not exist on this PC: %s" % path)
        return ["lint", "--limit", "200", "--", path]
    if tool == "spellbook_cite":
        if not WRITE:
            raise ToolError("spellbook_cite is off here (SPELLBOOK_MCP_WRITE is not set)")
        quote = a.get("quote")
        if quote is not None and (not isinstance(quote, str) or not quote.strip() or len(quote) > 2000):
            raise ToolError("quote must be the exact text taken, 1 to 2000 characters")
        argv = ["cite", "--doc", text(a.get("doc"), "doc"), "--page", number(a.get("page"), "page", 1, 100000) or "",
                "--into", text(a.get("into"), "into"), "--use", choice(a.get("use"), "use", ["copy", "facts", "idea"])]
        if argv[4] == "":
            raise ToolError("page is required")
        if argv[-1] is None:
            raise ToolError("use is required: copy, facts or idea")
        note = text(a.get("note"), "note", False)
        if note:
            argv += ["--note", note]
        if quote is not None:
            argv += ["--quote=" + quote]          # one argv element, so a quote that starts with "-" stays a value
        return argv
    if tool == "spellbook_status":
        return ["status"]
    raise ToolError("unknown tool %s" % tool)


def child_env():
    """The CLI's environment: its stdout is a pipe, which Python on Windows encodes cp1252 unless told otherwise."""
    return dict(os.environ, PYTHONIOENCODING="utf-8")


def run(argv, timeout=120):
    p = subprocess.run([sys.executable, str(CLI)] + argv, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout, env=child_env())
    out = p.stdout
    if len(out) > MAX_CHARS:
        out = out[:MAX_CHARS] + "\n[cut at %d characters; narrow the query or lower the limit]" % MAX_CHARS
    if p.returncode not in (0, 1):  # lint exits 1 on a banned hit, which is an answer, not a failure
        raise ToolError("spellbook %s exited %d: %s" % (argv[0], p.returncode, (p.stderr or out).strip()[-600:]))
    return out if out.strip() else (p.stderr.strip() or "(no output)")


def schema(props, required=()):
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


S, INT, B = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
CLS = {"type": "string", "enum": CLASSES}
TOOLS = {
    "spellbook_search": ("Full-text search of the corpus (FTS5: words ANDed, \"a phrase\", prefix*). Results carry "
                         "the document, page and licence class; reference results start with the marker.",
                         schema({"query": S, "class": CLS, "doc": S, "limit": INT, "runtime": B}, ["query"])),
    "spellbook_show": ("A document's record and licence history, or one page of it.",
                       schema({"doc": S, "page": INT, "runtime": B}, ["doc"])),
    "spellbook_topics": ("The topic index (headings and bookmarks, never page text); with words, the headings "
                         "that hold every one.", schema({"words": {"type": "array", "items": S}, "class": CLS,
                                                         "doc": S, "limit": INT})),
    "spellbook_tables": ("List the detected random tables.",
                         schema({"class": CLS, "doc": S, "kind": {"type": "string", "enum": ["roll", "keyed"]},
                                 "limit": INT, "runtime": B, "complete": B})),
    "spellbook_table": ("Print one random table (the marker first on a reference table).",
                        schema({"id": S, "runtime": B}, ["id"])),
    "spellbook_roll": ("Roll one table and return the row as JSON with its source.",
                       schema({"id": S, "seed": INT, "column": S, "die": S, "modifier": INT, "runtime": B}, ["id"])),
    "spellbook_blocks": ("List extracted stat blocks (monster, class, item).",
                         schema({"kind": {"type": "string", "enum": ["monster", "class", "item"]}, "class": CLS,
                                 "doc": S, "name": S, "limit": INT, "runtime": B})),
    "spellbook_block": ("One stat block as JSON (the marker first on a reference block).",
                        schema({"id": S, "runtime": B}, ["id"])),
    "spellbook_generate": ("Run a generator procedure (room, encounter, treasure) from copy and facts sources; "
                           "JSON with every roll and its source.",
                           schema({"procedure": S, "level": INT, "type": S, "seed": INT, "runtime": B}, ["procedure"])),
    "spellbook_lint": ("Scan a local file or folder for the kept list of banned names; prints file:line:name.",
                       schema({"path": S}, ["path"])),
    "spellbook_status": ("What the store holds, by licence class, and what the provenance log holds.", schema({})),
    "spellbook_cite": ("Record that material from a page went into a product file (the provenance log). use: copy "
                       "(a copy page, verbatim), facts (a copy or facts page, numbers only) or idea (any page; a "
                       "reference page takes idea only, with a note). quote, when given, must occur verbatim on the "
                       "page. A licence mismatch is refused.",
                       schema({"doc": S, "page": INT, "into": S, "use": {"type": "string", "enum": ["copy", "facts", "idea"]},
                               "note": S, "quote": S}, ["doc", "page", "into", "use"])),
}
WRITE_TOOLS = ("spellbook_cite",)


def offered():
    """The tools this server offers: the write tools only where SPELLBOOK_MCP_WRITE=1."""
    return {n: t for n, t in TOOLS.items() if WRITE or n not in WRITE_TOOLS}


class Server:
    def __init__(self):
        self.protocol = PROTOCOLS[-1]
        self.lock = threading.Lock()

    def send(self, msg):
        with self.lock:
            sys.stdout.write(json.dumps(msg, ensure_ascii=False) + chr(10))
            sys.stdout.flush()

    def handle(self, msg):
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
        if "method" not in msg or "id" not in msg:
            return None
        method, rid, params = msg["method"], msg.get("id"), msg.get("params") or {}
        if method == "initialize":
            asked = str(params.get("protocolVersion") or self.protocol)
            self.protocol = asked if asked in PROTOCOLS else PROTOCOLS[-1]
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": self.protocol, "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "spellbook", "title": "Spellbook" + ("" if WRITE else " (read-only)"),
                               "version": VERSION},
                "instructions": INSTRUCTIONS}}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": rid, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": rid, "result": {"tools": [
                {"name": n, "description": d, "inputSchema": sch} for n, (d, sch) in offered().items()]}}
        if method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if name not in offered():
                return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "unknown tool: %s" % name}}
            try:
                out = run(build(name, args))
                return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": out}], "isError": False}}
            except (ToolError, subprocess.TimeoutExpired) as e:
                return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": str(e)}], "isError": True}}
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found: %s" % method}}

    def serve(self, inp):
        for raw in inp:
            line = raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            reply = self.handle(msg)
            if reply is not None:
                self.send(reply)


def self_test():
    for bad in ({"query": "--store x"}, {"query": "a\nb"}, {"query": "ok", "class": "secret"}, {"query": "ok", "limit": 999}):
        try:
            build("spellbook_search", bad)
            raise AssertionError("ACCEPTED %r" % bad)
        except ToolError:
            pass
    assert build("spellbook_search", {"query": "retainer morale"})[-2:] == ["--", "retainer morale"], "SEARCH ARGV"
    assert build("spellbook_tables", {})[:2] == ["tables", "--list"], "TABLES WOULD BUILD THE INDEX"
    assert build("spellbook_blocks", {"kind": "monster"})[:2] == ["blocks", "--list"], "BLOCKS WOULD BUILD THE INDEX"
    s = Server()
    global WRITE
    saved, WRITE = WRITE, False
    names = [t["name"] for t in s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]]
    assert not any(w in " ".join(names) for w in ("cite", "ingest", "asset", "names")), "A WRITE TOOL IS OFFERED READ-ONLY"
    off = s.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "spellbook_cite", "arguments": {}}})
    assert "error" in off, "CITE RAN WITH WRITING OFF"
    WRITE = True
    assert "spellbook_cite" in [t["name"] for t in s.handle({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})["result"]["tools"]]
    for bad in ({"doc": "x", "page": 1, "into": "a.yaml", "use": "steal"}, {"doc": "x", "page": 1, "into": "--out", "use": "idea"},
                {"doc": "x", "into": "a.yaml", "use": "idea"}):
        try:
            build("spellbook_cite", bad)
            raise AssertionError("CITE ACCEPTED %r" % bad)
        except ToolError:
            pass
    assert build("spellbook_cite", {"doc": "d", "page": 3, "into": "data/x.yaml", "use": "idea", "note": "n",
                                    "quote": "-5 to hit"})[-1] == "--quote=-5 to hit", "A DASH QUOTE BROKE THE ARGV"
    refused = s.handle({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "spellbook_cite", "arguments": {
        "doc": "lotfprulesmagicfreenoart-28863174-pdf", "page": 55, "into": "self-test/none.yaml", "use": "copy"}}})
    assert refused["result"]["isError"] and "REFUSED" in refused["result"]["content"][0]["text"], refused
    WRITE = saved
    st = s.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "spellbook_status", "arguments": {}}})
    assert not st["result"]["isError"] and st["result"]["content"][0]["text"].strip(), "STATUS READ NOTHING"
    hit = s.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "spellbook_search", "arguments": {"query": "morale", "limit": 3}}})
    assert not hit["result"]["isError"], hit
    q = subprocess.run([sys.executable, "-c", "print(chr(8217) + chr(8212))"], capture_output=True, text=True,
                       encoding="utf-8", errors="strict", env=child_env())
    assert q.stdout.strip() == chr(8217) + chr(8212), "A CURLY QUOTE DOES NOT SURVIVE THE PIPE"
    print("self-test: 16 checks pass")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--self-test" in argv:
        self_test()
        return 0
    sys.stdout.reconfigure(encoding="utf-8")
    Server().serve(sys.stdin.buffer)
    return 0


if __name__ == "__main__":
    sys.exit(main())

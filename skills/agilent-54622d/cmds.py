#!/usr/bin/env python3
"""Query the command index (commands.json) and print reference sections.

Examples
--------
    cmds.py MEASure                 # list everything matching "MEASure"
    cmds.py freq                    # search names, syntax and descriptions for "freq"
    cmds.py --core Core --subsystem TRIGger
    cmds.py :MEASure:COUNter --doc  # syntax, description, test notes (+ manual section)
    cmds.py :TRIG:EDGE:SOUR --doc   # short forms, optional [EDGE:], CHAN1 all work

The full Programmer's Reference section is printed only when the manual,
converted to Markdown, is in docs/9018-18242-hlp.md (not distributed with the
skill; see docs/README.md).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_INDEX = HERE / "commands.json"
DEFAULT_REF = HERE / "docs" / "9018-18242-hlp.md"
COVERAGE = HERE / "coverage.json"


def load_coverage():
    """{name: {"status": hw|cfg|na, "test": ..., "note": ...}} or {}."""
    if not COVERAGE.exists():
        return {}
    return {c["name"]: c for c in json.loads(COVERAGE.read_text(encoding="utf-8"))}


def coverage_of(cov, name):
    return cov.get(name.split(" <")[0].split(" (")[0])


def load(path=None):
    path = Path(path) if path else DEFAULT_INDEX
    if not path.exists():
        sys.exit(
            f"{path} not found; generate it first:\n"
            f"  gen_commands.py {DEFAULT_REF} -o {path}"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def find_section(ref_lines, cmd):
    """1-based line of the ``# [<core>] <name>`` heading of ``cmd`` in the manual, or None."""
    head = f"# [{cmd['core']}] {cmd['name']}"
    for i, ln in enumerate(ref_lines):
        if ln.rstrip() == head:
            return i + 1
    return None


def _mnemonics(name: str):
    """':TRIGger:[EDGE:]SOURce <x>' -> [('TRIGger', False), ('EDGE', True), ('SOURce', False)]."""
    # ':TRIGger: HFReject' -> ':TRIGger:HFReject'; drop ' <count>' / ' (Identification ...)'
    head = re.sub(r":\s+", ":", name.strip()).split()[0]
    out = []
    for tok in re.findall(r"\[[^\]]*\]|[^:\[\]]+", head):
        opt = tok.startswith("[")
        for part in tok.strip("[]").split(":"):
            if part:
                out.append((part, opt))
    return out


def _tok_match(query_tok: str, name_tok: str) -> bool:
    q = re.sub(r"\d+$", "", query_tok).lower()        # CHAN1 -> chan
    long_ = re.sub(r"<n>$|\d+$", "", name_tok)          # CHANnel<n> -> CHANnel
    short = "".join(ch for ch in long_ if ch.isupper() or ch == "*")
    return q in (long_.lower(), short.lower())


def scpi_match(query: str, name: str) -> bool:
    """True when ``query`` (long/short form, optional parts omitted) names ``name``."""
    q = [t for t in query.replace(" ", "").split("?")[0].split(":") if t]
    if query.strip().startswith("*"):
        return name.split()[0].lower() == query.strip().rstrip("?").lower()

    def walk(qi, ni, mn):
        if qi == len(q):
            return all(opt for _, opt in mn[ni:])
        if ni == len(mn):
            return False
        tok, opt = mn[ni]
        if _tok_match(q[qi], tok) and walk(qi + 1, ni + 1, mn):
            return True
        return opt and walk(qi, ni + 1, mn)

    return walk(0, 0, _mnemonics(name))


def section(ref_lines, line_no):
    """Lines of one ``# [...]`` topic starting at 1-based ``line_no``."""
    out = [ref_lines[line_no - 1]]
    for ln in ref_lines[line_no:]:
        if ln.startswith("# "):
            break
        out.append(ln)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("query", nargs="?", default="", help="substring or command name")
    p.add_argument("--core", choices=["Core", "Non-Core", "Obsolete"], help="filter by class")
    p.add_argument("--subsystem", help="filter by subsystem (e.g. MEASure)")
    p.add_argument("--doc", action="store_true", help="print the reference section(s)")
    p.add_argument("--json", action="store_true", help="emit raw JSON")
    p.add_argument("--coverage", action="store_true",
                   help="hardware-test coverage summary (hw = verified, cfg = settable only, na = unsupported)")
    p.add_argument("--index", default=None, help="path to commands.json")
    p.add_argument("--ref", default=str(DEFAULT_REF), help="path to 9018-18242-hlp.md")
    args = p.parse_args(argv)

    cmds = load(args.index)
    cov = load_coverage()
    if args.coverage:
        from collections import Counter
        rows = [cov[c] for c in cov]
        print(dict(Counter(r["status"] for r in rows)), f"of {len(rows)} non-obsolete commands")
        for r in rows:
            if r["status"] != "hw":
                print(f"  {r['status']:4s} {r['name']:36s} {r['note']}")
        print("Notes on verified commands with quirks:")
        for r in rows:
            if r["status"] == "hw" and r["note"]:
                print(f"  {r['name']:36s} {r['note']}")
        return 0
    if args.core:
        cmds = [c for c in cmds if c["core"] == args.core]
    if args.subsystem:
        sub = args.subsystem.lower()
        cmds = [c for c in cmds if c["subsystem"].lower() == sub]

    q = args.query.strip()
    if q:
        ql = q.lower()
        exact = [c for c in cmds if ":" in q or q.startswith("*")]
        exact = [c for c in exact if scpi_match(q, c["name"])]
        cmds = exact or [c for c in cmds if ql in c["name"].lower() or ql in c["syntax"].lower()
                         or ql in c["summary"].lower()]

    if args.json:
        print(json.dumps(cmds, indent=2, ensure_ascii=False))
        return 0
    if not cmds:
        print("no matching commands")
        return 1

    if args.doc:
        if len(cmds) > 5:
            print(f"{len(cmds)} matches - narrow the query to print docs", file=sys.stderr)
            return 1
        ref_path = Path(args.ref)
        ref = (ref_path.read_text(encoding="utf-8", errors="replace").splitlines()
               if ref_path.is_file() else None)
        for c in cmds:
            line = find_section(ref, c) if ref else None
            if line:
                print(section(ref, line))
            else:
                print(f"# [{c['core']}] {c['name']}\n\n    {c['syntax']}\n\n{c['summary']}")
                print()
                print(f"> Full reference section: {'not found in' if ref else 'needs'} {ref_path}"
                      " (Programmer's Reference as Markdown, see docs/README.md)")
            cv = coverage_of(cov, c["name"])
            if cv:
                print()
                print(f"> Tested on this 54622D: {cv['status']} ({cv['test']}) {cv['note']}")
            print()
        return 0

    for c in cmds:
        cv = coverage_of(cov, c["name"])
        tag = f" ({cv['status']}{': ' + cv['note'] if cv['note'] else ''})" if cv else ""
        print(f"[{c['core']}] {c['name']}{tag}")
        print(f"    {c['summary']}")
        if c["syntax"]:
            print(f"    {c['syntax']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

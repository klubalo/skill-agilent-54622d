#!/usr/bin/env python3
"""Generate a machine-readable command index from the converted Programmer's
Reference Markdown.

Input : docs/9018-18242-hlp.md  (the Programmer's Reference help file 5462x.hlp
        converted to Markdown; not distributed with the skill, see docs/README.md)
Output: commands.json  (list of command dicts)

Each dict:
    { "name": ":MEASure:FREQuency", "core": "Core"|"Non-Core"|"Obsolete",
      "subsystem": "MEASure", "syntax": "<the Command: / Query: line>",
      "summary": "<one-line description>" }

The descriptions are the skill's own; they are kept from the existing
commands.json by name (new commands get an empty one to fill in).

The generator is deliberately tolerant: it keys off the Markdown heading
form ``# [<core>] <title>`` which the winhelp-to-md skill emits, and grabs
the ``## Command:`` / ``## Query:`` line that follows.  Anything that does
not parse is skipped (with a note on stderr), never invented.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

HEAD_RE = re.compile(r"^# \[(Core|Non-Core|Obsolete)\]\s+(.*\S)\s*$")
CMD_RE = re.compile(r"^##\s+(Command|Query)\s*:?\s*(\S.*?)\s*$")


def subsystem_of(name: str) -> str:
    body = name.lstrip(":")
    if ":" in body:
        return body.split(":", 1)[0]
    return "Root"


def parse(md_path: str) -> list[dict]:
    lines = Path(md_path).read_text(encoding="utf-8", errors="replace").splitlines()
    commands: list[dict] = []
    i = 0
    n = len(lines)
    while i < n:
        m = HEAD_RE.match(lines[i])
        if not m:
            i += 1
            continue
        core, title = m.group(1), m.group(2).strip()
        # scan forward for the first ``## Command:`` / ``## Query:`` block
        summary = ""
        j = i + 1
        while j < n and not lines[j].startswith("# "):
            cm = CMD_RE.match(lines[j])
            if cm:
                summary = cm.group(2).strip().replace("\u2026", "...")
                break
            j += 1
        commands.append(
            {
                "name": title,
                "core": core,
                "subsystem": subsystem_of(title),
                "syntax": summary,
                "summary": "",
            }
        )
        i = j + 1 if summary else i + 1
    return commands


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(description=__doc__)
    here = Path(__file__).resolve().parent
    p.add_argument("md", nargs="?", default=str(here / "docs" / "9018-18242-hlp.md"),
                   help="path to 9018-18242-hlp.md")
    p.add_argument("-o", "--out", default=str(here / "commands.json"), help="output JSON path")
    args = p.parse_args(argv)

    if not Path(args.md).is_file():
        print(f"{args.md} not found: the converted Programmer's Reference is not part of the "
              "skill (see docs/README.md); commands.json is shipped ready-made", file=sys.stderr)
        return 1
    commands = parse(args.md)
    out = Path(args.out)
    if out.is_file():
        old = {c["name"]: c.get("summary", "") for c in json.loads(out.read_text(encoding="utf-8"))}
        for c in commands:
            c["summary"] = old.get(c["name"], "")
    if not commands:
        print("no commands parsed; is this the converted Programmer's Reference?",
              file=sys.stderr)
        return 1

    with open(args.out, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(commands, indent=2, ensure_ascii=False) + "\n")
    from collections import Counter
    cores = Counter(c["core"] for c in commands)
    print(
        f"wrote {len(commands)} commands to {args.out} "
        f"(Core {cores['Core']}, Non-Core {cores['Non-Core']}, Obsolete {cores['Obsolete']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
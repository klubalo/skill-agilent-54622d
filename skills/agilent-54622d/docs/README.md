# docs/ - the manuals (not included)

The scope's manuals are Agilent's / Keysight's and are not distributed with the
skill. Everything works without them: `commands.json` (syntax and a short
description of all 260 commands) and `coverage.json` (how each command behaved
on real hardware) are part of the skill.

With the Programmer's Reference here, `python cmds.py <command> --doc` also
prints the full manual section of a command. To get it:

1. Download the *54620/54640-Series Oscilloscopes Programmer's Reference*
   (Windows help file `5462x.hlp`, firmware revision A.02.xx) from Keysight's
   support pages for the 54622D. The *Programmer's Guide* (PDF) is useful too.
2. Convert the help file to Markdown so that every command starts with a
   heading `# [Core] :NAME`, `# [Non-Core] :NAME` or `# [Obsolete] :NAME`
   (the class and the name exactly as in `commands.json`) followed by its
   `## Command ...` / `## Query ...` lines.
3. Save it as `docs/9018-18242-hlp.md`.

`python gen_commands.py` rebuilds `commands.json` from that file; the
descriptions already in `commands.json` are kept.

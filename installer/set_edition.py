"""Flips `EDITION` in app/edition.py, in place, by rewriting exactly that one
line and leaving the rest of the file — the is_parent()/is_child() helpers
below it — untouched.

Exists only so `installer\\build.bat` never has to construct this edit as a
quoted one-liner on a cmd.exe command line. That was tried first and it broke
in a way worth recording: cmd has no backslash-escaping for quote characters,
so a `\\"` meant to be an escaped quote inside a `python -c "..."` argument
instead ends the quoted region early at the bare `"`, silently splitting and
mangling the rest of the command. The symptom was a frozen build that
launched fine and then crashed on the first request with
`AttributeError: module 'app.edition' has no attribute 'is_parent'` — because
the broken one-liner had replaced the WHOLE file with a single line, not just
the one being changed. A real file, not a shell string, has no such problem.

Usage:  python installer\\set_edition.py parent|child
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

EDITION_FILE = Path(__file__).resolve().parent.parent / "app" / "edition.py"


def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 else ""
    if target not in ("parent", "child"):
        print(f"Usage: {Path(sys.argv[0]).name} parent|child", file=sys.stderr)
        return 2

    text = EDITION_FILE.read_text(encoding="utf-8")
    new_text, count = re.subn(
        r'^EDITION = "(?:parent|child)"', f'EDITION = "{target}"',
        text, count=1, flags=re.MULTILINE,
    )
    if count != 1:
        print(f"Could not find an EDITION line in {EDITION_FILE}", file=sys.stderr)
        return 1

    EDITION_FILE.write_text(new_text, encoding="utf-8")
    print(f"{EDITION_FILE}: EDITION = \"{target}\"")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Which distributable this build is: "parent" or "child".

**Parent** is you: the build you run from source, with Brand, Design and the
release builder. **Child** is a build you've handed to someone else — the
same editor, but it follows the brand you set rather than offering its own,
and it updates to whatever you publish rather than publishing anything itself.

A source checkout is always "parent" — there is only one person editing the
source. `installer\\build.bat child` is what produces a child build: it
rewrites this file to "child" right before PyInstaller runs, and restores it
to "parent" straight after, so the checkout itself never ends up stuck on
"child". Nothing here is a license check or a security boundary — someone
could edit this file back to "parent" in their own copy — it exists to keep
the two experiences apart by default, not to stop a determined person from
doing it anyway.
"""

from __future__ import annotations

EDITION = "parent"


def is_parent() -> bool:
    return EDITION == "parent"


def is_child() -> bool:
    return EDITION == "child"

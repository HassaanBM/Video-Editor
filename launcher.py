"""The PyInstaller entry point — not a copy of app/main.py, a doorway to it.

app/main.py uses package-relative imports (`from . import analyze as rules`,
and so on), which only resolve once Python has imported `app` as a real
package. PyInstaller's Analysis treats whatever script it's pointed at as a
freestanding top-level module with no parent package, so pointing it directly
at app/main.py fails at the first `from . import` with exactly that error.
This script exists only to be that entry point instead: `import app.main`
does the proper package import, then hands off.

`python -m app.main` (what run.bat uses for a source checkout) and this file
end up calling the exact same `main()` — nothing about the application's
behaviour lives here.
"""

import app.main

if __name__ == "__main__":
    app.main.main()

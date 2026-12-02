This folder is a snapshot of the Brand screen's settings, taken automatically
by `installer\build.bat child` from whatever is currently in
`%LOCALAPPDATA%\Softcut\brand\` at the moment you build a child release.

It's what a child build ships with as *its* defaults — the look it shows
before (and whether or not) anyone ever edits a brand override on that
machine, which for a child build is never, because that screen isn't there.

Empty until you run `installer\build.bat child` at least once. A plain
parent build (`installer\build.bat` with no argument) doesn't touch this
folder at all.

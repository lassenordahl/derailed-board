# Derailed look board

Lasse's phone page with the latest picture of every car, locomotive and region in Derailed, from a few fixed angles.
Live at https://lassenordahl.github.io/derailed-board/ (also https://lassenordahl.com/board).

- The game's capture tools (Car Lab, region lookbook runs) drop standard shots with JSON sidecars into
  `Downloads\Derailed-board` on their own (see `docs/look-board.md` in the game repo).
- `sync.py` runs every 5 minutes from the scheduled task "Derailed look board sync" (`install-task.ps1`). It shrinks
  new shots to WebP in `%LOCALAPPDATA%\derailed-board\store`, keeps the newest six per subject and angle plus the
  newest one of main's code, marks subjects main has changed since their newest shot, and force-pushes `index.html`,
  `manifest.json` and the images as one orphan commit to `gh-pages`, so history never grows.
- Log: `%LOCALAPPDATA%\derailed-board\sync.log`. `py -3 sync.py --force` republishes by hand.

This branch (`main`) holds the code; `gh-pages` is generated.

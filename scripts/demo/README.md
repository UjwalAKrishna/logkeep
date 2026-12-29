# Demo media

These scripts run the real logkeep against a scripted fake Docker API (`scene.py`) and record it. The containers, their
log lines and the sample shop are made up; the UI and the command output are not.

Requirements: Node 20 or later, `ffmpeg` and `ffprobe` on PATH, and logkeep installed in `.venv`
(`pip install -e .`). To use another interpreter, set `PYTHON` to its full path.

Set up once, from this folder:

```sh
npm install
npx playwright install chromium
```

To reuse an existing Playwright install, set `PLAYWRIGHT_DIR` to the folder that contains its `node_modules`.

## Regenerate

From this folder:

```sh
npm run capture
npm run record
npm run og
```

| Command | Writes |
| --- | --- |
| `capture` | `website/demo-data.json` |
| `record` | `assets/demo.mp4`, `assets/demo.gif`, `website/demo.mp4`, `website/poster.jpg`, `website/ui.webp` |
| `og` | `assets/og-preview.png` (copy it to `website/`) |

The scripts use ports 18210, 18211 and 18290. `record` runs in real time and fails if the video is not 30-60 s long, or
if `demo.mp4` or `demo.gif` is over its size limit (10 MB and 5 MB).

`terminal-player.js` and `terminal-player.css` are also in `website/`. Keep the copies identical.

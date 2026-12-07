# Orbito website

The landing page and installer: plain HTML, CSS and JavaScript, with no build step.

| File | Purpose |
|---|---|
| `index.html` | The page |
| `styles.css` | Styles (black and graphite, orange accent) |
| `main.js` | Copying the install command, the hero demo and the command tabs |
| `install.sh` | The one-line installer, which builds Orbito from source (see the header comment) |
| `favicon.svg` | Tab icon |

**Preview:** `python3 -m http.server 8787 --directory website`, then open http://127.0.0.1:8787.

**Deploy:** on Vercel or Netlify, import the repo, set the root directory to `website`, and leave
the build command empty. The page links to the GitHub copy of `install.sh`, so the installer
always matches `main`.

**Test the installer without touching /Applications:**

```bash
ORBITO_REPO="$PWD" ORBITO_HOME=/tmp/orbito-test ORBITO_DEST=/tmp/orbito-apps ORBITO_NO_OPEN=1 \
  bash website/install.sh
```

`ORBITO_REPO` builds from your local checkout's committed `HEAD`.

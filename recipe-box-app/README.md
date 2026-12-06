# Recipe Box + Link Importer

Personal recipe app with a local server that imports a recipe from a link.

## Run
    python -m venv .venv && . .venv/bin/activate
    pip install -r requirements.txt
    python server.py            # http://127.0.0.1:8765
    python -m pytest -q         # 40 tests

Open http://127.0.0.1:8765, tap **Import a recipe**, paste a link.

## What it reads
- Pages with schema.org Recipe data (most recipe sites)
- Instagram reel/post captions, TikTok captions, YouTube descriptions
- Other pages: heuristic read of visible text (flagged "check carefully")

## Limits
- Text only: no audio/video transcription; captions saying "link in bio" fail.
- Private posts or login walls fail with a message. Instagram may change its markup or block the server.
- Screenshot import needs AI (the claude.ai artifact version), not this server.
- Binds to localhost only; blocks private/local targets. DNS rebinding between check and fetch is not fully closed, so don't expose it publicly.
- Data is stored in the browser (localStorage) on this origin.

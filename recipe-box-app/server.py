#!/usr/bin/env python3
"""Recipe Box + link importer, as one small local app.

    python server.py                 # http://127.0.0.1:8765
    python server.py --port 9000

Serves the Recipe Box page and two JSON endpoints it uses:
    POST /api/import  {"url": "..."}   fetch a public link, return a recipe
    POST /api/parse   {"text": "..."}  parse pasted caption / recipe text

Bound to localhost by default. The importer fetches arbitrary public URLs on
your behalf, so do not expose it to the internet or to people you don't trust.
"""
import argparse
import os
import anthropic
from dotenv import load_dotenv

load_dotenv()

def _get_anthropic_client():
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set in .env")
    return anthropic.Anthropic(api_key=key)

import os
import time
from collections import deque
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

import importer

STATIC = Path(__file__).parent / "static"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}


def _hostname(host: str) -> str:
    if host.startswith("["):                       # [::1]:8765
        return host.split("]")[0] + "]"
    return host.rsplit(":", 1)[0] if ":" in host else host


def create_app(extract=importer.extract, allowed_hosts=None, rate_per_minute=30) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 200_000
    allowed = set(allowed_hosts or LOCAL_HOSTS) | {h for h in os.environ.get("ALLOW_HOSTS", "").split(",") if h}
    hits: deque = deque()

    @app.before_request
    def guard():
        # Host check blocks DNS-rebinding; the Origin check and the JSON
        # content-type requirement block other websites from driving this
        # server from a visitor's browser.
        if _hostname(request.host or "") not in allowed:
            return jsonify(ok=False, error="Host not allowed."), 403
        if request.method == "POST":
            origin = request.headers.get("Origin")
            if origin and origin.split("://", 1)[-1] != request.host:
                return jsonify(ok=False, error="Cross-origin requests are not allowed."), 403
            if request.mimetype != "application/json":
                return jsonify(ok=False, error="Send JSON."), 415
            now = time.time()
            while hits and now - hits[0] > 60:
                hits.popleft()
            if len(hits) >= rate_per_minute:
                return jsonify(ok=False, error="Too many requests; wait a minute."), 429
            hits.append(now)

    @app.get("/")
    def index():
        return send_from_directory(STATIC, "index.html")

    @app.get("/api/health")
    def health():
        return jsonify(ok=True, version=1)

    @app.post("/api/import")
    def api_import():
        body = request.get_json(silent=True) or {}
        url = body.get("url") if isinstance(body, dict) else None
        if not isinstance(url, str):
            return jsonify(ok=False, error="Send {\"url\": \"...\"}."), 400
        try:
            return jsonify(extract(url))
        except importer.ImportFailure as e:
            return jsonify(ok=False, error=e.error, hint=e.hint), e.status
        except Exception:  # never leak internals or a stack trace to the page
            app.logger.exception("import failed")
            return jsonify(ok=False, error="Something went wrong reading that link.",
                           hint="Paste the recipe text instead."), 500

    @app.post("/api/ai")
    def ai_proxy():
        data = request.get_json(silent=True) or {}
        prompt = data.get("prompt")
        messages = data.get("messages")
        system = data.get("system", "You are a helpful recipe assistant.")
        if not prompt and not messages:
            return jsonify({"error": "Missing prompt or messages"}), 400

        try:
            client = _get_anthropic_client()
            response = client.messages.create(
                model="claude-haiku-5-5",
                max_tokens=4000,
                system=system,
                messages=messages if messages else [{"role": "user", "content": prompt}],
            )
            text_content = "".join([block.text for block in response.content if block.type == "text"])
            return jsonify({"text": text_content})
        except anthropic.AuthenticationError:
            return jsonify({"error": "Invalid Anthropic API key"}), 401
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.post("/api/parse")
    def api_parse():
        body = request.get_json(silent=True) or {}
        text = body.get("text") if isinstance(body, dict) else None
        if not isinstance(text, str) or not text.strip():
            return jsonify(ok=False, error="Send {\"text\": \"...\"}."), 400
        rec = importer.parse_text(text[:60000])
        if not rec.pop("found"):
            return jsonify(ok=False, error="No recipe found in that text.",
                           hint="It needs an ingredient list and/or steps."), 422
        rec["source"] = ""
        return jsonify(ok=True, source="text", recipe=rec, warnings=[])

    return app


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    print(f"Recipe Box: http://{a.host}:{a.port}")
    create_app().run(host=a.host, port=a.port, debug=False)


if __name__ == "__main__":
    main()

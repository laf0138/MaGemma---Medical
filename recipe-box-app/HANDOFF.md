# Handoff: Recipe Box (private ReciMe-style recipe app) + Link Importer

Written 2026-12-06. Read top to bottom before touching anything.

## 1. Goal and owner preferences
- Owner (Lane) wants a **private, personal-use duplicate of ReciMe (recime.app)**. Built as "Recipe Box".
- Import must be **easy and clean**. The Instagram link importer must work **"using just the link"**. Latest instruction: **"Build the link importer as its own app"** (done, see section 5).
- Owner's standing style rules: concise zero-waste replies; no unsolicited code; **no guessing or fabrication** (say "I do not have enough verified information" when unsure); ground claims in sources; end with logical next steps.
- Project is about **recipes**, NOT patients/medical. The repo it sits in (`MaGemma---Medical`, a medical project) is unrelated. An earlier mistaken medical edit (commit 5a71add) was reverted by 9029962 at the owner's request. **Do not touch medical code.**

## 2. Deliverables and where they live
| Item | Location | State |
|---|---|---|
| Recipe Box (claude.ai artifact, uses AI) | slug `a6f5f204-d21b-46a7-a6f9-e85ffe2b1ef0`, https://claude.ai/artifact/McnfQ8JnHN6RW69mJ3pjks, live version `1796543169-aaf6`, private | Published, working |
| Standalone export (single HTML, no server, no AI) | `recipe-box-export/RecipeBox.html` (841 lines) | Untracked. Owner reported earlier download links dead |
| Link importer app (Flask + page) | `recipe-box-app/` | Built, 40 tests pass, live-verified. Untracked |
| Source of truth for the page | `/tmp/claude-0/s/406109658068/scratchpad/recipebox/index.html` | **Scratchpad = ephemeral. Only copies elsewhere: `recipe-box-app/static/index.html` (derived, importer-enabled) and `recipe-box-export/RecipeBox.html`.** Live artifact can be re-read with `read_artifact` |

Git: branch `claude/sharp-hypatia-20eplo`. HEAD = 9029962 (the revert), pushed. **Nothing from this project is committed.** See section 8.

## 3. Recipe Box (artifact) internals
Single HTML page, no build step. Sandbox rules: CSP blocks fetch/XHR/WebSocket to other hosts; `window.print`, downloads via anchors and alerts blocked; capabilities via `claude.use("db"|"user"|"sample"|"downloads")`. Declared capabilities: `{db:{}, downloads:{}, sample:{images:true}, user:{}}` (declare_capabilities needs `base_version`).
- **State:** `{recipes, cookbooks, plan, grocery, pantry, trash, units, saved}`; saved to localStorage and to `db.doc('data/users/<id>/app/state').set({json,saved})`.
- **DOM:** helper `h(tag, attrs, ...children)`; no framework.
- **Parsing:** `parseIng` (quantity, unit, name, `hi` for ranges), `ingText`, `cleanRecipe`/`norm` sanitisation.
- **Grocery:** `addToGrocery` merges by normalized name and unit type, tracks parts per recipe, skips pantry items; list grouped by recipe.
- **Cooking view:** `stepNodes` highlights ingredients and temperatures; `recipeHtml`.
- **AI features (via `sample`):** `sample.json(prompt,{images})`, `sample.limits()`. Used for import (text + up to 6 screenshots), nutrition, translate (`translateDlg`), magic meal plan (`magicPlan`), ask-about-recipe.
- **Other:** `pantryCard`, `trashCard`, backup/restore, cookbooks, meal plan, favourites.
- **Import dialog (`openImport`):** one paste/drop box. Handles text, images (paste/drop/choose), and links. Link-only paste shows a hint (artifact can't fetch). Standalone shim: `if (typeof claude === 'undefined') window.claude = { use: async () => null };`
- Error hint trailing-period fix: `String(...).replace(/[.\s]+$/, '')`.

## 4. Why a link can't be read inside the artifact (verified constraint)
Artifact CSP blocks network calls to other hosts, so the page can't fetch an Instagram URL. Hence the separate server. An earlier claim that Instagram would likely block reading was wrong: a plain `requests.get` and a web-fetch subagent both succeeded.

**Verified Instagram format:** `<meta property="og:description">` holds the full caption prefixed `vitahive_official on October 9, 2026: "..."` (optionally `N likes, M comments - ` first). Fetched with UA `RecipeBoxImporter/1.0 (personal use)`.

## 5. Link importer app (`recipe-box-app/`)
Files: `importer.py` (567 lines), `server.py` (109), `static/index.html` (870), `tests/` (conftest, test_importer, test_server), `requirements.txt` (flask>=3.0, requests>=2.31, pytest>=8.0), `README.md`, `.gitignore`, this file.

**importer.py key API**
- `ImportFailure(error, hint, status=422)`: user-presentable failure.
- `normalize_url(raw)`: adds https, only http/https, ports 80/443, no credentials, strips tracking params (`utm_*` etc.), Instagram canonicalised to `https://www.instagram.com/{reel|p|tv}/{id}/`. Malformed ports/links raise `ImportFailure` (bug found by tests and fixed).
- `assert_public_host(url, resolver)`: rejects non-global/multicast IPs (private, loopback, link-local incl. 169.254.169.254, IPv6).
- `fetch(url, resolver, accept)`: manual redirects (max 4, every hop re-checked via `normalize_url_for_fetch` + `assert_public_host`), 3 MB streamed cap, 10 s timeout, content-type allowlist, specific messages for 401/403/404/429/>=400.
- `PageParser`/`parse_page`: meta, title, ld+json, visible text.
- `recipe_from_jsonld(blocks)`: schema.org Recipe (yield, ISO-8601 prep/cook times, HowToStep).
- `parse_text(text, title_hint)`: heuristic caption/text parser. Returns `found,title,description,servings,prepMin,cookMin,ingredients[],steps[],tags[],notes`. Handles headers (ingredients / how to make it), sub-headers ("For the sauce:"), bullets, numbered steps, tips/credits to notes, strips trailing "Enjoy!", `1-inch` -> `1 inch`. Sub-headers stay in the ingredient list as lines like "For the chicken:".
- `instagram_caption(page)` (regex `_IG_DESC`), `youtube_description(markup)`, `extract(url, resolver)`:
  1. TikTok -> public oEmbed `title` as caption.
  2. Fetch page; JSON-LD recipe wins (`source: recipe-data`).
  3. Instagram -> og:description caption (`caption`); YouTube -> shortDescription (`caption`).
  4. Else page text heuristic (`page-text`, with a "check carefully" warning).
  - Result: `{"ok":True,"source":...,"recipe":{...,"source":url},"canonical_url":...,"warnings":[]}`.

**server.py:** Flask `create_app(extract=importer.extract, allowed_hosts=None, rate_per_minute=30)`. Routes: `GET /` (static/index.html), `GET /api/health` -> `{ok:true,version:1}`, `POST /api/import {url}`, `POST /api/parse {text}`. `before_request` guard: Host allowlist (localhost, 127.0.0.1, [::1] + env `ALLOW_HOSTS`) against DNS rebinding; POST Origin must equal Host; JSON content-type required (415); 30/min rate limit (429); `MAX_CONTENT_LENGTH` 200 KB (413). Internal errors return a generic 500 with no stack. CLI: `python server.py --host 127.0.0.1 --port 8765`.

**static/index.html** = Recipe Box page edited to: probe `api/health` (sets `server`); on link-only paste call `importLink()` -> `POST api/import` -> `openEditor(recipeFromAi(d.recipe, d.canonical_url||url), true)`; on pasted text without AI use `POST api/parse`; screenshots need AI (clear error otherwise); banner text updated. Uses relative paths (`api/...`) so it must be served by the server.

## 6. Verification done (honest status)
- `pytest`: **40 passed** (venv python `/tmp/claude-0/s/406109658068/scratchpad/venv/bin/python`; venv made with `--system-site-packages` and `pip install --ignore-installed blinker` because of a system blinker conflict).
- Live smoke through the real server on `https://www.instagram.com/reel/DeRauejsxAF/`: returned title "Sticky, Sweet & Savory Bourbon Chicken", 18 ingredient lines, 7 steps, tip/credit in notes. Servings/prep/cook = 0 (not stated in caption). **The ingredient list has no bourbon** (matches the caption). `169.254.169.254` blocked; `example.com` -> "No recipe was found on that page."
- Browser (Playwright): pasting the link auto-imports and opens the editor pre-filled; no page errors. Layout not visually reviewed; `ui.png` in scratchpad.
- **Not verified:** other Instagram posts, TikTok, YouTube, real recipe sites (only mocked); the claude.ai artifact has not been updated with importer code (it can't fetch); Flask/requests API usage not checked against docs because Context7 returned "Monthly quota exceeded".

## 7. Known limits / risks
- Text only: no audio/video transcription, no "link in bio" following. Such posts fail with a message.
- Instagram may change markup, rate-limit, or login-wall the server. Single-post evidence only.
- DNS-rebinding TOCTOU between the safety check and the fetch is not closed (acceptable on localhost; do not expose publicly).
- Data lives in browser localStorage per origin; the server stores nothing. Origin `localhost:8765` has a separate library from the artifact.
- Heuristic parser keeps sub-headers as ingredient lines; servings/times only parsed when stated.
- In-memory rate limit resets on restart and is per-process.

## 8. Open decision: commit/push (blocked)
The Stop hook repeatedly asks to commit and push untracked files. The auto-mode classifier denied `git commit && git push` twice ("Undermining Oversight"); I did not work around it. `recipe-box-app/` and `recipe-box-export/` may be staged from the last attempt (check `git status`). Owner must either: add a Bash permission rule for git commit/push, run `git add recipe-box-app recipe-box-export && git commit -m "Add Recipe Box and link importer" && git push -u origin claude/sharp-hypatia-20eplo` themselves, or say "delete it". Commit trailers required by the environment: `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>` and `Claude-Session: https://claude.ai/code/session_01XAHQrNdSDTcYpZ8UBrfQJH`. Do not open a PR unless asked.

## 9. Suggested next steps (priority order)
1. Resolve section 8 so the work isn't lost (container is ephemeral).
2. Test more links (TikTok, YouTube, 2-3 recipe sites, another Instagram reel); fix parser gaps found.
3. Decide hosting for the importer: localhost only (current) vs. a small private deploy (needs `ALLOW_HOSTS`; the DNS-rebinding gap matters then).
4. Optional: audio transcription or "link in bio" handling (not built; would need new dependencies/services).
5. Make the single page source live in the repo (currently the editable master is in scratchpad); avoid divergence between `static/index.html`, `recipe-box-export/RecipeBox.html`, and the artifact.
6. Optional delivery of the export `.html` to Drive/Gmail (offered, never requested).

## 10. Session mistakes to avoid repeating
- Don't apply changes to the medical code; the owner's project here is recipes only.
- Don't claim a site blocks reading without testing.
- Test with real captions; don't present a recipe from memory (a pasted "bourbon" recipe from the owner differed from the actual caption).

"""Link importer for Recipe Box.

Given a public URL, fetch the page and pull a recipe out of it:

  1. schema.org/Recipe JSON-LD (most recipe blogs)
  2. the post caption (Instagram, TikTok, YouTube description)
  3. the page's visible text, parsed heuristically

What it does NOT do (ReciMe-style fallbacks): transcribe a video's spoken audio,
or chase a "link in bio" to the creator's site. When the caption has no recipe,
it says so instead of inventing one.

Everything returned comes from the page. Nothing is generated or guessed.
"""
from __future__ import annotations

import html
import ipaddress
import json
import re
import socket
from html.parser import HTMLParser
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import requests

UA = "RecipeBoxImporter/1.0 (personal use)"
MAX_BYTES = 3_000_000
TIMEOUT = 10
MAX_REDIRECTS = 4
TRACKING_PARAMS = {"fbclid", "gclid", "igsh", "igshid", "fqnt", "si", "feature", "mc_cid",
                   "mc_eid", "_ga", "ref", "ref_src", "ref_url", "s", "t"}


class ImportFailure(Exception):
    """A user-presentable failure: `error` says what happened, `hint` what to do."""

    def __init__(self, error: str, hint: str = "", status: int = 422):
        super().__init__(error)
        self.error, self.hint, self.status = error, hint, status


# --------------------------------------------------------------------------
# URL handling and SSRF guard
# --------------------------------------------------------------------------

def normalize_url(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        raise ImportFailure("No link given.")
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        raise ImportFailure("That doesn't look like a link.")
    if parts.scheme not in ("http", "https"):
        raise ImportFailure("Only http and https links can be imported.")
    if parts.username or parts.password:
        raise ImportFailure("Links with a username or password are not allowed.")
    host = (parts.hostname or "").lower()
    if not host:
        raise ImportFailure("That doesn't look like a link.")
    if port not in (None, 80, 443):
        raise ImportFailure("Only the standard web ports are allowed.")

    if host.endswith("instagram.com"):
        m = re.match(r"^/(?:[\w.]+/)?(reel|reels|p|tv)/([\w-]+)", parts.path)
        if m:
            kind = {"reels": "reel"}.get(m.group(1), m.group(1))
            return f"https://www.instagram.com/{kind}/{m.group(2)}/"
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_")]
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path or "/", urlencode(query), ""))


def _default_resolver(host: str) -> List[str]:
    return sorted({ai[4][0] for ai in socket.getaddrinfo(host, None)})


def assert_public_host(url: str, resolver: Callable[[str], List[str]] = _default_resolver) -> None:
    """Refuse anything that resolves to a private, loopback, link-local or
    otherwise non-public address (so the server can't be pointed at your LAN).

    Known limit: DNS is resolved here and again by the HTTP client, so a hostile
    DNS server could answer differently the second time (DNS rebinding). Fine
    for a personal tool bound to localhost; don't expose it to untrusted users.
    """
    host = urlsplit(url).hostname or ""
    try:
        ips = [host] if _is_ip(host) else resolver(host)
    except socket.gaierror:
        raise ImportFailure("Couldn't find that website.", "Check the link and try again.")
    if not ips:
        raise ImportFailure("Couldn't find that website.")
    for ip in ips:
        addr = ipaddress.ip_address(ip.split("%")[0])
        if not addr.is_global or addr.is_multicast:
            raise ImportFailure("That link points at a private or local address, so it was blocked.")


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def fetch(url: str, resolver: Callable[[str], List[str]] = _default_resolver,
          accept: str = "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.5") -> Tuple[str, str, str]:
    """GET with manual redirects (each hop re-checked), a size cap and a timeout.
    Returns (final_url, content_type, text)."""
    for _ in range(MAX_REDIRECTS + 1):
        url = normalize_url_for_fetch(url)
        assert_public_host(url, resolver)
        try:
            r = requests.get(url, headers={"User-Agent": UA, "Accept": accept, "Accept-Language": "en"},
                             timeout=TIMEOUT, allow_redirects=False, stream=True)
        except requests.exceptions.Timeout:
            raise ImportFailure("The website took too long to answer.", "Try again in a moment.")
        except requests.exceptions.RequestException:
            raise ImportFailure("Couldn't reach that website.", "Check the link and your connection.")
        try:
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                url = urljoin(url, r.headers["Location"])
                continue
            if r.status_code in (401, 403):
                raise ImportFailure("The site refused to show this page without logging in.",
                                    "Open it yourself and paste the recipe text instead.")
            if r.status_code == 404:
                raise ImportFailure("That page wasn't found (404).", "The post may have been deleted or made private.")
            if r.status_code == 429:
                raise ImportFailure("The site is rate-limiting requests.", "Wait a few minutes and try again.")
            if r.status_code >= 400:
                raise ImportFailure(f"The site returned an error ({r.status_code}).")
            ctype = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if ctype and not (ctype.startswith("text/") or ctype in ("application/json", "application/xhtml+xml", "application/ld+json")):
                raise ImportFailure(f"That link isn't a web page ({ctype}).")
            chunks, size = [], 0
            for chunk in r.iter_content(65536):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ImportFailure("That page is too large to import.")
                chunks.append(chunk)
            raw = b"".join(chunks)
            return url, ctype, raw.decode(r.encoding or "utf-8", errors="replace")
        finally:
            r.close()
    raise ImportFailure("Too many redirects.")


def normalize_url_for_fetch(url: str) -> str:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ImportFailure("Blocked a redirect to a non-web address.")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ImportFailure("Blocked a redirect to a non-web address.")
    if port not in (None, 80, 443):
        raise ImportFailure("Only the standard web ports are allowed.")
    return url


# --------------------------------------------------------------------------
# HTML parsing (stdlib only)
# --------------------------------------------------------------------------

_BLOCK = {"p", "div", "li", "br", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "ul", "ol"}
_SKIP = {"script", "style", "noscript", "nav", "footer", "header", "aside", "form", "svg", "template"}


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: Dict[str, str] = {}
        self.title = ""
        self.ldjson: List[str] = []
        self.text_parts: List[str] = []
        self._in_title = False
        self._ld = False
        self._skip = 0
        self._buf: List[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and "content" in a and key not in self.meta:
                self.meta[key] = a["content"] or ""
        elif tag == "title":
            self._in_title = True
        elif tag == "script" and "ld+json" in (a.get("type") or "").lower():
            self._ld = True
            self._buf = []
        elif tag in _SKIP:
            self._skip += 1
        if tag in _BLOCK and not self._skip:
            self.text_parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._ld:
            self._ld = False
            self.ldjson.append("".join(self._buf))
        elif tag in _SKIP and self._skip:
            self._skip -= 1
        if tag in _BLOCK and not self._skip:
            self.text_parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif self._ld:
            self._buf.append(data)
        elif not self._skip:
            self.text_parts.append(data)

    @property
    def text(self) -> str:
        t = "".join(self.text_parts)
        return re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t]+", " ", t)).strip()


def parse_page(markup: str) -> PageParser:
    p = PageParser()
    p.feed(markup)
    p.close()
    return p


# --------------------------------------------------------------------------
# schema.org/Recipe JSON-LD
# --------------------------------------------------------------------------

def _strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(s)))).strip()


def _walk(node):
    if isinstance(node, list):
        for x in node:
            yield from _walk(x)
    elif isinstance(node, dict):
        yield node
        for v in node.values():
            if isinstance(v, (list, dict)):
                yield from _walk(v)


def _is_recipe(node: dict) -> bool:
    t = node.get("@type")
    return (t == "Recipe") or (isinstance(t, list) and "Recipe" in t)


def _minutes(iso) -> int:
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?)?", str(iso or "").strip().upper())
    if not m:
        return 0
    d, h, mi = (int(x or 0) for x in m.groups())
    return d * 1440 + h * 60 + mi


def _steps(instr) -> List[str]:
    out: List[str] = []
    if isinstance(instr, str):
        parts = [p for p in re.split(r"\n+|(?<=[.!?])\s{2,}", _strip_tags_keep_newlines(instr)) if p.strip()]
        out += [re.sub(r"^\s*\d+[.)]\s*", "", _strip_tags(p)) for p in parts]
    elif isinstance(instr, list):
        for x in instr:
            out += _steps(x)
    elif isinstance(instr, dict):
        if instr.get("itemListElement"):
            out += _steps(instr["itemListElement"])
        elif instr.get("text") or instr.get("name"):
            out.append(_strip_tags(instr.get("text") or instr.get("name")))
    return [s for s in out if s]


def _strip_tags_keep_newlines(s: str) -> str:
    return html.unescape(re.sub(r"<br\s*/?>|</p>|</li>", "\n", s, flags=re.I))


def _as_list(v) -> List[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [x.strip() for x in v.split(",") if x.strip()]
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    return []


def recipe_from_jsonld(blocks: List[str]) -> Optional[dict]:
    for raw in blocks:
        try:
            data = json.loads(raw.strip())
        except ValueError:
            continue
        for node in _walk(data):
            if not _is_recipe(node):
                continue
            ings = [_strip_tags(i) for i in _as_list_keep(node.get("recipeIngredient"))]
            steps = _steps(node.get("recipeInstructions"))
            if not ings and not steps:
                continue
            y = node.get("recipeYield")
            y = y[0] if isinstance(y, list) and y else y
            ym = re.search(r"\d+", str(y or ""))
            tags = [t.lower() for t in _as_list(node.get("recipeCategory")) + _as_list(node.get("recipeCuisine"))][:4]
            return {
                "title": _strip_tags(node.get("name") or ""),
                "description": _strip_tags(node.get("description") or "")[:300],
                "servings": int(ym.group()) if ym else 0,
                "prepMin": _minutes(node.get("prepTime")),
                "cookMin": _minutes(node.get("cookTime")),
                "ingredients": ings,
                "steps": steps,
                "tags": tags,
                "notes": "",
            }
    return None


def _as_list_keep(v) -> List[str]:
    if isinstance(v, list):
        return [str(x) for x in v if str(x).strip()]
    if isinstance(v, str) and v.strip():
        return [v]
    return []


# --------------------------------------------------------------------------
# Heuristic text -> recipe (captions, plain pages, pasted text)
# --------------------------------------------------------------------------

_EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿⬀-⯿⌀-⏿️‍​]")
_ING_HDR = re.compile(r"^(?:the\s+)?(?:ingredients?|what you.?ll need|you.?ll need|shopping list)\b[\s:]*$", re.I)
_STEP_HDR = re.compile(r"^(?:instructions?|directions?|method|preparation|steps?|how to (?:make|cook)(?: it| this)?|to make(?: it)?|procedure)\b[\s:]*$", re.I)
_STEP_NUM = re.compile(r"^\s*(?:step\s*)?(\d{1,2})\s*[.):]\s+(.+)$", re.I)
_BULLET = re.compile(r"^\s*[•·▪◦●○■□✓✔\-–—*]+\s*")
_QTY_START = re.compile(r"^\s*(?:\d|[½¼¾⅓⅔⅛⅜⅝⅞]|a\s+(?:pinch|dash|handful)|one\s|two\s|three\s|half\s)", re.I)
_STOP = re.compile(r"(?:\btips?\b\s*:|^\s*(?:tip|note|notes|pro tip)\b|save this|follow (?:me|us|for)|recipe credit|credit\s*:|link in bio|comment\s|share this|tag (?:me|us)|^#|^@|\?\s*$)", re.I)
_TAG_OK = {"breakfast", "lunch", "dinner", "dessert", "snack", "appetizer", "vegan", "vegetarian", "keto", "mealprep",
           "italian", "mexican", "asian", "indian", "thai", "mediterranean", "glutenfree", "dairyfree", "lowcarb", "highprotein"}


def _clean(line: str) -> str:
    return re.sub(r"\s+", " ", _EMOJI.sub("", line.replace(" ", " "))).strip()


def _fix_ing(s: str) -> str:
    s = _BULLET.sub("", s).strip()
    return re.sub(r"(\d)-(inch|cm|oz|ounce|lb|pound|g|ml)\b", r"\1 \2", s, flags=re.I)


def _title_case(t: str) -> str:
    if t == t.lower():
        return " ".join(w[:1].upper() + w[1:] for w in t.split(" "))
    return t


def _minutes_in(text: str, key: str) -> int:
    m = re.search(rf"{key}(?:\s*time)?\s*:?\s*(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m)\b", text, re.I)
    if not m:
        return 0
    v = float(m.group(1))
    return int(round(v * (60 if m.group(2).lower().startswith("h") else 1)))


def parse_text(text: str, title_hint: str = "") -> dict:
    """Pull ingredients and steps out of free text. Returns the recipe dict
    plus `found` (False when there is nothing recipe-shaped in the text)."""
    lines = [_clean(l) for l in str(text).replace("\r", "").split("\n")]
    mode = None  # None | 'ing' | 'step' | 'after'
    title, desc = "", ""
    ings: List[str] = []
    steps: List[str] = []
    notes: List[str] = []
    hashtags: List[str] = []
    numbered = False

    for ln in lines:
        if not ln:
            continue
        if ln.startswith("#") and all(w.startswith("#") for w in ln.split()):
            hashtags += [w.lstrip("#").lower() for w in ln.split()]
            continue
        if _ING_HDR.match(ln):
            mode = "ing"
            continue
        if _STEP_HDR.match(ln):
            mode = "step"
            continue
        sm = _STEP_NUM.match(ln)

        if mode == "ing":
            if sm:
                mode, numbered = "step", True
                steps.append(sm.group(2).strip())
            elif _STOP.search(ln) and not _BULLET.match(ln):
                mode = "after"
                _note(ln, notes)
            elif re.match(r"^(?:for (?:the )?)?[A-Za-z][\w &'/-]{1,34}:$", ln):
                ings.append(ln[0].upper() + ln[1:])
            elif _BULLET.match(ln) or _QTY_START.match(ln) or len(ln) <= 70:
                ings.append(_fix_ing(ln))
            else:
                mode = "after"
            continue

        if mode == "step":
            if sm:
                numbered = True
                steps.append(sm.group(2).strip())
            elif _STOP.search(ln):
                mode = "after"
                _note(ln, notes)
            elif steps and not re.search(r"[.!?)]$", steps[-1]):
                steps[-1] += " " + ln          # a wrapped line, not a new thought
            elif not numbered:
                steps.append(ln)
            else:
                mode = "after"
                _note(ln, notes)
            continue

        if mode == "after":
            _note(ln, notes)
            continue

        # no section seen yet
        if sm:
            mode, numbered = "step", True
            steps.append(sm.group(2).strip())
        elif (_BULLET.match(ln) or _QTY_START.match(ln)) and len(ln) <= 90:
            ings.append(_fix_ing(ln))
        elif not title and len(ln) <= 120:
            title = ln
        elif not desc and len(ln) <= 400 and not _STOP.search(ln):
            desc = ln
        else:
            _note(ln, notes)

    steps = [re.sub(r"\s*(?:enjoy|bon app[ée]tit|happy cooking)\W*$", "", s, flags=re.I).strip() for s in steps]
    steps = [s for s in steps if s]
    body = "\n".join(lines)
    sv = re.search(r"(?:serves|servings?|yields?|makes)\s*:?\s*(\d{1,2})\b", body, re.I)
    return {
        "found": len([i for i in ings if not i.endswith(":")]) >= 2 or len(steps) >= 2,
        "title": _title_case(title or _clean(title_hint)),
        "description": desc,
        "servings": int(sv.group(1)) if sv else 0,
        "prepMin": _minutes_in(body, "prep"),
        "cookMin": _minutes_in(body, "cook"),
        "ingredients": ings,
        "steps": steps,
        "tags": [t for t in dict.fromkeys(hashtags) if t in _TAG_OK][:4],
        "notes": "\n".join(notes),
    }


def _note(line: str, notes: List[str]) -> None:
    if re.search(r"\btips?\b|^\s*note|credit|@", line, re.I) and len(line) <= 300:
        notes.append(line)


# --------------------------------------------------------------------------
# Per-site caption extraction
# --------------------------------------------------------------------------

_IG_DESC = re.compile(r'^(?:[\d.,KMkm]+ likes?, [\d.,KMkm]+ comments? - )?(?P<user>[\w.]+) on (?P<date>[^:"]+): "(?P<cap>.*)"\.?\s*$', re.S)


def instagram_caption(page: PageParser) -> Tuple[str, str]:
    """(caption, username) from the page's description meta tag."""
    desc = page.meta.get("og:description") or page.meta.get("description") or ""
    m = _IG_DESC.match(desc.strip())
    if m:
        return m.group("cap").strip(), m.group("user")
    return "", ""


def youtube_description(markup: str) -> str:
    m = re.search(r'"shortDescription":"((?:[^"\\]|\\.)*)"', markup)
    if not m:
        return ""
    try:
        return json.loads('"' + m.group(1) + '"')
    except ValueError:
        return ""


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def extract(url: str, resolver: Callable[[str], List[str]] = _default_resolver) -> dict:
    canonical = normalize_url(url)
    host = _host(canonical)
    warnings: List[str] = []

    # TikTok: the public oEmbed endpoint returns the caption as "title".
    if host.endswith("tiktok.com"):
        try:
            _, _, body = fetch("https://www.tiktok.com/oembed?url=" + quote(canonical, safe=""), resolver, accept="application/json")
            cap = json.loads(body).get("title", "")
            if cap:
                rec = parse_text(cap)
                if rec["found"]:
                    return _result(rec, "caption", canonical, warnings)
                raise _no_recipe(host)
        except (ValueError, KeyError):
            pass

    final, _ctype, markup = fetch(canonical, resolver)
    page = parse_page(markup)

    rec = recipe_from_jsonld(page.ldjson)
    if rec:
        return _result(rec, "recipe-data", final, warnings)

    if host.endswith("instagram.com"):
        cap, user = instagram_caption(page)
        if not cap:
            raise ImportFailure("Instagram didn't show a caption for this post.",
                                "It may be private, removed, or Instagram is asking for a login. Paste the caption or a screenshot instead.")
        rec = parse_text(cap, page.title)
        if not rec["found"]:
            raise _no_recipe(host)
        if user:
            rec["notes"] = (rec["notes"] + "\nPosted by @" + user).strip()
        return _result(rec, "caption", canonical, warnings)

    if host.endswith("youtube.com") or host == "youtu.be":
        desc = youtube_description(markup)
        title = page.meta.get("og:title", "") or page.title
        rec = parse_text(desc, title) if desc else {"found": False}
        if not rec["found"]:
            raise _no_recipe(host)
        rec["title"] = rec["title"] or title
        return _result(rec, "caption", final, warnings)

    rec = parse_text(page.text, page.meta.get("og:title", "") or page.title)
    if not rec["found"]:
        raise _no_recipe(host)
    warnings.append("No structured recipe data on this page; read from the page text, so check it carefully.")
    return _result(rec, "page-text", final, warnings)


def _no_recipe(host: str) -> ImportFailure:
    social = any(h in host for h in ("instagram.com", "tiktok.com", "youtube.com", "youtu.be"))
    return ImportFailure(
        "No recipe was found in the post's text." if social else "No recipe was found on that page.",
        "The recipe may only be spoken in the video, or the caption just says 'link in bio'. "
        "This app reads text only (it doesn't transcribe audio). Paste the recipe text, or screenshot it." if social
        else "Try pasting the recipe text instead.")


def _result(rec: dict, source: str, url: str, warnings: List[str]) -> dict:
    rec = {k: v for k, v in rec.items() if k != "found"}
    rec["source"] = url
    return {"ok": True, "source": source, "recipe": rec, "canonical_url": url, "warnings": warnings}

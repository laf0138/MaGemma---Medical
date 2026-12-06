import html
import json
import pytest
import importer as im

CAPTION = """Sticky, Sweet & Savory Bourbon Chicken 🥃🍗

A weeknight dinner that tastes like takeout.

Ingredients
For the chicken:
- 1.5 lb chicken thighs, cubed
- 1 tbsp olive oil
- salt and pepper
For the sauce:
- 1/4 cup bourbon
- 1/2 cup brown sugar
- 2 tbsp soy sauce
- 1-inch piece ginger, grated

How to make it
1. Season the chicken with salt and pepper.
2. Sear in olive oil until golden, about 6 minutes.
3. Add the sauce and simmer until sticky.

Tip: serve over rice.
Enjoy!
#bourbonchicken #dinner
"""

PUBLIC = lambda h: ["93.184.216.34"]


def test_parse_caption():
    r = im.parse_text(CAPTION)
    assert r["found"]
    assert "Bourbon Chicken" in r["title"]
    ings = " | ".join(i if isinstance(i, str) else json.dumps(i) for i in r["ingredients"])
    assert "chicken thighs" in ings and "bourbon" in ings and "soy sauce" in ings
    assert len(r["steps"]) == 3
    assert r["steps"][0].startswith("Season")
    assert not any("Enjoy" in s for s in r["steps"])


def test_parse_not_a_recipe():
    assert not im.parse_text("Just vibes today, link in bio! #fun")["found"]


def test_inch_fix():
    assert im._fix_ing("1-inch piece ginger").startswith("1 inch")


@pytest.mark.parametrize("raw,expected", [
    ("https://www.instagram.com/reel/DeRauejsxAF/?igsh=abc&utm_source=x", "https://www.instagram.com/reel/DeRauejsxAF/"),
    ("instagram.com/someone/p/ABC123/", "https://www.instagram.com/p/ABC123/"),
    ("https://example.com/r?utm_campaign=a&id=5#frag", "https://example.com/r?id=5"),
    ("example.com/recipe", "https://example.com/recipe"),
])
def test_normalize(raw, expected):
    assert im.normalize_url(raw) == expected


@pytest.mark.parametrize("raw", ["", "ftp://x.com/a", "https://u:p@x.com/", "https://x.com:8080/", "javascript:alert(1)"])
def test_normalize_rejects(raw):
    with pytest.raises(im.ImportFailure):
        im.normalize_url(raw)


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1", "172.16.0.1"])
def test_ssrf_private(ip):
    with pytest.raises(im.ImportFailure):
        im.assert_public_host("https://x.example/", lambda h: [ip])


def test_ssrf_literal_ip():
    with pytest.raises(im.ImportFailure):
        im.assert_public_host("http://127.0.0.1/")


def test_ssrf_public_ok():
    im.assert_public_host("https://example.com/", PUBLIC)


def test_ssrf_redirect_hop(monkeypatch):
    class R:
        status_code = 302
        headers = {"Location": "http://internal.test/"}
        def close(self): pass
    monkeypatch.setattr(im.requests, "get", lambda *a, **k: R())
    resolver = lambda h: ["10.0.0.1"] if h == "internal.test" else ["93.184.216.34"]
    with pytest.raises(im.ImportFailure, match="private"):
        im.fetch("https://example.com/", resolver)


def test_size_cap(monkeypatch):
    class R:
        status_code = 200
        headers = {"Content-Type": "text/html"}
        encoding = "utf-8"
        def iter_content(self, n):
            for _ in range(100): yield b"x" * 65536
        def close(self): pass
    monkeypatch.setattr(im.requests, "get", lambda *a, **k: R())
    with pytest.raises(im.ImportFailure, match="too large"):
        im.fetch("https://example.com/", PUBLIC)


def _page(monkeypatch, html, ctype="text/html"):
    class R:
        status_code = 200
        headers = {"Content-Type": ctype}
        encoding = "utf-8"
        def iter_content(self, n): yield html.encode()
        def close(self): pass
    monkeypatch.setattr(im.requests, "get", lambda *a, **k: R())


def test_jsonld(monkeypatch):
    ld = {"@context": "https://schema.org", "@type": "Recipe", "name": "Pancakes", "recipeYield": "4 servings",
          "prepTime": "PT10M", "cookTime": "PT15M",
          "recipeIngredient": ["1 cup flour", "2 eggs"],
          "recipeInstructions": [{"@type": "HowToStep", "text": "Mix."}, {"@type": "HowToStep", "text": "Fry."}]}
    _page(monkeypatch, f'<html><head><script type="application/ld+json">{json.dumps(ld)}</script></head></html>')
    r = im.extract("https://example.com/p", PUBLIC)
    assert r["source"] == "recipe-data" and r["recipe"]["title"] == "Pancakes"
    assert r["recipe"]["prepMin"] == 10 and r["recipe"]["cookMin"] == 15
    assert len(r["recipe"]["steps"]) == 2


def test_instagram_og_prefix_stripped(monkeypatch):
    desc = html.escape('vitahive_official on October 9, 2026: "' + CAPTION + '"')
    _page(monkeypatch, f'<html><head><meta property="og:description" content="{desc}"></head></html>')
    r = im.extract("https://www.instagram.com/reel/DeRauejsxAF/?igsh=1", PUBLIC)
    assert r["source"] == "caption"
    assert r["canonical_url"] == "https://www.instagram.com/reel/DeRauejsxAF/"
    assert "vitahive_official" not in r["recipe"]["title"]
    assert len(r["recipe"]["steps"]) == 3


def test_instagram_no_caption(monkeypatch):
    _page(monkeypatch, "<html><head></head><body>Log in</body></html>")
    with pytest.raises(im.ImportFailure):
        im.extract("https://www.instagram.com/reel/XYZ/", PUBLIC)


def test_social_without_recipe(monkeypatch):
    desc = html.escape('someone on May 1, 2026: "Just vibes #fun"')
    _page(monkeypatch, f'<html><head><meta property="og:description" content="{desc}"></head></html>')
    with pytest.raises(im.ImportFailure, match="No recipe"):
        im.extract("https://www.instagram.com/p/ABC/", PUBLIC)

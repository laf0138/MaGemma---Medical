import pytest
import importer as im
import server

H = {"Content-Type": "application/json"}


def mk(extract=None, **kw):
    app = server.create_app(extract=extract or (lambda u: {"ok": True, "recipe": {"title": "T"}, "canonical_url": u, "warnings": []}), **kw)
    return app.test_client()


def test_health():
    assert mk().get("/api/health", base_url="http://localhost:8765").json["ok"]


def test_bad_host():
    assert mk().get("/api/health", base_url="http://evil.com").status_code == 403


def test_ipv6_host_allowed():
    assert mk().get("/api/health", base_url="http://[::1]:8765").status_code == 200


def test_cross_origin_blocked():
    r = mk().post("/api/import", json={"url": "x.com"}, base_url="http://localhost:8765", headers={"Origin": "https://evil.com"})
    assert r.status_code == 403


def test_same_origin_ok():
    r = mk().post("/api/import", json={"url": "x.com"}, base_url="http://localhost:8765", headers={"Origin": "http://localhost:8765"})
    assert r.status_code == 200


def test_requires_json():
    r = mk().post("/api/import", data="url=x", base_url="http://localhost:8765", content_type="text/plain")
    assert r.status_code == 415


def test_bad_body():
    assert mk().post("/api/import", json={"url": 5}, base_url="http://localhost:8765").status_code == 400


def test_failure_mapped():
    def boom(u): raise im.ImportFailure("nope", "try x", 422)
    r = mk(boom).post("/api/import", json={"url": "a.com"}, base_url="http://localhost:8765")
    assert r.status_code == 422 and r.json == {"ok": False, "error": "nope", "hint": "try x"}


def test_internal_error_hidden():
    def boom(u): raise RuntimeError("secret path /etc")
    r = mk(boom).post("/api/import", json={"url": "a.com"}, base_url="http://localhost:8765")
    assert r.status_code == 500 and "secret" not in r.get_data(as_text=True)


def test_rate_limit():
    c = mk(rate_per_minute=2)
    codes = [c.post("/api/import", json={"url": "a.com"}, base_url="http://localhost:8765").status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_too_large():
    r = mk().post("/api/parse", json={"text": "a" * 300_000}, base_url="http://localhost:8765")
    assert r.status_code == 413


def test_parse_endpoint():
    r = mk().post("/api/parse", json={"text": "Toast\n\nIngredients\n- 2 slices bread\n- butter\n\nSteps\n1. Toast the bread.\n2. Butter it."}, base_url="http://localhost:8765")
    assert r.status_code == 200 and r.json["recipe"]["steps"]


def test_parse_no_recipe():
    r = mk().post("/api/parse", json={"text": "hello there"}, base_url="http://localhost:8765")
    assert r.status_code == 422


def test_index_served():
    r = mk().get("/", base_url="http://localhost:8765")
    assert r.status_code == 200 and b"Recipe Box" in r.data

"""SPA serving: client-side routes fall back to index.html, which browsers must revalidate (it names the hashed
bundles of the current build); built files and API prefixes behave as before."""
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hspkit.web import mount_spa


def _app(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "index-abc.js").write_text("console.log(1)")
    (tmp_path / "index.html").write_text("<script src='/assets/index-abc.js'></script>")
    (tmp_path / "favicon.svg").write_text("<svg/>")
    app = FastAPI()
    mount_spa(app, tmp_path, "Test")
    return TestClient(app)


def test_index_and_client_routes_are_not_cached(tmp_path):
    client = _app(tmp_path)
    for path in ("/", "/delego", "/delego/chat/abc"):
        r = client.get(path)
        assert r.status_code == 200
        assert "index-abc.js" in r.text
        assert r.headers["cache-control"] == "no-cache"


def test_built_files_and_api_prefixes(tmp_path):
    client = _app(tmp_path)
    r = client.get("/favicon.svg")
    assert r.status_code == 200 and r.text == "<svg/>"
    assert "cache-control" not in r.headers
    assert client.get("/assets/index-abc.js").status_code == 200
    assert client.get("/api/v1/unknown").status_code == 404

"""Built frontend files are cached by the browser; the page itself is always revalidated."""

from __future__ import annotations

import gzip
import os

import pytest

import viewer.http_helpers

IMMUTABLE = "public, max-age=31536000, immutable"
BUNDLE = "/assets/index-BUDTp3DL.js"


@pytest.fixture
def dist(monkeypatch, tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<!doctype html><title>v1</title>")
    (tmp_path / "vite.svg").write_text("<svg/>")
    (tmp_path / "assets" / "index-BUDTp3DL.js").write_text("console.log('v1')")
    (tmp_path / "assets" / "logo.svg").write_text("<svg/>")
    monkeypatch.setattr(viewer.http_helpers, "STATIC_DIR", tmp_path)
    return tmp_path


def test_a_hashed_bundle_is_never_asked_for_again(viewer_client, dist):
    response = viewer_client.get(BUNDLE)
    assert response.status_code == 200
    assert response.text == "console.log('v1')"
    assert response.headers["cache-control"] == IMMUTABLE


@pytest.mark.parametrize(
    "path", ["/", "/index.html", "/strategies", "/vite.svg", "/assets/logo.svg"]
)
def test_a_file_whose_name_does_not_change_is_revalidated(viewer_client, dist, path):
    """Without the header a browser guesses, and can show an old page after a new build."""
    response = viewer_client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize("path", ["/", "/strategies", "/vite.svg", BUNDLE])
def test_an_unchanged_file_is_answered_without_a_body(viewer_client, dist, path):
    first = viewer_client.get(path)
    again = viewer_client.get(path, headers={"If-None-Match": first.headers["etag"]})
    assert (again.status_code, again.content) == (304, b"")
    assert again.headers["etag"] == first.headers["etag"]
    assert again.headers["cache-control"] == first.headers["cache-control"]


def test_a_proxy_that_weakened_the_tag_still_gets_no_body(viewer_client, dist):
    tag = viewer_client.get(BUNDLE).headers["etag"].removeprefix("W/")
    assert viewer_client.get(BUNDLE, headers={"If-None-Match": f"W/{tag}"}).status_code == 304


def test_a_new_build_reaches_a_browser_that_has_the_old_page(viewer_client, dist):
    first = viewer_client.get("/strategies")
    index = dist / "index.html"
    index.write_text("<!doctype html><title>v2</title>")
    os.utime(index, (2_000_000_000, 2_000_000_000))
    again = viewer_client.get("/strategies", headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 200
    assert "v2" in again.text


def test_a_missing_bundle_is_not_cached(viewer_client, dist):
    response = viewer_client.get("/assets/index-AAAAAAAA.js")
    assert response.status_code == 404
    assert "immutable" not in response.headers.get("cache-control", "")


def _raw(client, path: str, encoding: str, **headers: str):
    with client.stream("GET", path, headers={"Accept-Encoding": encoding, **headers}) as response:
        return response, b"".join(response.iter_raw())


@pytest.mark.parametrize("path", ["/", "/strategies", "/vite.svg", BUNDLE])
def test_text_files_travel_compressed(viewer_client, dist, path):
    plain, content = _raw(viewer_client, path, "identity")
    packed, body = _raw(viewer_client, path, "gzip, br")
    assert "content-encoding" not in plain.headers
    assert packed.headers["content-encoding"] == "gzip"
    assert packed.headers["content-length"] == str(len(body))
    assert gzip.decompress(body) == content
    assert packed.headers["content-type"] == plain.headers["content-type"]
    # One name, two bodies: a shared cache must keep them apart.
    assert packed.headers["etag"] != plain.headers["etag"]
    assert plain.headers["vary"] == packed.headers["vary"] == "Accept-Encoding"


def test_an_image_is_not_compressed_again(viewer_client, dist):
    (dist / "photo.png").write_bytes(b"\x89PNG" + b"0" * 2000)
    response, body = _raw(viewer_client, "/photo.png", "gzip")
    assert "content-encoding" not in response.headers
    assert len(body) == 2004


def test_a_part_of_a_file_is_cut_from_the_plain_bytes(viewer_client, dist):
    response, body = _raw(viewer_client, BUNDLE, "gzip", Range="bytes=0-6")
    assert (response.status_code, body) == (206, b"console")


def test_a_rebuilt_file_is_compressed_again(viewer_client, dist):
    _raw(viewer_client, "/vite.svg", "gzip")
    (dist / "vite.svg").write_text("<svg id='new'/>")
    os.utime(dist / "vite.svg", (2_000_000_000, 2_000_000_000))
    assert gzip.decompress(_raw(viewer_client, "/vite.svg", "gzip")[1]) == b"<svg id='new'/>"

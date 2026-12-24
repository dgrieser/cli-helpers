"""Check the link parsing, the capture of the page's answers and the whiteboard rendering."""
import hashlib
import io
import json
import re
import runpy
import shutil
import subprocess
import sys
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOL = runpy.run_path(str(ROOT / "claude-artifact-export"))
SLUG = "44d00f3f-02d6-4ca8-9b03-a25f5e84b5ae"
ORG = "0b8f2a58-7b15-47ee-b0e7-1f4e6c373c1d"


@pytest.mark.parametrize("value, url", [
    ("https://claude.ai/artifact/9VqtAfPgutH1QyxZKZ7eHj?sk=secret",
     "https://claude.ai/artifact/9VqtAfPgutH1QyxZKZ7eHj"),
    ("9VqtAfPgutH1QyxZKZ7eHj", "https://claude.ai/artifact/9VqtAfPgutH1QyxZKZ7eHj"),
])
def test_artifact_url_drops_the_share_key(value, url):
    assert TOOL["artifact_url"](value) == url


@pytest.mark.parametrize("value", ["https://example.com/artifact/abc123", "not a link!"])
def test_artifact_url_refuses_other_links(value):
    with pytest.raises(ValueError):
        TOOL["artifact_url"](value)


def db_call(collection, docs):
    url = f"https://claude.ai/api/frame/db/{SLUG}/call?org={ORG}&src=first"
    post = json.dumps({"token": "t", "verb": "query", "collection": collection, "limit": 1000})
    return url, post, json.dumps({"docs": docs, "nextCursor": ""})


def test_capture_collects_the_whiteboard_of_the_opened_artifact():
    capture = TOOL["Capture"]()
    capture.requested(f"https://claude.ai/api/frame/{SLUG}?org={ORG}&via=user_open&bk=initial")
    capture.requested(f"https://claude.ai/api/frame/{'1' * 8}-0000-0000-0000-{'0' * 12}?org={ORG}&via=user_open")
    assert capture.slug == SLUG
    capture.take(*db_call("board", [{"id": "meta", "data": {"title": "Board", "order": ["e1"]}}]))
    capture.take(*db_call("elements", [{"id": "e1", "data": {"type": "text", "x": 0, "y": 0, "text": "Hi"}}]))
    other = f"https://claude.ai/api/frame/db/{'2' * 8}-0000-0000-0000-{'0' * 12}/call?org={ORG}"
    capture.take(other, json.dumps({"verb": "query", "collection": "elements"}), json.dumps({"docs": [{"id": "x"}]}))
    assert not capture.complete()  # the page may still be loading
    capture.last_data = time.monotonic() - TOOL["QUIET_SECONDS"]
    assert capture.complete()
    capture.settle()
    assert (capture.kind, capture.title) == ("whiteboard", "Board")
    assert list(capture.collections["elements"]) == ["e1"]


def test_capture_takes_a_page_by_its_title():
    capture = TOOL["Capture"]()
    capture.requested(f"https://claude.ai/api/frame/{SLUG}?org={ORG}&via=user_open")
    capture.index_html = "<!DOCTYPE html><title>Tip &amp; calculator</title><p>hi</p>"
    capture.last_data = time.monotonic() - TOOL["QUIET_SECONDS"]
    capture.started -= TOOL["PAGE_SETTLE_SECONDS"]
    assert capture.complete()
    capture.settle()
    assert (capture.kind, capture.title) == ("page", "Tip & calculator")


def board(elements, order=None):
    return {
        "board": {"meta": {"data": {"title": "Test <board>", "order": order or list(elements)}}},
        "elements": {key: {"id": key, "data": data} for key, data in elements.items()},
    }


def test_render_draws_each_kind_of_element():
    page = TOOL["render_whiteboard"](board({
        "e1": {"type": "container", "x": 0, "y": 0, "w": 400, "h": 300, "text": "Section"},
        "e2": {"type": "shape", "kind": "rounded", "x": 20, "y": 20, "w": 120, "h": 60, "color": "blue",
               "text": "**Box**\n- one"},
        "e3": {"type": "note", "x": 200, "y": 20, "w": 120, "h": 120, "color": "green", "text": "Idea",
               "author": "Dude"},
        "e4": {"type": "arrow", "from": "e2", "to": "e3", "label": "goes"},
        "e5": {"type": "table", "x": 20, "y": 160, "cols": {"c1": {"at": 1, "w": 100}},
               "rows": {"r1": {"at": 1, "c1": "Head"}, "r2": {"at": 2, "c1": "Cell"}},
               "fills": {"r2": {"c1": "yellow"}}},
        "e6": {"type": "text", "x": 0, "y": -80, "size": "title", "text": "[GitLab](https://gitlab.example/x)"},
        "e7": {"type": "stroke", "x": 0, "y": 320, "points": [0, 0, 50, 10]},
    }), "fallback", "https://claude.ai/artifact/abc")
    assert "<title>Test &lt;board&gt;</title>" in page
    assert '<div class="section-title">Section</div>' in page
    assert "<b>Box</b>" in page and "<li>one</li>" in page
    assert '<div class="author">Dude</div>' in page
    assert "goes</text>" in page and "marker-end" in page
    assert "<th><div>Head</div></th>" in page and 'background:#fff3bf' in page
    assert '<a href="https://gitlab.example/x">GitLab</a>' in page
    assert "<polyline" in page


def test_render_keeps_board_text_inert():
    page = TOOL["render_whiteboard"](board({
        "e1": {"type": "shape", "x": 0, "y": 0, "w": 100, "h": 50, "text": "<script>alert(1)</script>",
               "color": "#fff;background:url(https://evil.example)", "stroke": "red\"onclick=\"x"},
        "e2": {"type": "text", "x": 0, "y": 100, "text": "[x](javascript:alert(1))"},
        "e3": {"type": "link", "x": 0, "y": 200, "w": 320, "h": 56, "href": "javascript:alert(1)"},
        "e4": {"type": "image", "x": 0, "y": 300, "w": 50, "h": 50, "src": "https://evil.example/a.png",
               "alt": "<b>pic</b>"},
        "e5": {"type": "shape", "x": "<b>", "y": None, "w": "NaN", "h": 10, "text": "odd numbers"},
    }), None, "https://claude.ai/artifact/abc")
    assert "<script>" not in page
    assert "evil.example" not in page
    assert "onclick" not in page
    assert 'href="javascript' not in page
    assert "Picture: &lt;b&gt;pic&lt;/b&gt;" in page
    assert "odd numbers" in page


def test_render_puts_each_page_under_its_name():
    collections = board({
        "e1": {"type": "text", "x": 0, "y": 0, "text": "first"},
        "e2": {"type": "text", "x": 0, "y": 0, "text": "second", "page": "p2"},
    })
    collections["board"]["pages"] = {"data": {"pages": {"p2": {"name": "More", "at": 2},
                                                       "p1": {"name": "Start", "at": 1},
                                                       "p3": {"name": "Old", "at": 3, "gone": True}}}}
    page = TOOL["render_whiteboard"](collections, None, "https://claude.ai/artifact/abc")
    assert page.index("Start") < page.index("first") < page.index("More") < page.index("second")


def test_capture_waits_for_the_board_rather_than_its_app_page():
    capture = TOOL["Capture"]()
    capture.requested(f"https://claude.ai/api/frame/{SLUG}?org={ORG}&via=user_open")
    capture.index_html = "<title>Whiteboard app</title>"
    capture.last_data = time.monotonic() - TOOL["QUIET_SECONDS"]
    capture.outstanding = 1  # the board's documents are still loading
    assert not capture.complete()
    capture.outstanding = 0
    capture.take(*db_call("board", [{"id": "meta", "data": {"title": "Board"}}]))
    capture.take(*db_call("elements", []))
    capture.last_data = time.monotonic() - TOOL["QUIET_SECONDS"]
    assert capture.complete()
    capture.settle()
    assert capture.kind == "whiteboard"


def test_capture_needs_the_html_of_a_page_with_a_database():
    capture = TOOL["Capture"]()
    capture.requested(f"https://claude.ai/api/frame/{SLUG}?org={ORG}&via=user_open")
    capture.take(*db_call("votes", [{"id": "v1", "data": {"n": 1}}]))
    capture.last_data = time.monotonic() - TOOL["QUIET_SECONDS"]
    assert not capture.complete()
    capture.index_html = "<title>Poll</title>"
    capture.started -= TOOL["PAGE_SETTLE_SECONDS"]
    assert capture.complete()


def test_render_leaves_out_deleted_pages_and_keeps_marker_ids_apart():
    collections = board({
        "a": {"type": "arrow", "from": [0, 0], "to": [10, 10], "color": "blue"},
        "b": {"type": "arrow", "from": [0, 0], "to": [10, 10], "color": "green", "page": "p2"},
        "c": {"type": "text", "x": 0, "y": 0, "text": "DELETED CONTENT", "page": "p3"},
    })
    collections["board"]["pages"] = {"data": {"pages": {"p1": {"name": "One", "at": 1},
                                                       "p2": {"name": "Two", "at": 2},
                                                       "p3": {"name": "Old", "at": 3, "gone": True}}}}
    page = TOOL["render_whiteboard"](collections, None, "https://claude.ai/artifact/abc")
    assert "DELETED CONTENT" not in page
    ids = re.findall(r'<marker id="([^"]+)"', page)
    assert len(ids) == len(set(ids)) == 4


def test_capture_gives_an_untyped_page_time_to_turn_out_a_whiteboard():
    capture = TOOL["Capture"]()
    capture.requested(f"https://claude.ai/api/frame/{SLUG}?org={ORG}&via=user_open")
    capture.index_html = "<title>App</title>"
    capture.last_data = time.monotonic() - TOOL["QUIET_SECONDS"]
    assert not capture.complete()
    capture.started -= TOOL["PAGE_SETTLE_SECONDS"]
    assert capture.complete()


def test_capture_ignores_database_errors():
    capture = TOOL["Capture"]()
    capture.requested(f"https://claude.ai/api/frame/{SLUG}?org={ORG}&via=user_open")
    url, post, _ = db_call("elements", [])
    capture.take(url, post, json.dumps({"type": "error", "error": {"message": "nope"}}))
    assert capture.collections == {}


def test_render_keeps_text_readable_and_skips_broken_arrows():
    page = TOOL["render_whiteboard"](board({
        "e1": {"type": "shape", "x": 0, "y": 0, "w": 100, "h": 50, "color": "#ffffff", "text": "light"},
        "e2": {"type": "shape", "x": 0, "y": 100, "w": 100, "h": 50, "color": "#1e1e1e", "text": "dark"},
        "e3": {"type": "arrow", "from": {"x": 1}, "to": [1, 2]},
        "e4": {"type": "arrow", "from": [0], "to": "e1"},
    }), None, "https://claude.ai/artifact/abc")
    assert re.search(r'color:#1e1e1e"><div><div>light', page)
    assert re.search(r'color:#ffffff"><div><div>dark', page)
    assert "<polyline" not in page


def test_capture_counts_the_settle_time_from_the_artifacts_first_request():
    capture = TOOL["Capture"]()
    capture.started -= 60  # a long login before the artifact loaded
    capture.requested(f"https://claude.ai/api/frame/{SLUG}?org={ORG}&via=user_open")
    capture.index_html = "<title>App</title>"
    capture.last_data = time.monotonic() - TOOL["QUIET_SECONDS"]
    assert not capture.complete()


def test_capture_for_json_needs_no_page():
    capture = TOOL["Capture"](raw=True)
    capture.requested(f"https://claude.ai/api/frame/{SLUG}?org={ORG}&via=user_open")
    capture.take(*db_call("votes", [{"id": "v1", "data": {"n": 1}}]))
    capture.last_data = time.monotonic() - TOOL["QUIET_SECONDS"]
    capture.started -= TOOL["PAGE_SETTLE_SECONDS"]
    assert capture.complete()


def test_output_path_keeps_earlier_exports(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "My-board.html").write_text("old")
    assert TOOL["output_path"](None, "My board", ".html") == (Path("My-board-2.html"), "x")
    assert TOOL["output_path"]("out.html", "My board", ".html") == (Path("out.html"), "w")


def test_capture_takes_a_known_page_even_with_board_like_collections():
    capture = TOOL["Capture"]()
    capture.requested(f"https://claude.ai/api/frame/{SLUG}?org={ORG}&via=user_open")
    capture.kind = "html"
    capture.take(*db_call("board", []))
    capture.take(*db_call("elements", []))
    capture.last_data = time.monotonic() - TOOL["QUIET_SECONDS"]
    assert not capture.complete()
    capture.index_html = "<title>Game</title>"
    assert capture.complete()


def test_output_path_shortens_long_titles(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path, _ = TOOL["output_path"](None, "界" * 85, ".html")
    assert len(path.name.encode()) <= 255


@pytest.mark.parametrize("answer", [[], None, {"entries": {SLUG: None}}, {"entries": []}])
def test_capture_ignores_odd_lookups(answer):
    capture = TOOL["Capture"]()
    capture.requested(f"https://claude.ai/api/frame/{SLUG}?org={ORG}&via=user_open")
    capture.take(f"https://claude.ai/api/frame/artifact/lookup/{SLUG}?org={ORG}", None, json.dumps(answer))
    assert (capture.kind, capture.title) == (None, None)


@pytest.mark.parametrize("value", [SLUG, f"claude.ai/artifact/{SLUG}/",
                                    f"https://claude.ai/code/artifact/{SLUG}",
                                    f"https://claude.ai/code/artifact/live/{SLUG}"])
def test_accept_full_and_short_links(value):
    assert TOOL["artifact_url"](value) == f"https://claude.ai/artifact/{SLUG}"


def test_separate_navigation_from_public_metadata():
    url = "claude.ai/artifact/abc123?sk=a%2Bb&utm_source=tracking#page2"
    assert TOOL["artifact_url"](url, navigation=True) == "https://claude.ai/artifact/abc123?sk=a%2Bb#page2"
    assert TOOL["artifact_url"](url) == "https://claude.ai/artifact/abc123"


@pytest.mark.parametrize("value", ["claude.ai/artifact/../abc123", "https://claude.ai/artifact/",
                                    "https://claude.ai@example.org/artifact/abc123",
                                    "https://example.org@claude.ai/artifact/abc123",
                                    "https://claude.ai/artifact/abc123/more"])
def test_reject_ambiguous_urls(value):
    with pytest.raises(ValueError):
        TOOL["artifact_url"](value)


URL = f"https://claude.ai/artifact/{SLUG}"
FRAME = f"https://claude.ai/api/frame/{SLUG}?org={ORG}&via=user_open"


def captured(loaded=True):
    c = TOOL["Capture"]()
    c.requested(FRAME)
    c.take(FRAME, None, json.dumps({"typeTitle": "Whiteboard", "type": {"slug": "foo"},
                                    "title": "Plan", "ver": "v1", "dbUsage": {"documents": 2},
                                    "assetToken": "keep-private", "share_key": "keep-private"}))
    if loaded:
        c.take(*db_call("board", [{"id": "meta", "data": {"order": ["e"]}}]))
        c.take(*db_call("elements", [{"id": "e", "data": {"type": "text", "text": "searchable"}}]))
    return c


def test_blocked_queries_never_promote_the_app_shell():
    c = captured(False)
    c.index_html = "<html><title>not the board</title></html>"
    c.started -= 40
    c.last_data = time.monotonic() - 10
    for name in ("board", "elements"):
        c.requested(*db_call(name, [])[:2])
    assert not c.complete()
    c.settle()
    assert c.kind == "whiteboard" and c.title == "Plan"
    assert c.data_error()


def test_retry_and_query_pagination_require_all_responses():
    c = captured()
    url, post, body = db_call("elements", [])
    c.requested(url, post)
    assert c.data_error()
    c.take(url, post, json.dumps({"docs": [], "nextCursor": "more"}))
    assert c.data_error()
    other = {**json.loads(post), "cursor": "more", "where": ["other"]}
    c.take(url, json.dumps(other), body)
    assert c.data_error()
    c.take(url, json.dumps({**json.loads(post), "cursor": "more", "limit": 1}), body)
    assert not c.data_error()
    c.requested(url, post)
    c.take(url, post, json.dumps({"docs": [], "nextCursor": "more"}))
    assert not c.next_pages and not c.data_error()
    c.take(url, post, json.dumps({"docs": [], "nextCursor": "changed"}))
    assert c.next_pages and c.data_error()
    c.take(url, post, body)
    assert not c.data_error()
    c.documents += 1
    assert c.data_error()


def viewer(c, native=b"png", shot=b"screen"):
    return SimpleNamespace(result=c, native_png=Mock(return_value=native), screenshot=Mock(return_value=shot),
                           asset=Mock(return_value=None))


def bundle(v, strict=False):
    data, suffix = TOOL["export"](v, URL, "zip", strict)
    assert suffix == ".zip"
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.testzip() is None
        return {name: archive.read(name) for name in archive.namelist()}


def test_zip_includes_both_renderings_and_data_without_session_metadata():
    v = viewer(captured())
    files = bundle(v, strict=True)
    assert set(files) == {"board.png", "board.html", "data.json", "manifest.json"}
    assert files["board.png"] == b"png" and b"searchable" in files["board.html"]
    assert json.loads(files["data.json"])["collections"]["elements"][0]["id"] == "e"
    manifest = json.loads(files["manifest.json"])
    assert manifest["version"] == "v1" and manifest["warnings"] == []
    assert b"keep-private" not in b"".join(files.values())
    v.screenshot.assert_not_called()


def test_zip_keeps_uploaded_images_and_unmodified_documents():
    c = captured()
    c.collections["elements"]["e"]["data"] = {"type": "image", "src": "_blob/123"}
    v = viewer(c)
    v.asset.return_value = b"\x89PNGdata"
    files = bundle(v)
    assert files["_blob/123"] == v.asset.return_value
    assert b"data:image/png;base64," in files["board.html"]
    assert b'"_blob/123"' in files["data.json"]


def test_zip_lists_missing_data_and_strict_rejects_it():
    v = viewer(captured(False))
    files = bundle(v)
    assert "data.json" not in files
    assert b"data:image/png;base64," in files["board.html"]
    assert "data.json omitted" in " ".join(json.loads(files["manifest.json"])["warnings"])
    with pytest.raises(RuntimeError):
        bundle(v, strict=True)


def test_page_archive_saves_verified_relative_files_only():
    c = TOOL["Capture"]()
    c.index_html = '<script src="js/app.js"></script>'
    file = {"path": "js/app.js", "sha256": hashlib.sha256(b"hello").hexdigest()}
    c.files = [file, {**file, "path": "../data.json"}, {**file, "path": "bad", "sha256": "wrong"}]
    v = viewer(c)
    v.asset.return_value = b"hello"
    files = bundle(v)
    assert set(files) == {"page/index.html", "page/js/app.js", "manifest.json"}
    assert files["page/js/app.js"] == b"hello"
    assert len(json.loads(files["manifest.json"])["warnings"]) == 2
    v.native_png.assert_not_called()
    with pytest.raises(RuntimeError):
        bundle(v, strict=True)


def test_auto_warns_when_only_page_data_is_available(capsys):
    c = TOOL["Capture"]()
    c.requested(FRAME)
    c.take(*db_call("items", [{"id": "item"}]))
    data, suffix = TOOL["export"](viewer(c), URL, "auto", False)
    assert suffix == ".json" and json.loads(data)["collections"]["items"] == [{"id": "item"}]
    assert "published HTML unavailable" in capsys.readouterr().err


def test_auto_prefers_native_and_falls_back_to_html_before_screenshot():
    v = viewer(captured())
    assert TOOL["export"](v, URL, "auto", False) == (b"png", ".png")
    v.native_png.side_effect = RuntimeError("no menu")
    assert b"searchable" in TOOL["export"](v, URL, "auto", False)[0]
    v.screenshot.assert_not_called()
    v.result = captured(False)
    assert TOOL["export"](v, URL, "auto", False) == (b"screen", ".png")


@pytest.mark.parametrize("fmt", ["auto", "png", "html", "json", "zip"])
def test_strict_does_not_substitute_fallbacks(fmt):
    v = viewer(captured(False), native=None)
    with pytest.raises(RuntimeError):
        TOOL["export"](v, URL, fmt, True)
    v.screenshot.assert_not_called()


def test_explicit_format_never_returns_another_type():
    v = viewer(captured(False))
    with pytest.raises(RuntimeError):
        TOOL["export"](v, URL, "json", False)
    v.native_png.assert_not_called()
    assert b"data:image/png;base64," in TOOL["export"](v, URL, "html", False)[0]
    v.native_png.return_value = None
    assert TOOL["export"](v, URL, "png", False) == (b"screen", ".png")
    v.screenshot.return_value = None
    with pytest.raises(RuntimeError):
        TOOL["export"](v, URL, "auto", False)


def test_download_events_must_match_origin_frame_guid_and_completion():
    v = TOOL["Viewer"](Mock(), captured(), time.monotonic()+1, print)
    v.downloading = True
    v.main_frame = "top"
    begin = {"url": "blob:https://claude.ai/file", "suggestedFilename": "test.png",
             "frameId": "top", "guid": "ab-cd"}
    for mismatch in ({"frameId": "other"}, {"url": "https://example.org/"}, {"guid": "../outside"}):
        v.event("Browser.downloadWillBegin", {**begin, **mismatch}, None)
        assert v.guid is None
    v.event("Browser.downloadWillBegin", begin, None)
    end = {"state": "completed", "receivedBytes": 55, "guid": "ab-cd"}
    v.event("Browser.downloadProgress", {**end, "guid": "other"}, None)
    assert v.download is None
    v.event("Browser.downloadProgress", end, None)
    assert v.download == 55


@pytest.mark.parametrize("retry", [True, False])
def test_normal_chrome_offscreen_until_interaction_required(monkeypatch, tmp_path, retry):
    calls = []

    @contextmanager
    def session(chrome, profile, directory, arguments):
        calls.append((profile, arguments))
        yield Mock()

    def load(self, url, visible, fmt, strict):
        if retry and not visible:
            raise TOOL["NeedsInteraction"]("login")
        self.result.index_html = "<title>OK</title>"

    monkeypatch.setattr(TOOL["chrome_helpers"], "chrome_session", session)
    monkeypatch.setattr(TOOL["Viewer"], "load", load)
    args = SimpleNamespace(timeout=10, artifact=SLUG, format="auto", strict=False)
    assert TOOL["run"]("chrome", tmp_path, None, args)[:2] == (b"<title>OK</title>", ".html")
    assert len(calls) == 1 + retry
    assert "--ozone-platform=headless" in calls[0][1] and "--headless" not in calls[0][1]
    if retry:
        assert calls[1] == (tmp_path, ["--ozone-platform-hint=auto"])


def test_cli_preserves_binary_stdout_and_existing_files(monkeypatch, capsysbinary, tmp_path):
    run = Mock(return_value=(b"\x89PNG\x00\xff", ".png", captured()))
    monkeypatch.setitem(TOOL["main"].__globals__, "run", run)
    monkeypatch.setattr(TOOL["chrome_helpers"], "find_chrome", lambda: "chrome")
    monkeypatch.setattr(sys, "argv", ["tool", "-c", "-o", "-", "-f", "png", SLUG])
    assert TOOL["main"]() == 0
    assert capsysbinary.readouterr().out == b"\x89PNG\x00\xff"
    path = tmp_path / "out.zip"
    path.write_bytes(b"old")
    run.side_effect = RuntimeError("incomplete")
    monkeypatch.setattr(sys, "argv", ["tool", "-c", "-o", str(path), SLUG])
    assert TOOL["main"]() == 1
    assert run.call_args.args[-1].format == "zip"
    assert path.read_bytes() == b"old"


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node for the in-frame asset reader")
def test_asset_preserves_empty_file(monkeypatch):
    v = TOOL["Viewer"](Mock(), captured(), time.monotonic() + 10, print)

    def frame(code):
        js = """
          const location = new URL('https://example.test/_f/v1/');
          const AbortSignal = {timeout: () => null};
          const fetch = async url => ({ok: url.pathname.endsWith('/empty.css'), blob: () => ({size: 0})});
        """
        return json.loads(subprocess.check_output(
            ["node", "-e", js + code + ".then(value => console.log(JSON.stringify(value)))"]))

    monkeypatch.setattr(v, "frame", frame)
    assert v.asset("empty.css") == b""
    assert v.asset("gone.css") is None


def test_native_png_verification_rejects_empty_or_truncated_images():
    image = pytest.importorskip("PIL.Image")
    from claude_browser import checked_png

    pixels = image.new("RGB", (20, 20), "white")
    buf = io.BytesIO()
    pixels.save(buf, "PNG")
    with pytest.raises(RuntimeError, match="blank"):
        checked_png(buf.getvalue())
    pixels.putpixel((0, 0), (0, 0, 0))
    buf = io.BytesIO()
    pixels.save(buf, "PNG")
    assert checked_png(buf.getvalue()) == buf.getvalue()
    with pytest.raises((OSError, RuntimeError, SyntaxError)):
        checked_png(buf.getvalue()[:-15])

@pytest.mark.parametrize("fmt", ["html", "zip"])
@pytest.mark.parametrize("state", ["in_flight", "next_page", "failed", "stalled"])
def test_cached_board_waits_for_data_before_image_fallback(monkeypatch, fmt, state):
    now = [0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    c = captured()
    url, post, body = db_call("elements", [])
    c.requested(url, post)
    if state == "next_page":
        c.take(url, post, json.dumps({"docs": [], "nextCursor": "next"}))
        post = json.dumps({**json.loads(post), "cursor": "next"})
    elif state != "failed":
        c.outstanding = 1
    dev = Mock()
    dev.call.return_value = {"frameId": "main"}
    v = TOOL["Viewer"](dev, c, 100, print)
    v.evaluate = Mock(return_value=False)
    v.frame = Mock(return_value=True)

    def pump(seconds):
        now[0] += 1
        if now[0] == 25 and state in ("next_page", "in_flight"):
            c.outstanding = 0
            c.take(url, post, body)

    v.pump = pump
    v.load(URL, False, fmt, False)
    if state == "failed":
        assert now[0] == 12 and c.data_error()
    elif state == "stalled":
        assert now[0] == 90 and c.data_error()
    else:
        assert now[0] == 25 + TOOL["QUIET_SECONDS"] and not c.data_error()


def test_pending_data_does_not_hide_verification(monkeypatch):
    from claude_browser import NeedsInteraction

    now = [0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    c = captured(False)
    c.outstanding = 1
    dev = Mock()
    dev.call.return_value = {"frameId": "main"}
    v = TOOL["Viewer"](dev, c, 100, print)
    v.evaluate = Mock(return_value=False)
    v.challenge = True
    v.pump = lambda seconds: now.__setitem__(0, now[0] + 1)
    with pytest.raises(NeedsInteraction):
        v.load(URL, False, "zip", True)
    assert now[0] == 30


def test_login_probe_retries_while_redirecting(monkeypatch):
    from claude_browser import NeedsInteraction

    dev = Mock()
    dev.call.return_value = {"frameId": "main"}
    v = TOOL["Viewer"](dev, TOOL["Capture"](), 100, print)
    now = [0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(v, "pump", lambda seconds: now.__setitem__(0, now[0] + 5))
    v.evaluate = Mock(side_effect=[RuntimeError("Execution context was destroyed."), True])
    with pytest.raises(NeedsInteraction):
        v.load(URL, False, "auto", False)
    assert v.evaluate.call_count == 2

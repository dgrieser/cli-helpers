"""Check the link parsing, the capture of the page's answers and the whiteboard rendering."""
import json
import re
import runpy
import time
from pathlib import Path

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

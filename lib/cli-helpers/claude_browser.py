"""Drive the Claude viewer over the dedicated Chrome debugging pipe."""
import base64
import io
import json
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit


class NeedsInteraction(RuntimeError):
    """Retry with the same Chrome profile on the user's display."""


class Viewer:
    def __init__(self, devtools, result, deadline, log):
        self.dev = devtools
        self.result = result
        self.deadline = deadline
        self.log = log
        self.session = devtools.attach_page()
        self.pending = {}
        self.frames = []
        self.challenge = False
        self.guid = self.download = None
        self.downloading = False
        self.attach = {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}

    def evaluate(self, expression, session=None):
        answer = self.dev.call("Runtime.evaluate", {
            "expression": expression, "returnByValue": True, "awaitPromise": True,
        }, session or self.session)
        return answer.get("result", {}).get("value")

    def pump(self, seconds):
        """Keep collecting network responses, even while menus and downloads run."""
        end = min(self.deadline, time.monotonic() + seconds)
        while time.monotonic() < end:
            event = self.dev.events.popleft() if self.dev.events else self.dev.receive(end - time.monotonic())
            if not event:
                break
            self.event(event.get("method"), event.get("params", {}), event.get("sessionId"))
        self.result.outstanding = sum(self.result.slug in url for url, _ in self.pending.values()
                                      if self.result.slug)

    def event(self, method, params, session):
        key = session, params.get("requestId")
        if method == "Target.attachedToTarget":
            child = params["sessionId"]
            if params["targetInfo"]["type"] == "iframe":
                self.frames.append(child)
            self.dev.send("Network.enable", {}, child)
            self.dev.send("Target.setAutoAttach", self.attach, child)
            self.dev.send("Runtime.runIfWaitingForDebugger", {}, child)
        elif method == "Target.detachedFromTarget":
            gone = params["sessionId"]
            if gone in self.frames:
                self.frames.remove(gone)
            self.pending = {k: v for k, v in self.pending.items() if k[0] != gone}
        elif method == "Network.requestWillBeSent":
            req = params["request"]
            url, post = req["url"], req.get("postData")
            self.pending.pop(key, None)
            self.result.requested(url, post)
            if self.result.wanted(url):
                self.pending[key] = url, post
        elif method == "Network.responseReceived" and (key in self.pending or (
                session == self.session and params.get("type") == "Document")):
            if params["response"]["status"] >= 400:
                if params["response"]["status"] in (401, 403):
                    self.challenge = True
                self.pending.pop(key, None)
        elif method == "Network.loadingFailed":
            self.pending.pop(key, None)
        elif method == "Network.loadingFinished" and key in self.pending:
            url, post = self.pending.pop(key)
            try:
                reply = self.dev.call("Network.getResponseBody", {"requestId": key[1]}, session)
                body = reply["body"]
                if reply.get("base64Encoded"):
                    body = base64.b64decode(body).decode()
                self.result.take(url, post, body)
            except (RuntimeError, ValueError):
                pass  # The query remains missing until a successful retry.
        elif self.downloading and method == "Browser.downloadWillBegin":
            if (params.get("frameId") == self.main_frame and
                    params.get("url", "").startswith("blob:https://claude.ai/") and
                    params.get("suggestedFilename", "").lower().endswith(".png") and
                    re.fullmatch(r"[a-fA-F0-9-]+", params["guid"])):
                self.guid = params["guid"]
        elif method == "Browser.downloadProgress" and self.guid and params.get("guid") == self.guid:
            if params["state"] == "completed":
                self.download = int(params["receivedBytes"])
            elif params["state"] == "canceled":
                self.download = 0

    def frame(self, code):
        """Only run artifact-side reads in the opened artifact's own version."""
        host = json.dumps(self.result.slug + ".frame.claudeusercontent.com")
        for session in list(self.frames):
            try:
                reply = self.evaluate(f'location.hostname === {host} && location.pathname.startsWith("/_f/")'
                                      f' ? ({code}) : null', session)
            except RuntimeError:
                continue  # Detached while navigating.
            if reply is not None:
                return reply
        return None

    def load(self, url, visible, fmt, strict):
        self.dev.call("Network.enable", session=self.session)
        self.dev.call("Target.setAutoAttach", self.attach, self.session)
        self.dev.call("Browser.setDownloadBehavior", {"behavior": "deny"})
        nav = self.dev.call("Page.navigate", {"url": url}, self.session)
        if nav.get("errorText"):
            raise RuntimeError(f"Chrome could not open the artifact: {nav['errorText']}")
        self.main_frame = nav["frameId"]
        r = self.result
        require_data = fmt == "json" or strict and fmt in ("html", "zip")
        started = time.monotonic()
        # Leave time for the PNG menu and download if the last query stalls.
        fallback_at = self.deadline - min(10, (self.deadline - started) / 5)
        next_check = started
        prompted = False
        while time.monotonic() < self.deadline:
            self.pump(0.25)
            now = time.monotonic()
            waiting_for_page = fmt == "zip" and r.next_pages and (strict or now < fallback_at)
            if r.complete() and not waiting_for_page:
                if fmt != "json" or not r.data_error():
                    return
                if not r.queries and not r.documents:
                    raise RuntimeError("no database documents captured for this page")
            if now < next_check:
                continue
            next_check = now + 1
            try:
                blocked = self.evaluate("""location.pathname.startsWith('/login') ||
                    !!document.querySelector('iframe[src*="challenges.cloudflare.com"]') ||
                    /just a moment|einen moment/i.test(document.title)""")
            except RuntimeError as error:
                # Login and challenge redirects briefly destroy the execution context.
                if re.search(r"context|navigat", str(error), re.I):
                    continue
                raise
            if blocked or (self.challenge and not r.slug):
                if not visible and now - started > 8:
                    raise NeedsInteraction("Claude is asking for login or verification")
                if visible and not prompted:
                    self.log("complete the login or verification in the Chrome window")
                    prompted = True
                continue
            if not r.slug:
                continue
            age = now - r.started
            if r.board:
                # Cached drawings can appear before slow queries or cursor pages.
                failed = r.missing and not r.outstanding and not r.next_pages
                allow_image = fmt in ("auto", "png") or failed or now >= fallback_at
                if age >= 12 and not require_data and allow_image and self.frame(
                        "!!document.querySelector('.wb-layer > .wb-el, .wb-layer > svg')"):
                    return
            elif not r.index_html and age >= 5:
                text = self.frame(FETCH_INDEX)
                if text and not re.search(r"<title>Just a moment", text[:4000], re.I):
                    r.index_html = text
                    r.last_data = time.monotonic()
            if age >= 12 and not r.board and not r.data_error() and fmt in ("auto", "zip") and not strict:
                return
            if age >= 30 and self.challenge and not visible:
                raise NeedsInteraction("Claude blocked artifact requests")
        if r.slug and r.data_error() and (r.board or require_data):
            raise RuntimeError(r.data_error())
        raise RuntimeError("artifact did not load before --timeout")

    def click(self, selector, until):
        while time.monotonic() < until:
            point = self.evaluate(CONTROL % json.dumps(selector))
            if point:
                for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                    params = {"type": kind, "x": point[0], "y": point[1]}
                    if kind != "mouseMoved":
                        params.update(button="left", buttons=int(kind == "mousePressed"), clickCount=1)
                    self.dev.call("Input.dispatchMouseEvent", params, self.session)
                self.pump(0.25)
                return True
            self.pump(0.2)
        return False

    def native_png(self):
        """Use Claude's own export, which renders beyond the visible viewport."""
        until = min(self.deadline, time.monotonic() + 16)
        while time.monotonic() < until:
            if not self.click("[data-title-menu]", until):
                return None
            if self.click("[data-export-tab-item]", min(until, time.monotonic() + 1.5)):
                break
            # The menu can have a disabled placeholder until the board registers PNG.
            self.dismiss()
            self.pump(0.6)
        else:
            return None
        with tempfile.TemporaryDirectory(prefix="claude-download-") as directory:
            self.dev.call("Browser.setDownloadBehavior", {
                "behavior": "allowAndName", "downloadPath": directory, "eventsEnabled": True})
            try:
                self.downloading = True
                if not self.click('[data-share-export-row="png"]', min(self.deadline, time.monotonic() + 5)):
                    return None
                until = min(self.deadline, time.monotonic() + 60)
                while self.download is None and time.monotonic() < until:
                    self.pump(0.2)
                if not self.download:
                    return None
                path = Path(directory) / self.guid
                if path.stat().st_size != self.download:
                    return None
                return checked_png(path.read_bytes())
            finally:
                self.downloading = False
                self.dev.call("Browser.setDownloadBehavior", {"behavior": "deny"})

    def dismiss(self):
        for kind in ("keyDown", "keyUp"):
            self.dev.call("Input.dispatchKeyEvent", {
                "type": kind, "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27}, self.session)
        self.pump(0.3)

    def screenshot(self):
        # The profile is discarded after export. Only change the local display.
        self.dismiss()
        self.dev.call("Emulation.setDeviceMetricsOverride", {
            "width": 4096, "height": 4200, "deviceScaleFactor": 1, "mobile": False}, self.session)
        self.pump(0.7)
        bounds = self.frame(FIT_BOARD)
        if not bounds:
            return None
        self.pump(0.4)
        clip = self.evaluate(FRAME_CLIP % (json.dumps(self.result.slug), json.dumps(bounds)))
        if not clip:
            return None
        reply = self.dev.call("Page.captureScreenshot", {"format": "png", "clip": clip}, self.session)
        return checked_png(base64.b64decode(reply["data"]))

    def asset(self, path):
        if time.monotonic() >= self.deadline:
            return None
        encoded = self.frame(FETCH_ASSET % json.dumps(path))
        return base64.b64decode(encoded) if encoded is not None else None


def checked_png(data):
    """Reject truncated downloads, error responses and blank screenshots."""
    try:
        from PIL import Image
    except ImportError:
        raise RuntimeError("PNG validation requires Pillow (python3-pil)") from None
    with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
        if image.width * image.height > 32_000_000:
            raise RuntimeError("PNG is too large")
        image.verify()
    with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
        image.load()
        if not any(low != high for low, high in image.convert("RGBA").getextrema()):
            raise RuntimeError("blank PNG")
    return data


FETCH_INDEX = r"""(async () => {
    const base = location.pathname.match(/^\/_f\/[^/]+\//);
    if (!base) return null;
    const r = await fetch(base[0] + "index.html", {signal: AbortSignal.timeout(5000)});
    if (!r.ok || !/^text\/(html|plain)\b/i.test(r.headers.get("content-type"))) return null;
    const text = await r.text();
    return /<(?:!doctype html|html|head|body|title|script|div|main)\b/i.test(text) ? text : null;
})()"""

FETCH_ASSET = r"""(async () => {
    const url = new URL(%s, location.href);
    if (url.origin !== location.origin) return null;
    const r = await fetch(url, {redirect:"error", signal:AbortSignal.timeout(5000)});
    if (!r.ok) return null;
    const blob = await r.blob();
    if (blob.size === 0) return ""; // FileReader may return just "data:".
    return await new Promise(resolve => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result.split(",")[1]);
        reader.onerror = () => resolve(null);
        reader.readAsDataURL(blob);
    });
})()"""

CONTROL = """(() => {
    if (location.origin !== "https://claude.ai") return null;
    for (const e of document.querySelectorAll(%s)) {
        if (e.matches(':disabled,[aria-disabled=true],[data-disabled]') || e.closest('[inert]')) continue;
        const b = e.getBoundingClientRect(), x = b.x + b.width/2, y = b.y + b.height/2;
        if (b.width && b.height && e.contains(document.elementFromPoint(x,y))) return [x,y];
    }
    return null;
})()"""

FIT_BOARD = """(() => {
    const layer = document.querySelector('.wb-surface .wb-layer');
    if (!layer) return null;
    const surface = layer.closest('.wb-surface').getBoundingClientRect();
    const pan = layer.closest('.wb-pan');
    if (!pan || surface.width < 100 || surface.height < 100) return null;
    pan.style.setProperty('transform','none','important');
    layer.style.setProperty('transform','none','important');
    const origin = layer.getBoundingClientRect();
    const boxes = [...layer.querySelectorAll(':scope > .wb-el, :scope > svg path, :scope > svg text')]
        .map(e => e.getBoundingClientRect()).filter(b => b.width || b.height);
    if (!boxes.length) return null;
    const x = Math.min(...boxes.map(b=>b.left))-60, y = Math.min(...boxes.map(b=>b.top))-60;
    const w = Math.max(...boxes.map(b=>b.right))-x+60, h = Math.max(...boxes.map(b=>b.bottom))-y+60;
    const scale = Math.min(2,surface.width/w,surface.height/h);
    const tx = surface.x-origin.x + scale*(origin.x-x), ty = surface.y-origin.y + scale*(origin.y-y);
    layer.style.setProperty('transform','translate('+tx+'px,'+ty+'px) scale('+scale+')','important');
    for (let node=layer;node!==document.body;node=node.parentElement)
        for (const s of node.parentElement.children)
            if (s !== node) s.style.setProperty('visibility','hidden','important');
    return [surface.x,surface.y,w*scale,h*scale];
})()"""

FRAME_CLIP = """(() => {
    const host = %s + '.frame.claudeusercontent.com', [dx,dy,width,height] = %s;
    const frame = [...document.querySelectorAll('iframe')].find(e=>e.src && new URL(e.src).hostname===host);
    if (!frame) return null;
    const b = frame.getBoundingClientRect(), x=b.x+dx, y=b.y+dy;
    if (x<0 || y<0 || x+width>innerWidth+1 || y+height>innerHeight+1) return null;
    for (const a of [0.05,0.5,0.95]) for (const c of [0.05,0.5,0.95])
        if (document.elementFromPoint(x+width*a,y+height*c)!==frame) return null;
    return {x,y,width,height,scale:Math.min(4,4096/width,4096/height)};
})()"""


from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import os
import re
import socket
import struct
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

LIBRARY = Path(__file__).resolve().parents[1] / "lib/cli-helpers/lib-curl"
OLD = bytes(range(256)) * 2048
NEW = OLD[::-1]
CUT = 200_000


class LibCurlTest(unittest.TestCase):
    """Runs the functions of lib-curl against a server that follows a list of steps."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        (self.temp / "tmp").mkdir()
        self.target = self.temp / "target"
        self.steps = []
        self.requests = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                test.serve(self)

            do_HEAD = do_GET

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/file"

    def serve(self, request):
        self.requests.append((request.headers.get("Range"), request.headers.get("If-Range")))
        step = self.steps.pop(0)
        if step == "reset":
            # closing with a zero linger time sends RST
            request.connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            return
        if isinstance(step, int):
            request.send_response(step)
            request.send_header("Content-Length", "5")
            request.end_headers()
            request.wfile.write(b"error")
            return
        data, etag, cut = step
        start = 0
        match = re.match(r"bytes=(\d+)-", request.headers.get("Range") or "")
        if match and request.headers.get("If-Range") in (None, etag):
            start = int(match.group(1))
            request.send_response(206)
            request.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        else:
            request.send_response(200)
        if etag:
            request.send_header("ETag", etag)
        request.send_header("Content-Length", str(len(data) - start))
        request.end_headers()
        if request.command != "HEAD":
            try:
                # a cut body ends early, which curl reports as a partial file
                request.wfile.write(data[start:][:cut])
            except ConnectionError:
                pass  # curl hangs up on a body it cannot continue with

    @staticmethod
    def send_bare_status(request, code):
        request.wfile.write(f"HTTP/1.1 {code}\r\n".encode())

    def curl(self, *args, function="curl_retry"):
        result = subprocess.run(
            ["bash", "-c", f'. "$0"\nsleep() {{ :; }}\n{function} "$@"', str(LIBRARY), *args],
            capture_output=True, timeout=20,
            env={**os.environ, "TMPDIR": str(self.temp / "tmp"), "no_proxy": "127.0.0.1"})
        self.assertEqual(list((self.temp / "tmp").iterdir()), [], "temporary files left")
        return result

    def test_continues_a_partial_download(self):
        self.steps = [(OLD, '"a"', CUT), "reset", 503, (OLD, '"a"', None)]
        result = self.curl("-fsSL", self.url, "-o", str(self.target))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.target.read_bytes(), OLD)
        self.assertEqual(self.requests, [(None, None)] + [(f"bytes={CUT}-", '"a"')] * 3)

    def test_status_line_without_a_reason(self):
        with patch.object(BaseHTTPRequestHandler, "send_response", self.send_bare_status):
            self.steps = [503, (OLD, '"a"', CUT), (OLD, '"a"', None)]
            result = self.curl("-fsSL", self.url, "-o", str(self.target))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.target.read_bytes(), OLD)
        self.assertEqual(self.requests[-1], (f"bytes={CUT}-", '"a"'))

    def test_starts_over_when_the_file_changed(self):
        self.steps = [(OLD, '"a"', CUT), (NEW, '"b"', None), (NEW, '"b"', None)]
        result = self.curl("-fsSL", self.url, "-o", str(self.target))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.target.read_bytes(), NEW)

    def test_starts_over_without_a_strong_etag(self):
        for etag in (None, 'W/"a"'):
            with self.subTest(etag=etag):
                self.requests.clear()
                self.steps = [(OLD, etag, CUT), (NEW, etag, None)]
                result = self.curl("-fsSL", self.url, "-o", str(self.target))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.target.read_bytes(), NEW)
                self.assertEqual(self.requests, [(None, None)] * 2)

    def test_stdout_gets_the_body_once(self):
        self.steps = [(OLD, None, CUT), (OLD, '"a"', CUT), (OLD, '"a"', None)]
        result = self.curl("-fsSL", self.url)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, OLD)

    def test_write_out_is_printed_once(self):
        self.steps = [503, "reset", (OLD, None, None)]
        result = self.curl("-fsSLI", "-o", "/dev/null", "-w", "%{url_effective}", self.url)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.decode(), self.url)

    def test_requested_range_is_kept(self):
        self.steps = ["reset", (OLD, '"a"', CUT), (OLD, '"a"', None)]
        result = self.curl("-fsSL", "-r", "0-", self.url, "-o", str(self.target))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.target.read_bytes(), OLD)
        self.assertEqual(self.requests, [("bytes=0-", None)] * 3)

    def test_missing_file_is_not_tried_again(self):
        self.steps = [404]
        # without --fail of its own the error page must not count as a download
        result = self.curl("-sS", self.url)
        self.assertEqual(result.returncode, 22)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(len(self.requests), 1)

    def test_gives_up_after_five_attempts(self):
        self.steps = ["reset"] * 9
        self.target.write_text("old")
        result = self.curl("-fsSL", self.url, "-o", str(self.target))
        self.assertIn(result.returncode, (52, 56))
        self.assertEqual(len(self.requests), 5)
        self.assertEqual(self.target.read_bytes(), b"")

    def test_script_runs_with_its_arguments(self):
        self.steps = [(b'echo "got $1"; exit 3\n', None, None)]
        result = self.curl(self.url, "bash", "-s", "--", "it", function="curl_script")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stdout, b"got it\n")

    def test_script_is_not_run_when_the_download_fails(self):
        for steps in ([404], [503] * 5, [(b"", None, None)]):
            with self.subTest(steps=steps):
                self.steps = steps
                result = self.curl(self.url, "sh", "-c", "echo ran", function="curl_script")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b"")


if __name__ == "__main__":
    unittest.main()

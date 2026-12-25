"""Runs opsgenie against a server that behaves like the Opsgenie API."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

TOOL = Path(__file__).resolve().parents[1] / "opsgenie"
TEAM = "11111111-2222-3333-4444-555555555555"
SCHEDULE = {"id": "s1", "name": "Ops_schedule", "enabled": True, "ownerTeam": {"id": TEAM, "name": "Ops"}}
KEY = "test-key"


def make_alert(number, **values):
    return {
        "id": f"aaaaaaaa-bbbb-cccc-dddd-{number:012d}-1798000000000", "tinyId": str(number),
        "message": f"Alert {number}", "status": "open", "acknowledged": False, "snoozed": False,
        "priority": "P2", "count": 1, "owner": "", "tags": [], "createdAt": "2026-12-24T10:00:00.5Z",
        "description": "Something broke", "details": {"cluster": "east"}, **values}


class FakeOpsgenie:
    def __init__(self, alerts):
        self.alerts = {alert["id"]: alert for alert in alerts}
        self.notes = {}
        self.requests = []
        # answers given before the real one: (method, start of the path) to a list of statuses
        self.failures = {}
        # how often a result is reported as not processed yet, and what it says then
        self.pending = 1
        self.result = {"isSuccess": True, "status": "Done"}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fake.answer(self, None)

            def do_POST(self):
                fake.answer(self, json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def answer(self, handler, body):
        parts = urlsplit(handler.path)
        path = unquote(parts.path).removeprefix("/v2/")
        query = dict(parse_qsl(parts.query))
        self.requests.append((handler.command, path, query, body))
        headers = {}
        for (method, start), statuses in self.failures.items():
            if method == handler.command and path.startswith(start) and statuses:
                status, answer = statuses.pop(0), {"message": "Injected"}
                headers = {"Retry-After": "0", "Location": f"{self.url}/v2/stolen"}
                break
        else:
            if handler.headers["Authorization"] != f"GenieKey {KEY}":
                status, answer = 401, {"message": "Could not authenticate"}
            else:
                status, answer = self.route(handler.command, path, query, body)
        data = json.dumps(answer).encode()
        handler.send_response(status)
        for name, value in headers.items():
            handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def find(self, identifier, kind):
        key = "tinyId" if kind == "tiny" else "id"
        return next((alert for alert in self.alerts.values() if alert[key] == identifier), None)

    def matching(self, query):
        """As much of the query language as the picker needs."""
        alerts = list(self.alerts.values())
        if "status: open" in query:
            alerts = [alert for alert in alerts if alert["status"] == "open"]
        if "status: closed" in query:
            alerts = [alert for alert in alerts if alert["status"] == "closed"]
        for value in (True, False):
            if f"acknowledged: {str(value).lower()}" in query:
                alerts = [alert for alert in alerts if alert["acknowledged"] is value]
        return alerts

    def route(self, method, path, query, body):
        if path == "schedules":
            return 200, {"data": [SCHEDULE]}
        if path.startswith("schedules/"):
            if path == f"schedules/{SCHEDULE['name']}" and query.get("identifierType") == "name":
                return 200, {"data": SCHEDULE}
            return 404, {"message": "No schedule exists"}
        if path == "alerts":
            alerts, offset, limit = self.matching(query["query"]), int(query.get("offset", 0)), int(query["limit"])
            following = "&".join(["query=" + query["query"].replace(" ", "+"), f"offset={offset + limit}",
                                  f"limit={limit}"])
            return 200, {"data": alerts[offset:offset + limit],
                         "paging": {"next": f"https://elsewhere.invalid/v2/alerts?{following}"}}
        if path == "alerts/count":
            return 200, {"data": {"count": len(self.matching(query["query"]))}}
        if path.startswith("alerts/requests/"):
            if self.pending:
                self.pending -= 1
                return 404, {"message": "Request not found. It might not be processed, yet."}
            return 200, {"data": self.result}
        _alerts, identifier, *rest = path.split("/")
        alert = self.find(identifier, query["identifierType"])
        if alert is None:
            return 404, {"message": "Alert not found"}
        if method == "GET":
            data = {(): alert, ("notes",): self.notes.get(alert["id"], []), ("logs",): [
                {"createdAt": "2026-12-24T11:00:00Z", "log": "second"},
                {"createdAt": "2026-12-24T10:00:00Z", "log": "first"}]}[tuple(rest)]
            return 200, {"data": data}
        if rest == ["acknowledge"]:
            alert.update(acknowledged=True, owner=body.get("user", ""))
        elif rest == ["notes"]:
            self.notes.setdefault(alert["id"], []).append(
                {"createdAt": "2026-12-24T12:00:00Z", "note": body["note"], "owner": body.get("user", "Alert API")})
        return 202, {"result": "Request will be processed", "requestId": "r1"}


class OpsgenieTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeOpsgenie([
            make_alert(1), make_alert(2, acknowledged=True, owner="b@example.com",
                                      report={"ackTime": 65000, "acknowledgedBy": "b@example.com"}),
            make_alert(3, status="closed"), make_alert(4, message="Tab\there \x1b[31mred")])
        self.addCleanup(self.fake.close)

    def run_tool(self, *arguments, stdin="", **env):
        environment = {key: value for key, value in os.environ.items() if not key.startswith("OPSGENIE_")}
        environment.update({"OPSGENIE_API_KEY": KEY, "OPSGENIE_API_URL": self.fake.url,
                            "OPSGENIE_SCHEDULE_NAME": SCHEDULE["name"], **env})
        return subprocess.run([TOOL, *arguments], input=stdin, capture_output=True, text=True,
                              env=environment, timeout=60, check=False)

    def ok(self, *arguments, **options):
        result = self.run_tool(*arguments, **options)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return result.stdout

    def sent(self, method, path=""):
        return [request for request in self.fake.requests if request[0] == method and request[1].startswith(path)]

    def test_list_is_the_default_without_a_terminal_and_prints_clean_rows(self):
        rows = [line.split("\t") for line in self.ok().splitlines()]
        self.assertEqual([row[0] for row in rows], ["1", "2", "4"])
        self.assertEqual(rows[1], ["2", "P2", "acked", "2026-12-24T10:00:00.5Z", "1", "b@example.com", "Alert 2"])
        self.assertEqual(rows[2][-1], "Tab here [31mred")

    def test_list_asks_for_the_schedule_and_its_team(self):
        self.ok("list", "--status", "unacked", "-p", "p2,P1", "--since", "1970-01-01T00:00:10+00:00",
                "--tag", "a\"b", "-q", "count > 5 OR x", "disk*", "two words", "and")
        self.assertEqual(self.sent("GET", "alerts")[0][2]["query"], (
            f'(responders: "Ops_schedule" OR responders: {TEAM}) AND status: open AND acknowledged: false '
            'AND priority: (P1 OR P2) AND createdAt >= 10000 AND tag: "a\\"b" '
            'AND disk* AND "two words" AND "and" AND (count > 5 OR x)'))

    def test_words_and_alerts_may_stand_around_options(self):
        self.ok("list", "disk", "--status", "all", "east")
        self.assertTrue(self.sent("GET", "alerts")[0][2]["query"].endswith(") AND disk AND east"))
        self.ok("ack", "1", "--note", "Hi", "4")
        self.assertEqual(len(self.sent("POST")), 2)
        self.ok("note", "1", "--user", "me@example.com", "Text")
        self.assertEqual(self.sent("POST")[-1][3]["note"], "Text")
        self.assertEqual(self.run_tool("lst").returncode, 2)
        self.assertEqual(self.run_tool("show", "1", "2").returncode, 2)

    def test_list_follows_pages_on_its_own_host_and_says_what_is_missing(self):
        self.fake.alerts = {alert["id"]: alert for alert in map(make_alert, range(250))}
        self.assertEqual(len(json.loads(self.ok("list", "-n", "1000", "--json"))), 250)
        result = self.run_tool("list", "-n", "120", "--json")
        self.assertEqual([alert["tinyId"] for alert in json.loads(result.stdout)], [str(n) for n in range(120)])
        self.assertIn("first 120 of 250 alerts", result.stderr)
        self.fake.failures[("GET", "alerts/count")] = [403]
        result = self.run_tool("list", "-n", "120", "--json")
        self.assertEqual((result.returncode, len(json.loads(result.stdout))), (0, 120))
        self.assertIn("there may be more", result.stderr)

    def test_an_unknown_schedule_names_the_others(self):
        result = self.run_tool("list", "--schedule", "Nope")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn('No schedule "Nope", available: Ops_schedule', result.stderr)

    def test_show_adds_notes_and_logs(self):
        self.fake.notes[make_alert(2)["id"]] = [{"createdAt": "2026-12-24T12:00:00Z", "note": "Hi", "owner": "c"}]
        alert = json.loads(self.ok("show", "2", "--logs", "--json"))
        self.assertEqual([note["note"] for note in alert["notes"]], ["Hi"])
        self.assertEqual([entry["log"] for entry in alert["logs"]], ["first", "second"])
        text = self.ok("show", f"https://x.app.opsgenie.com/alert/detail/{make_alert(2)['id']}/details")
        self.assertIn("b@example.com after 1m5s", text)
        self.assertNotIn("\x1b", self.ok("show", "4"))

    def test_ack_waits_for_the_result(self):
        self.assertEqual(self.ok("ack", "#1", "-u", "me@example.com", "-m", "On it"), "#1 Alert 1: acknowledged\n")
        (_method, path, _query, body), = self.sent("POST")
        self.assertEqual(path, f"alerts/{make_alert(1)['id']}/acknowledge")
        self.assertEqual(body, {"source": "cli-helpers", "user": "me@example.com", "note": "On it"})
        self.assertEqual(len(self.sent("GET", "alerts/requests/r1")), 2)

    def test_ack_reports_every_alert_and_fails_when_one_did(self):
        result = self.run_tool("ack", "3", "2", "99", "1", "--json")
        self.assertEqual(result.returncode, 1)
        results = json.loads(result.stdout)
        self.assertEqual([entry["success"] for entry in results], [False, True, False, True])
        self.assertEqual(results[0]["error"], "The alert is closed")
        self.assertEqual(results[1]["result"], "already acknowledged by b@example.com")
        self.assertEqual(len(self.sent("POST")), 1)

    def test_ack_keeps_the_note_of_an_acknowledged_alert(self):
        self.ok("ack", "2", "-m", "Me too")
        self.assertEqual([note["note"] for note in self.fake.notes[make_alert(2)["id"]]], ["Me too"])

    def test_a_rejected_change_is_an_error(self):
        self.fake.result = {"isSuccess": False, "status": "Not allowed"}
        result = self.run_tool("ack", "1")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("Not allowed", result.stderr)

    def test_a_failed_look_at_the_result_is_repeated(self):
        self.fake.failures[("GET", "alerts/requests")] = [503]
        self.ok("ack", "1")
        self.assertEqual(len(self.sent("POST")), 1)
        self.fake.failures[("GET", "alerts/requests")] = [403]
        result = self.run_tool("note", "1", "Hi")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Sent, but the result is unknown", result.stderr)

    def test_waiting_for_the_result_ends_at_the_deadline(self):
        # the clock is the only thing replaced, and every wait moves it on
        code = f"""if True:
            import runpy, time
            clock, waits = [0.0], []
            tool = runpy.run_path({str(TOOL)!r}, run_name="opsgenie")
            time.monotonic = lambda: clock[0]
            time.sleep = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
            def request(path, body=None, attempts=None, timeout=None):
                if body is not None:
                    return {{"requestId": "r1"}}
                assert attempts == 1 and timeout <= tool["RESULT_TIMEOUT"] - clock[0]
                clock[0] += min(timeout, 4)
                # a server error first, then a network that is gone
                raise tool["OpsgenieError"]("busy", 500 if clock[0] < 5 else None)
            client = tool["Client"]()
            client.request = request
            try:
                client.change({{"id": "a"}}, "notes", {{}})
            except tool["OpsgenieError"] as error:
                print(clock[0], error)
        """
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                env={**os.environ, "OPSGENIE_API_KEY": KEY}, timeout=60, check=False)
        self.assertIn("15.0 Sent, but Opsgenie did not confirm it within 15s", result.stdout, result.stderr)

    def test_note_takes_an_argument_or_stdin(self):
        self.ok("note", "1", "First")
        self.ok("note", "1", stdin="Second\nline\n", OPSGENIE_USER="me@example.com")
        self.assertEqual([(note["note"], note["owner"]) for note in self.fake.notes[make_alert(1)["id"]]],
                         [("First", "Alert API"), ("Second\nline", "me@example.com")])
        self.assertIn("The note is empty", self.run_tool("note", "1").stderr)

    def test_a_note_is_only_sent_again_when_it_was_turned_away(self):
        path = f"alerts/{make_alert(1)['id']}/notes"
        self.fake.failures[("POST", path)] = [429]
        self.ok("note", "1", "Hi")
        self.fake.failures[("POST", path)] = [500]
        self.assertEqual(self.run_tool("note", "1", "Hi").returncode, 1)
        self.assertEqual(len(self.sent("POST")), 3)
        self.assertEqual(len(self.fake.notes[make_alert(1)["id"]]), 1)

    def test_reads_are_tried_again_and_redirects_refused(self):
        self.fake.failures[("GET", "alerts/1")] = [500, 429]
        self.ok("show", "1")
        self.fake.failures[("GET", "alerts/1")] = [302]
        self.assertEqual(self.run_tool("show", "1").returncode, 1)
        self.assertEqual(self.sent("GET", "stolen"), [])

    def test_the_key_is_checked(self):
        self.assertIn("set $OPSGENIE_API_KEY", self.run_tool("list", OPSGENIE_API_KEY="").stderr)
        self.assertIn("check $OPSGENIE_API_KEY", self.run_tool("list", OPSGENIE_API_KEY="wrong").stderr)

    def test_completion(self):
        self.assertIn("ack", self.ok("--bash-completion", "opsgenie", "a").split())
        self.assertIn("--note", self.ok("--bash-completion", "ack", "ack", "--").split())
        self.assertIn("unacked", self.ok("--bash-completion", "--status", "list", "--status", "").split())

    def picker(self, folder, *arguments, **env):
        return self.run_tool("--picker", *arguments, OPSGENIE_PICKER=folder, **env)

    def test_the_picker_changes_what_its_question_named(self):
        ids = [make_alert(number)["id"] for number in range(1, 5)]
        with tempfile.TemporaryDirectory() as folder:
            state = {"schedule": "Ops_schedule", "scope": "", "limit": 100, "sort": "created", "user": "me",
                     "filters": {"status": "open", "priority": [], "since": None, "until": None, "owner": None,
                                 "tag": [], "text": [], "query": None}}
            (Path(folder) / "state.json").write_text(json.dumps(state))
            listed = self.picker(folder, "list").stdout.splitlines()
            self.assertEqual([line.rpartition("\t")[2] for line in listed], ["", ids[0], ids[1], ids[3]])
            shown = self.picker(folder, "preview", ids[0]).stdout
            self.assertIn("Alert 1", shown)
            asked = len(self.fake.requests)
            self.assertEqual(self.picker(folder, "preview", ids[0]).stdout, shown)
            self.assertEqual(len(self.fake.requests), asked)
            self.assertEqual(sorted(path.name for path in Path(folder).iterdir()),
                             ["alerts.json", f"preview-{ids[0]}", "state.json"])
            self.assertEqual(self.picker(folder, "question", "ack", ids[0]).stdout, "Acknowledge #1?")
            self.assertEqual(self.picker(folder, "question", "ack", ids[0], ids[3]).stdout, "Acknowledge 2 alerts?")
            # the row under the cursor is another one by now
            self.assertEqual(self.picker(folder, "key", f"alt-a\n{listed[2]}").stderr, "")
            self.assertEqual([request[1] for request in self.sent("POST")],
                             [f"alerts/{ids[0]}/acknowledge", f"alerts/{ids[3]}/acknowledge"])
            # nothing is changed where the list is empty
            self.picker(folder, "key", "alt-a\n")
            self.assertEqual(len(self.sent("POST")), 2)
            self.picker(folder, "question", "note", ids[1])
            self.picker(folder, "key", f"alt-n\n{listed[1]}", FZF_WITH_HEADER_ANSWER="Seen")
            self.assertEqual(list(self.fake.notes), [ids[1]])
            self.picker(folder, "key", f"alt-s\n{listed[1]}")
            self.assertEqual(self.picker(folder, "prompt").stdout, "Ops_schedule · unacked ❯ ")
            state["limit"] = 2
            (Path(folder) / "state.json").write_text(json.dumps(state))
            self.assertIn("Only the first 2 of 3 alerts", self.picker(folder, "list").stdout.splitlines()[0])
            self.fake.failures[("GET", "alerts/count")] = [500] * 3
            header = self.picker(folder, "list").stdout.splitlines()[0]
            self.assertIn("there may be more", header)
            self.assertNotIn("NOT CURRENT", header)
            # a span counts back from the time of each list, not of the start
            state["filters"]["since"] = "1h"
            (Path(folder) / "state.json").write_text(json.dumps(state))
            self.picker(folder, "list")
            since = int(self.sent("GET", "alerts")[-1][2]["query"].rpartition("createdAt >= ")[2])
            self.assertAlmostEqual(since / 1000, time.time() - 3600, delta=30)
            # a list that cannot be read keeps the last rows and says so
            self.fake.failures[("GET", "alerts")] = [500] * 3
            stale = self.picker(folder, "list").stdout.splitlines()
            self.assertIn("NOT CURRENT", stale[0])
            self.assertEqual(len(stale), 3)


if __name__ == "__main__":
    unittest.main()

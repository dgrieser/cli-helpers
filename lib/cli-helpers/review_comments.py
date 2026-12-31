"""Read a request's diff and discussions and publish validated review actions."""

import json
import re
import subprocess
import sys
import time
from urllib.parse import quote

import cli_log


RETRY_SECONDS = 30
# gh and glab use the same exit status for network and permanent API errors.
TRANSIENT_ERROR = re.compile(
    r"\b(?:timeout|timed out|deadline exceeded|EOF|connection (?:reset|refused|closed|aborted)|"
    r"network is unreachable|no route to host|no such host|temporary failure in name resolution|"
    r"server\s+misbehaving|"
    r"error connecting to|rate limit (?:already )?exceeded|exceeded a secondary rate limit|"
    r"too many requests|bad gateway|service unavailable|internal server error|"
    r"HTTP(?:/\d(?:\.\d)?)?\s+(?:408|429|5\d\d))\b", re.I)


def transient_read_error(exc):
    if not isinstance(exc, subprocess.CalledProcessError):
        return isinstance(exc, (TimeoutError, subprocess.TimeoutExpired, ConnectionError))
    # A repository or branch name inside a URL can itself contain "timeout".
    diagnostic = re.sub(r"https?://\S+", "", exc.stderr or "")
    return 0 < exc.returncode < 128 and bool(TRANSIENT_ERROR.search(diagnostic))


def read_output(command):
    """Keep the CLI diagnostic for retry decisions and show it to the user."""
    result = subprocess.run(command, input="", text=True, capture_output=True)
    if result.stderr:
        sys.stderr.write(result.stderr)
    result.check_returncode()
    return result.stdout


def read_progress(message):
    cli_log.warn(message)


def retry_read(read, progress=read_progress, clock=time, *, other_retries=0):
    """Restart a whole read on network failures so its earlier pages cannot go stale."""
    while True:
        try:
            return read()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, TimeoutError, ConnectionError,
                json.JSONDecodeError) as exc:
            if not transient_read_error(exc):
                if not other_retries:
                    raise
                other_retries -= 1
        progress(f"API read failed. Retrying in {RETRY_SECONDS} seconds. Ctrl-C to cancel.")
        clock.sleep(RETRY_SECONDS)


THREADS = """query($id: ID!, $endCursor: String) {
  node(id: $id) {
    ... on PullRequest {
      reviewThreads(first: 100, after: $endCursor) {
        nodes { id isResolved comments(first: 1) { nodes { id } } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}"""


class RequestClosed(ValueError):
    """The request was merged or closed."""


def gitlab_pages(output):
    """glab api --paginate can emit adjacent JSON arrays, one per page."""
    decoder = json.JSONDecoder()
    whitespace = re.compile(r"[ \t\r\n]*")
    items = []
    start = whitespace.match(output).end()
    while True:
        page, end = decoder.raw_decode(output, start)
        if not isinstance(page, list):
            raise json.JSONDecodeError("Expected a GitLab page array", output, start)
        items.extend(page)
        start = whitespace.match(output, end).end()
        if start == len(output):
            return items


class PullRequest:
    def __init__(self, provider, host, path, number, url):
        self.github = provider == "github"
        self.host = host
        self.url = url
        if self.github:
            self.endpoint = f"repos/{path}/pulls/{number}"
            self.issue = f"repos/{path}/issues/{number}"
        else:
            self.endpoint = f"projects/{quote(path, safe='')}/merge_requests/{number}"

    def api(self, endpoint, *, pages=False, body=None, method="POST"):
        command = ["gh" if self.github else "glab", "api", "--hostname", self.host, endpoint]
        if pages:
            command.append("--paginate")
            if self.github:
                command.append("--slurp")
        if body is not None:
            command.extend(["--method", method, "--input", "-"])
            output = subprocess.check_output(command, input=json.dumps(body), text=True)
        else:
            output = read_output(command)
        if pages and not self.github:
            return gitlab_pages(output)
        data = json.loads(output)
        if pages:
            return [item for page in data for item in page]
        return data

    def github_threads(self, request, notes):
        # REST paginates all the replies but only GraphQL describes resolution.
        if not notes:
            return
        command = ["gh", "api", "--hostname", self.host, "graphql", "--paginate", "--slurp",
                   "-f", "query=" + THREADS, "-f", "id=" + request["node_id"]]
        pages = json.loads(read_output(command))
        states = {root["id"]: thread
                  for page in pages for thread in page["data"]["node"]["reviewThreads"]["nodes"]
                  for root in thread["comments"]["nodes"]}
        ids = {note["id"]: note["node_id"] for note in notes}
        for note in notes:
            root = note.get("in_reply_to_id") or note["id"]
            thread = states[ids[root]]
            note["resolved"] = thread["isResolved"]
            note["discussion_id"] = thread.get("id")
            note["thread"] = root

    def open_request(self):
        request = self.api(self.endpoint)
        if self.github:
            if request["state"] != "open":
                raise RequestClosed("PR merged" if request.get("merged") else "PR closed")
            if request["html_url"] != self.url:
                raise ValueError("PR changed")
            head = request["head"]["sha"]
        else:
            if request["state"] in ("merged", "closed"):
                raise RequestClosed(f"MR {request['state']}")
            # A merge in progress locks the MR for a moment.
            if request["state"] != "opened" or request["web_url"] != self.url:
                raise ValueError("MR locked or changed")
            head = request["sha"]
        if not head:
            raise ValueError("Missing request head")
        return request, head

    def pages(self, suffix):
        return self.api(self.endpoint + suffix + "?per_page=100", pages=True)

    def discussions(self, request):
        if self.github:
            notes = self.pages("/comments")
            self.github_threads(request, notes)
            return notes
        notes = []
        for discussion in self.pages("/discussions"):
            replies = [note for note in discussion["notes"] if not note["system"]]
            if not replies:
                continue
            root = replies[0]
            for note in replies:
                notes.append(dict(note, discussion_id=discussion.get("id"),
                                  thread=None if discussion.get("individual_note") else root["id"],
                                  resolved=root.get("resolved", False)))
        return notes

    @staticmethod
    def threads(notes):
        # Root IDs work across providers and match the publication receipts.
        threads = {}
        for note in notes:
            if note.get("thread") is None:
                continue
            root = str(note["thread"])
            thread = threads.setdefault(root, dict(id=note.get("discussion_id"),
                                                   resolved=note["resolved"], notes=[], bodies={}))
            thread["notes"].append(note["id"])
            thread["bodies"][str(note["id"])] = note.get("body")
        return threads

    def poll(self):
        request, head = self.open_request()
        return head, self.threads(self.discussions(request))

    def conversations(self):
        """Return the head and every discussion by ID, including general comments without a thread."""
        request, head = self.open_request()
        # Reviews and general comments have their own ID spaces on GitHub.
        notes = [dict(note, key=str(note["id"])) for note in self.discussions(request)]
        if self.github:
            notes += [dict(r, key=f"review-{r['id']}") for r in self.pages("/reviews")
                      if r["state"] != "PENDING" and r.get("body")]
            notes += [dict(c, key=f"comment-{c['id']}")
                      for c in self.api(self.issue + "/comments?per_page=100", pages=True)]
        result = {}
        for note in notes:
            root = note["key"] if note.get("thread") is None else str(note["thread"])
            position = (not self.github and note.get("position")) or {}
            # Lines belong to one commit. GitHub drops the current ones once a comment is outdated.
            if self.github:
                original = "" if note.get("line") else "original_"
                start, line, commit = (note.get(original + key) for key in ("start_line", "line", "commit_id"))
                commit = commit or note.get("commit_id")
            else:
                start = ((position.get("line_range") or {}).get("start") or {}).get("new_line")
                line = position.get("new_line") or position.get("old_line")
                commit = position.get("head_sha")
            conversation = result.setdefault(root, dict(
                id=root, thread=note.get("thread") is not None, resolved=note.get("resolved", False),
                discussion_id=note.get("discussion_id"),
                url=note.get("html_url") or f"{self.url}#note_{note['id']}",
                path=note.get("path") or position.get("new_path"), start_line=start, line=line, commit=commit,
                side=note.get("side") or ("LEFT" if position and not position.get("new_line") else "RIGHT"),
                notes=[]))
            author = note.get("user") or note.get("author") or {}
            conversation["notes"].append(dict(id=note["key"], body=note.get("body") or "",
                                              author=author.get("login") or author.get("username"),
                                              created_at=note.get("created_at") or note.get("submitted_at")))
        return head, result

    def answer(self, conversation, prose):
        """Reply where the host supports it, otherwise link the general comment. Return the note ID."""
        if self.github and not conversation["thread"]:
            body = f"Zu [diesem Kommentar]({conversation['url']}): {prose}"
            return f"comment-{self.api(self.issue + '/comments', body={'body': body})['id']}", body
        thread = dict(id=conversation["discussion_id"])
        return str(self.reply(conversation["id"], thread, prose)), prose

    def own_threads(self, notes):
        user = self.api("user").get("id")
        return [str(n["id"]) for n in notes if user and n.get("author_id") == user
                and n.get("thread") == n["id"]]

    def snapshot(self, *, assessment=False):
        request, head = self.open_request()
        notes = self.discussions(request)
        metadata = {}
        if self.github:
            refs = {"head_sha": head, "base_sha": request["base"]["sha"]}
            reviews = self.pages("/reviews")
            notes += reviews + self.api(self.issue + "/comments?per_page=100", pages=True)
            if assessment:
                # Empty-body reviews still record an approval or a reviewed commit.
                metadata["reviews"] = [
                    dict(author=(r.get("user") or {}).get("login"), state=r["state"],
                         submitted_at=r.get("submitted_at"), commit_id=r.get("commit_id"))
                    for r in reviews if r["state"] != "PENDING"
                ]
            else:
                metadata["files"] = [{"new_path": f["filename"], "diff": f.get("patch", "")}
                                     for f in self.pages("/files")]
        else:
            refs = {key: request["diff_refs"][key] for key in ("base_sha", "start_sha", "head_sha")}
            if refs["head_sha"] != head:
                raise ValueError("MR diff is still updating")
            if assessment:
                try:
                    approvals = self.api(self.endpoint + "/approvals")
                    metadata["approvals"] = [
                        dict(author=a["user"]["username"], approved_at=a.get("approved_at"))
                        for a in approvals["approved_by"]
                    ]
                except (subprocess.CalledProcessError, json.JSONDecodeError, KeyError) as exc:
                    if transient_read_error(exc):
                        raise
                    metadata["approvals"] = None
            else:
                metadata["files"] = [{key: f[key] for key in ("old_path", "new_path", "diff")}
                                     for f in self.pages("/diffs")]
        if assessment:
            metadata["title"] = request.get("title")
        comments = []
        for note in notes:
            if not note.get("body") and not note.get("thread"):
                continue
            comment = {k: note[k] for k in ("id", "body", "path", "line", "position", "resolved",
                                            "thread", "discussion_id") if k in note}
            author = (note.get("user") or note.get("author") or {})
            comment["author"] = author.get("login") or author.get("username")
            comment["author_id"] = author.get("id")
            if assessment:
                comment.update({k: note[k] for k in ("created_at", "updated_at", "submitted_at",
                                                     "commit_id", "original_commit_id", "original_line",
                                                     "state", "resolved_at") if k in note})
            comments.append(comment)
        return {"target": {"url": self.url, "head_sha": head}, "refs": refs,
                "description": request.get("body" if self.github else "description"),
                "existing_comments": comments, **metadata}

    def reply(self, root, thread, prose):
        if self.github:
            endpoint = f"{self.endpoint}/comments/{int(root)}/replies"
        else:
            endpoint = f"{self.endpoint}/discussions/{quote(thread['id'], safe='')}/notes"
        return self.api(endpoint, body={"body": prose})["id"]

    def resolve(self, thread):
        if self.github:
            query = """mutation($id: ID!) {
              resolveReviewThread(input: {threadId: $id}) { thread { id isResolved } }
            }"""
            data = self.api("graphql", body={"query": query, "variables": {"id": thread["id"]}})
            result = data["data"]["resolveReviewThread"]["thread"]
            if result["id"] != thread["id"] or not result["isResolved"]:
                raise ValueError("Could not verify thread resolution")
        else:
            endpoint = f"{self.endpoint}/discussions/{quote(thread['id'], safe='')}"
            self.api(endpoint, method="PUT", body={"resolved": True})

    def payload(self, snapshot, comment):
        path = comment["path"]
        start, end = comment["start_line"], comment["end_line"]
        file = next((f for f in snapshot["files"] if f["new_path"] == path), None)
        if not file:
            raise ValueError(f"{path} is outside the remote diff")
        anchor = diff_anchor(file["diff"], start, end)
        prose = comment["prose"]
        replacement = comment["replacement"]
        validate_prose(prose)
        if replacement is not None:
            if "```" in replacement or re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", replacement):
                raise ValueError("Invalid suggestion")
            replacement = replacement.removesuffix("\n")
        if self.github:
            result = {"commit_id": snapshot["target"]["head_sha"], "path": path, "side": "RIGHT", "line": end}
            if start != end:
                result.update(start_line=start, start_side="RIGHT")
            offsets = ""
        else:
            result = {"position": dict(snapshot["refs"], position_type="text", old_path=file["old_path"],
                                       new_path=path, new_line=anchor)}
            offsets = f":-{anchor - start}+{end - anchor}" if start != end else ""
        result["body"] = prose
        if replacement is not None:
            code = replacement + "\n" if replacement else ""
            result["body"] += f"\n\n```suggestion{offsets}\n{code}```"
        # The coordinator checks meaning across all conversations. An exact
        # match on the same line is also cheap to catch after a manual edit.
        for existing in snapshot["existing_comments"]:
            # GitHub's position is a diff offset. Only GitLab stores line data there.
            position = {} if self.github else existing.get("position") or {}
            existing_path = existing.get("path") or position.get("new_path")
            line = existing.get("line") or position.get("new_line")
            if existing_path == path and line is not None and start <= line <= end:
                body = (existing.get("body") or "").strip()
                if body == result["body"] or body.partition("```suggestion")[0].strip() == prose:
                    raise ValueError(f"Comment already exists at line {line}")
        return result

    def post_inline(self, payload):
        if self.github:
            note = self.api(self.endpoint + "/comments", body=payload)
            return note, note["html_url"]
        note = self.api(self.endpoint + "/discussions", body=payload)["notes"][0]
        return note, f"{self.url}#note_{note['id']}"

    def publish(self, snapshot, draft, posted=None):
        if snapshot["target"] != draft["target"] or retry_read(self.snapshot) != snapshot:
            raise ValueError("PR/MR, diff or comments changed. Draft again before posting.")
        # Validate every range before the first write. Do not retry a failed
        # POST: a timeout can leave the comment published.
        payloads = [self.payload(snapshot, c) for c in draft["comments"]]
        for i, payload in enumerate(payloads, 1):
            try:
                note, link = self.post_inline(payload)
                if posted:
                    posted(note["id"])
                print(f"Posted {i}. {link}", flush=True)
            except (subprocess.CalledProcessError, OSError, ValueError, KeyError, IndexError) as exc:
                raise RuntimeError(f"Check comment {i} on {self.url} before retrying. "
                                   f"{len(payloads) - i} remaining comments were not sent.") from exc


def validate_prose(prose):
    if (not isinstance(prose, str) or not prose.strip() or re.search(r"[\x00-\x1f\x7f-\x9f]", prose)
            or len(prose.split()) > 20 or "```" in prose or prose.lstrip().startswith("/")):
        raise ValueError("Expected one printable comment of at most 20 words without quick actions")


def diff_anchor(diff, start, end):
    """Require one hunk covering the range and anchor on an added line."""
    line = anchor = None
    for row in diff.splitlines():
        if row.startswith("@@"):
            line = int(re.match(r"@@ -[0-9,]+ \+(\d+)", row)[1])
            if line > start:
                break
        elif line is not None and row.startswith((" ", "+")):
            if start <= line <= end and row.startswith("+") and anchor is None:
                anchor = line
            if line == end and anchor is not None:
                return anchor
            line += 1
    raise ValueError(f"Lines {start}-{end} need a changed line and a single visible diff hunk")

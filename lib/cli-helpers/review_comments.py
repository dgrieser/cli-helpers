"""Read the remote diff and discussions, then publish only approved suggestions."""

import json
import re
import subprocess
from urllib.parse import quote


THREADS = """query($id: ID!, $endCursor: String) {
  node(id: $id) {
    ... on PullRequest {
      reviewThreads(first: 100, after: $endCursor) {
        nodes { isResolved comments(first: 1) { nodes { id } } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}"""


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

    def api(self, endpoint, *, pages=False, body=None):
        command = ["gh" if self.github else "glab", "api", "--hostname", self.host, endpoint]
        if pages:
            command.append("--paginate")
            if self.github:
                command.append("--slurp")
        if body is not None:
            command.extend(["--method", "POST", "--input", "-"])
        result = subprocess.run(command, input=json.dumps(body) if body is not None else "",
                                text=True, stdout=subprocess.PIPE, check=True)
        data = json.loads(result.stdout)
        if pages and self.github:
            return [item for page in data for item in page]
        return data

    def github_threads(self, request, notes):
        # REST paginates all the replies but only GraphQL describes resolution.
        if not notes:
            return
        command = ["gh", "api", "--hostname", self.host, "graphql", "--paginate", "--slurp",
                   "-f", "query=" + THREADS, "-f", "id=" + request["node_id"]]
        pages = json.loads(subprocess.check_output(command))
        states = {root["id"]: thread["isResolved"]
                  for page in pages for thread in page["data"]["node"]["reviewThreads"]["nodes"]
                  for root in thread["comments"]["nodes"]}
        ids = {note["id"]: note["node_id"] for note in notes}
        for note in notes:
            root = note.get("in_reply_to_id") or note["id"]
            note["resolved"] = states[ids[root]]
            note["thread"] = root

    def snapshot(self):
        def pages(suffix):
            return self.api(self.endpoint + suffix + "?per_page=100", pages=True)

        request = self.api(self.endpoint)
        if self.github:
            if request["state"] != "open" or request["html_url"] != self.url:
                raise ValueError("PR closed or changed")
            head = request["head"]["sha"]
            refs = {"head_sha": head, "base_sha": request["base"]["sha"]}
            files = [{"new_path": f["filename"], "diff": f.get("patch", "")} for f in pages("/files")]
            notes = pages("/comments")
            self.github_threads(request, notes)
            notes += pages("/reviews") + self.api(self.issue + "/comments?per_page=100", pages=True)
        else:
            if request["state"] != "opened" or request["web_url"] != self.url:
                raise ValueError("MR closed or changed")
            refs = {key: request["diff_refs"][key] for key in ("base_sha", "start_sha", "head_sha")}
            head = request["sha"]
            if not head or refs["head_sha"] != head:
                raise ValueError("MR diff is still updating")
            files = [{key: f[key] for key in ("old_path", "new_path", "diff")} for f in pages("/diffs")]
            notes = [dict(note, thread=thread.get("id")) for thread in pages("/discussions")
                     for note in thread["notes"] if not note["system"]]
        comments = [{k: note[k] for k in ("body", "path", "line", "position", "resolved", "thread") if k in note}
                    for note in notes if note.get("body")]
        return {"target": {"url": self.url, "head_sha": head}, "refs": refs,
                "description": request.get("body" if self.github else "description"),
                "files": files, "existing_comments": comments}

    def payload(self, snapshot, comment):
        path = comment["path"]
        start, end = comment["start_line"], comment["end_line"]
        file = next((f for f in snapshot["files"] if f["new_path"] == path), None)
        if not file:
            raise ValueError(f"{path} is outside the remote diff")
        anchor = diff_anchor(file["diff"], start, end)
        prose = comment["prose"]
        replacement = comment["replacement"].removesuffix("\n")
        if len(prose.split()) > 20 or "```" in prose or "```" in replacement:
            raise ValueError("Invalid suggestion fence or comment longer than 20 words")
        if self.github:
            result = {"commit_id": snapshot["target"]["head_sha"], "path": path, "side": "RIGHT", "line": end}
            if start != end:
                result.update(start_line=start, start_side="RIGHT")
            offsets = ""
        else:
            result = {"position": dict(snapshot["refs"], position_type="text", old_path=file["old_path"],
                                       new_path=path, new_line=anchor)}
            offsets = f":-{anchor - start}+{end - anchor}" if start != end else ""
        code = replacement + "\n" if replacement else ""
        result["body"] = f"{prose}\n\n```suggestion{offsets}\n{code}```"
        # The coordinator checks meaning across all conversations. An exact
        # match on the same line is also cheap to catch after a manual edit.
        for existing in snapshot["existing_comments"]:
            position = existing.get("position") or {}
            existing_path = existing.get("path") or position.get("new_path")
            line = existing.get("line") or position.get("new_line")
            if existing_path == path and line is not None and start <= line <= end:
                body = existing["body"].strip()
                if body == result["body"] or body.partition("```suggestion")[0].strip() == prose:
                    raise ValueError(f"Comment already exists at line {line}")
        return result

    def publish(self, snapshot, draft, posted=None):
        if snapshot["target"] != draft["target"] or self.snapshot() != snapshot:
            raise ValueError("PR/MR, diff or comments changed. Draft again before posting.")
        # Validate every range before the first write. Do not retry a failed
        # POST: a timeout can leave the comment published.
        payloads = [self.payload(snapshot, c) for c in draft["comments"]]
        for i, payload in enumerate(payloads, 1):
            try:
                if self.github:
                    link = self.api(self.endpoint + "/comments", body=payload)["html_url"]
                else:
                    note = self.api(self.endpoint + "/discussions", body=payload)["notes"][0]
                    link = f"{self.url}#note_{note['id']}"
                if posted:
                    posted(link, draft["comments"][i - 1])
                print(f"Posted {i}. {link}", flush=True)
            except (subprocess.CalledProcessError, OSError, ValueError, KeyError, IndexError) as exc:
                raise RuntimeError(f"Check comment {i} on {self.url} before retrying. "
                                   f"{len(payloads) - i} remaining comments were not sent.") from exc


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

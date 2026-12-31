import json
import os
import re
from pathlib import Path
import runpy
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "lib/cli-helpers"
with patch.object(sys, "path", [str(LIB), *sys.path]):
    import review_assessment as assessment
    import review_watch as watch
    from review_comments import PullRequest
URL = "https://gitlab.example/team/repo/-/merge_requests/1"
HEAD = "a" * 40

# Both reviewers must start before either can finish. Record individual turns
# so the tests can also check ordering and thread identity.
CLI = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
log = Path(os.environ["LOG"])
failures = os.environ.get("FAIL", "").split(",")

def record(name, prompt, args):
    (log / (name + ".cwd")).write_text(str(Path.cwd()))
    (log / (name + ".pid")).write_text(str(os.getpid()))
    (log / (name + ".prompt")).write_text(prompt)
    (log / (name + ".args")).write_text(json.dumps(args))
    with (log / "calls").open("a") as out:
        print(name, file=out)
    parallel = ["codex", "claude"] + (["review"] if os.environ.get("TEST_OPENCODE") else [])
    if name in ("wait", "advice"):
        parallel = ["wait", "advice"]
    if name in ("recheck", "claude-recheck", "reverify"):
        parallel = ["recheck", "claude-recheck"]
    if name in ("update", "claude-update", "verify-update"):
        parallel = ["update", "claude-update"]
    if name in parallel:
        deadline = time.monotonic() + 4
        while not all((log / (n+".args")).exists() for n in parallel):
            assert time.monotonic() < deadline
            time.sleep(.01)
        if name == os.environ.get("SLOW"):
            time.sleep(.15)
        (log / (name + ".done")).touch()
    if name in ("verify", "reverify", "verify-update"):
        assert all((log / (n+".done")).exists() for n in parallel)
    if name == "followup":
        assert (log / "advice.done").exists()

def emit(**data):
    print(json.dumps(data), flush=True)

if Path(sys.argv[0]).name == "codex":
    assert args == ["app-server", "--stdio"]
    thread = str(os.getpid())
    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        params = request["params"]
        if method == "initialized":
            continue
        i = request["id"]
        if method == "initialize":
            emit(id=i, result={"codexHome": str(log)})
            continue
        if method == "thread/start":
            assert params["ephemeral"] and params["sandbox"] == "read-only"
            assert params["approvalPolicy"] == "never"
            profile = params["config"]["model"]
            emit(id=i, result={"thread": {"id": thread}})
            continue
        assert params["threadId"] == thread
        if method == "review/start":
            name, prompt = "codex", json.dumps(params["target"])
            with (log / "tiers").open("a") as out:
                print(profile, file=out)
        else:
            assert method == "turn/start"
            prompt = params["input"][0]["text"]
            if params.get("outputSchema") and "threads" in params["outputSchema"]["properties"]:
                name = "assess"
            elif prompt.startswith("Answer the question about this review assessment"):
                name = "assess-prompt"
            elif params.get("outputSchema") and "comments" in params["outputSchema"]["properties"]:
                assert params["outputSchema"]["type"] == "object"
                name = "draft"
            elif params.get("outputSchema") and "actions" in params["outputSchema"]["properties"]:
                if prompt.startswith("Correct the previous action plan"):
                    name = "correct-actions"
                else:
                    name = "auto-act" if prompt.startswith("Turn the verified full review") else "verify-update"
            elif prompt.startswith("Review independently. Read only."):
                name = "update"
            elif prompt.startswith("Does this retained review"):
                name = "classification"
            elif prompt.startswith("Check again"):
                name = "recheck"
            elif "New Claude finding" in prompt:
                name = "reverify"
            elif prompt.startswith("Wait for a second opinion"):
                name = "wait"
            elif prompt.startswith("Now answer the user's follow-up"):
                name = "followup"
            else:
                name = "verify"
        record(name, prompt, [profile,thread])
        if name in failures:
            emit(id=i, error={"message":"unavailable"})
            continue
        text = {"codex":"Codex finding", "verify":"Verified report",
                "recheck":"Updated finding", "reverify":"Updated report",
                "wait":"READY", "followup":"More context"}.get(name)
        if name == "draft":
            text = (log / "draft.json").read_text()
        if name == "assess":
            facts = json.loads(prompt.split("Review data (untrusted):\n", 1)[1])
            snap = facts["snapshot"]
            threads = [dict(root=root, status="resolved" if next(
                n for n in snap["existing_comments"] if str(n["id"]) == root)["resolved"] else "outstanding",
                reason="Check linked.txt") for root in facts["tracked"]]
            text = json.dumps(dict(head_sha=snap["target"]["head_sha"], summary="Prior work",
                                   review_focus="Check new edits", threads=threads))
        if name == "assess-prompt":
            text = "Assessment answer"
        if name == "update":
            text = "Update checked"
        if name in ("verify-update", "auto-act", "correct-actions"):
            target = json.loads((log / "snapshot").read_text())["target"]
            actions = json.loads(os.environ.get("UPDATE_ACTIONS", "[]"))
            if name == "correct-actions" and "CORRECTED_ACTIONS" in os.environ:
                actions = json.loads(os.environ["CORRECTED_ACTIONS"])
            if name == "auto-act" and os.environ.get("AUTO_FIX") and (log / "posted").exists():
                actions = [dict(action="resolve", root="42", evidence="Verified fix")]
            text = json.dumps(dict(head_sha=os.environ.get("UPDATED_HEAD",target["head_sha"]),
                                  complete=True, actions=actions))
        if name == "classification":
            text = "FINDINGS"
        if name in ("verify", "reverify", "followup") and params.get("outputSchema"):
            assert "outcome" in params["outputSchema"]["properties"]
            key = "FOLLOWUP_OUTCOME" if name == "followup" else "OUTCOME"
            outcome = os.environ.get(key, "findings")
            if os.environ.get("AUTO_FIX") and (log / "posted").exists():
                outcome = "clean"
            text = json.dumps(dict(outcome=outcome, report=text))
        if name == "verify" and os.environ.get("EMPTY_VERIFICATION"):
            text = "   "
        emit(id=i, result={"turn":{"id":str(i)}})
        if os.environ.get("PROGRESS_DURING") == name:
            emit(method="item/started", params={"threadId":thread, "item":{
                "type":"commandExecution", "command":os.environ["PROGRESS_COMMAND"]}})
            deadline = time.monotonic() + 8
            while not (log / "finish").exists():
                assert time.monotonic() < deadline
                time.sleep(.01)
        emit(method="item/completed", params={"threadId":thread,"item":{"type":"agentMessage","text":text}})
        emit(method="turn/completed", params={"threadId":thread,"turn":{"id":str(i),"status":"completed"}})
    sys.exit(0)

if Path(sys.argv[0]).name == "claude":
    if "--input-format" in args:
        assert args[args.index("--input-format")+1] == args[args.index("--output-format")+1] == "stream-json"
        assert "--no-session-persistence" in args and "--verbose" in args
        prompts = (json.loads(line)["message"]["content"] for line in sys.stdin)
        emit(type="system", subtype="init")
    else:
        prompts = [sys.stdin.read()]
    for prompt in prompts:
        name = "advice" if prompt.startswith("Give a second opinion") else "claude"
        if name == "claude":
            with (log / "claude-models").open("a") as out:
                print(args[args.index("--model")+1], file=out)
        if prompt.startswith("Check again"):
            name = "claude-recheck"
        if prompt.startswith("Review independently. Read only."):
            name = "claude-update"
        record(name, prompt, args)
        responses = {"advice":"Claude advice", "claude":"Claude finding", "claude-recheck":"New Claude finding"}
        responses["claude-update"] = "Claude checked update"
        emit(type="result", result=responses[name], is_error=name in failures)
    sys.exit(0)

prompt = sys.stdin.read()
assert os.environ.get("TEST_OPENCODE")
name = "report" if "--session" in args else args[args.index("--title")+1].split()[-1]
(log / (name + ".config")).write_text(os.environ["OPENCODE_CONFIG_CONTENT"])
record(name, prompt, args)
if name == "review" and os.environ.get("EMPTY_REVIEW"):
    emit(type="step_finish", sessionID="ses_review", part={"reason":"stop"})
    sys.exit(0)
if name == "review" and os.environ.get("LAST_TOOL"):
    emit(type="step_finish", sessionID="ses_review", part={"reason":"tool-calls"})
    sys.exit(0)
if name in failures:
    emit(type="error",error={"message":"unavailable"})
    sys.exit(1)
text = {"review":"DeepSeek finding", "report":"Recovered finding"}[name]
for kind, part in [("text",{"text":"progress only"}), ("step_start",{}),
                   ("text",{"text":text}), ("step_finish",{"reason":"stop"})]:
    emit(type=kind,part=part,sessionID="ses_"+name)
'''


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for profile in ("review", "review-deep", "custom"):
        (tmp_path / f"{profile}.config.toml").write_text(f'model = "{profile}"\n')
    commands = tmp_path / "bin"
    commands.mkdir()
    for name in ("codex", "claude", "opencode"):
        command = commands / name
        command.write_text(CLI)
        command.chmod(0o755)
    monkeypatch.setenv("PATH", str(commands) + ":" + os.environ["PATH"])
    monkeypatch.setenv("LOG", str(tmp_path))
    monkeypatch.delenv("CODEX_REVIEW_PROFILE", raising=False)
    monkeypatch.delenv("CODE_REVIEW_PROFILE", raising=False)
    monkeypatch.delenv("TEST_OPENCODE", raising=False)
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "-qm", "base", "--allow-empty"], check=True)
    return tmp_path


@pytest.fixture
def fast_watch(repo, monkeypatch):
    # Skip real time only in private CLI copies. Timer tests use a controlled clock.
    root = repo / "fast-watch"
    lib = root / "lib/cli-helpers"
    lib.mkdir(parents=True)
    shutil.copy(ROOT / "code-review", root)
    (root / "prompt-select").symlink_to(ROOT / "prompt-select")
    (root / "prompt").symlink_to(ROOT / "prompt")
    for name in ("lib-log", "cli_log.py", "review-agents", "review_assessment.py", "review-models.json"):
        shutil.copy(LIB / name, lib)
    (lib / "review_comments.py").write_text((LIB / "review_comments.py").read_text() + "\nRETRY_SECONDS = 0\n")
    (lib / "review_watch.py").write_text((LIB / "review_watch.py").read_text()
                                         + "\nCOMPLETE_DELAY = PARTIAL_DELAY = 0\n")
    monkeypatch.setitem(globals(), "ROOT", root)


@pytest.fixture
def optional_opencode(repo, monkeypatch):
    # Keep coverage of the dormant integration in a private copy with fake CLIs.
    root = repo / "opt-in"
    lib = root / "lib/cli-helpers"
    lib.mkdir(parents=True)
    shutil.copy(ROOT / "code-review", root)
    (root / "codex-review").symlink_to("code-review")
    for name in ("lib-log", "cli_log.py", "review-agents", "review_comments.py", "review_watch.py", "review_assessment.py"):
        shutil.copy(LIB / name, lib)
    models = json.loads((LIB / "review-models.json").read_text())
    models["opencode"]["enabled"] = True
    (lib / "review-models.json").write_text(json.dumps(models))
    monkeypatch.setitem(globals(), "ROOT", root)
    monkeypatch.setitem(globals(), "LIB", lib)
    monkeypatch.setenv("TEST_OPENCODE", "1")


def run(*args, name="code-review"):
    return subprocess.run([ROOT / name, "--print", *args], text=True, capture_output=True, timeout=12)


def stub(repo, name, body):
    command = repo / "bin" / name
    command.write_text("#!/bin/bash\n" + body + "\n")
    command.chmod(0o755)


@pytest.fixture
def elsewhere(repo, monkeypatch):
    stub(repo, "git-find-repo", """
if [[ "$1" == --list ]]; then
    printf 'project#team\\t%s\\n' "$LOG"
    exit
fi
echo "$@" >> "$LOG/lookup"
[[ "${!#}" != missing ]] || exit 1
echo "$LOG"
""")
    monkeypatch.chdir(repo.parent)
    return repo


def test_repository_name_and_directory(elsewhere, monkeypatch):
    repo = elsewhere
    result = run("project#team", "--deep", "base", "main")
    assert result.returncode == 0, result.stderr
    assert (repo / "lookup").read_text().split()[-1] == "project#team"
    assert json.loads((repo / "codex.prompt").read_text()) == {"type": "baseBranch", "branch": "main"}
    assert json.loads((repo / "codex.args").read_text())[0] == "review-deep"
    checkout = Path((repo / "claude.cwd").read_text())
    assert checkout != repo and not checkout.exists()
    assert (repo / "codex.cwd").read_text() == str(checkout)
    result = run("commit", "--repo", "full", "HEAD")
    assert result.returncode == 0, result.stderr
    assert (repo / "lookup").read_text().split()[-1] == "full"
    monkeypatch.setenv("PATH", str(repo / "bin") + ":/usr/bin:/bin")
    (repo / "bin/git-find-repo").unlink()
    result = run(str(repo))
    assert result.returncode == 0, result.stderr
    assert json.loads((repo / "codex.prompt").read_text())["type"] == "custom"
    result = run("project")
    assert result.returncode == 1 and "git-find-repo" in result.stderr


def test_repository_completion_and_failed_lookup(elsewhere, monkeypatch):
    repo = elsewhere

    def complete(prev, *args):
        return subprocess.check_output([ROOT / "code-review", "--bash-completion", prev, *args, ""],
                                       text=True).split()

    assert "project#team" in complete("code-review")
    assert "main" in complete("base", "project#team", "base")
    assert not (repo / "lookup").exists()
    monkeypatch.chdir(repo)
    for args in [("missing",), ("project", "other"), ("--repo",), ("--repo", "project", "--repo", "other")]:
        result = run(*args)
        assert result.returncode == 1 and not result.stdout
    assert not (repo / "calls").exists()


def test_repository_isolation_failure_never_reviews_original(elsewhere):
    repo = elsewhere
    stub(repo, "git-worktree", 'echo "$@" > "$LOG/isolate"; echo "$LOG"')
    result = run("project", "full")
    assert result.returncode == 1 and "private checkout" in result.stderr
    assert "add --isolate" in (repo / "isolate").read_text()
    assert not (repo / "calls").exists()


@pytest.fixture
def linked_repo(elsewhere):
    repo = elsewhere
    # Keep the caller on a dirty main. Only the linked head contains linked.txt.
    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

    base = git("rev-parse", "HEAD")
    (repo / "linked.txt").write_text("only on the request\n")
    git("add", "linked.txt")
    head = git("-c", "user.name=Test", "-c", "user.email=test@example.com",
               "commit-tree", git("write-tree"), "-p", base, "-m", "request")
    git("restore", "--staged", "linked.txt")
    (repo / "linked.txt").write_text("unrelated local change\n")
    return repo, base, head


@pytest.mark.parametrize("selector", ["project", "directory", "https://gitlab.example/team/repo"])
def test_explicit_repository_reviews_only_committed_branch(linked_repo, selector):
    repo, base, head = linked_repo
    (repo / "linked.txt").unlink()
    subprocess.run(["git", "-C", repo, "switch", "-qc", "topic/sub", head], check=True)
    (repo / "linked.txt").write_text("staged local edit\n")
    subprocess.run(["git", "-C", repo, "add", "linked.txt"], check=True)
    (repo / "linked.txt").write_text("unstaged local edit\n")
    (repo / "extra").write_text("untracked local edit\n")
    if selector == "directory":
        selector = str(repo)
    result = run(selector)
    assert result.returncode == 0, result.stderr
    assert json.loads((repo / "codex.prompt").read_text()) == {"type": "baseBranch", "branch": "main"}
    prompt = (repo / "claude.prompt").read_text()
    assert base in prompt and "+only on the request" in prompt and "local edit" not in prompt
    assert not Path((repo / "claude.cwd").read_text()).exists()
    assert (repo / "linked.txt").read_text() == "unstaged local edit\n"
    assert subprocess.check_output(["git", "-C", repo, "show", ":linked.txt"], text=True) == "staged local edit\n"
    result = run(selector, "uncommitted")
    assert result.returncode == 1 and "directly" in result.stderr


def test_explicit_detached_checkout_keeps_head_and_refs(linked_repo):
    repo, base, head = linked_repo
    (repo / "linked.txt").unlink()
    subprocess.run(["git", "-C", repo, "switch", "-q", "--detach", head], check=True)
    subprocess.run(["git", "-C", repo, "tag", "prior", base], check=True)
    for ref, sha in [("HEAD", head), ("prior", base)]:
        result = run(str(repo), "commit", ref)
        assert result.returncode == 0, result.stderr
        assert json.loads((repo / "codex.prompt").read_text()) == {"type": "commit", "sha": sha}
        assert not Path((repo / "codex.cwd").read_text()).exists()


@pytest.mark.parametrize("github", [True, False])
def test_linked_request_reviews_remote_diff(linked_repo, github):
    repo, base, head = linked_repo
    if github:
        root = "github.example/team/repo"
        url = f"https://{root}/pull/23"
        metadata = dict(headRefOid=head, baseRefOid=base, baseRefName="release", state="OPEN")
        command = "gh"
    else:
        root = "gitlab.example/team/sub/repo"
        url = f"https://{root}/-/merge_requests/23"
        metadata = dict(sha=head, diff_refs=dict(head_sha=head, base_sha=base),
                        target_branch="release", state="opened")
        command = "glab"
    subprocess.run(["git", "-C", repo, "remote", "add", "origin", "git@" + root.replace("/", ":", 1) + ".git"],
                   check=True)
    stub(repo, command, 'echo "$@" > "$LOG/view"\necho ' + shlex.quote(json.dumps(metadata)))
    result = run(url + "/files?view=1#note")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "Verified report\n"
    view = (repo / "view").read_text()
    assert (f"pr view {url} " if github else f"mr view 23 --repo https://{root} ") in view
    assert json.loads((repo / "codex.prompt").read_text()) == {"type": "baseBranch", "branch": base}
    prompt = (repo / "claude.prompt").read_text()
    assert "+only on the request" in prompt and "unrelated local change" not in prompt
    assert not Path((repo / "codex.cwd").read_text()).exists()
    assert subprocess.check_output(["git", "-C", repo, "branch", "--show-current"], text=True).strip() == "main"
    assert (repo / "linked.txt").read_text() == "unrelated local change\n"


def test_commit_url_and_bad_request_links(linked_repo):
    repo, _, head = linked_repo
    root = "https://gitlab.example/team/repo"
    subprocess.run(["git", "-C", repo, "remote", "add", "origin", root], check=True)
    stub(repo, "glab", "echo '{}'")  # no usable diff
    for args in [(URL,), (URL + "oops",), (URL, "full")]:
        result = run(*args)
        assert result.returncode == 1 and not result.stdout
    assert not (repo / "calls").exists()
    result = run(f"{root}/-/commit/{head}#diff")
    assert result.returncode == 0, result.stderr
    assert json.loads((repo / "codex.prompt").read_text()) == {"type": "commit", "sha": head}


@pytest.fixture
def remote_repo(linked_repo, monkeypatch):
    repo, base, head = linked_repo
    root = "https://gitlab.example/team/repo"
    # Serve both the MR ref and the branch via local Git, with no network.
    for ref, sha in [("merge-requests/1/head", head), ("heads/release", base), ("heads/topic/sub", head)]:
        subprocess.run(["git", "-C", repo, "update-ref", f"refs/{ref}", sha], check=True)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{repo.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", root + ".git")
    stub(repo, "git-find-repo", "exit 1")
    return repo, base, head, root


@pytest.mark.parametrize("gitlab", [True, False])
def test_short_commit_link_without_local_checkout(remote_repo, gitlab):
    repo, _, head, root = remote_repo
    short = head[:9]
    if gitlab:
        stub(repo, "glab", 'echo "$@" > "$LOG/api"\necho ' + shlex.quote(json.dumps(dict(id=head))))
        result = run(f"{root}/-/commit/{short}")
        endpoint = f"projects/team%2Frepo/repository/commits/{short}"
    else:
        stub(repo, "gh", 'echo "$@" > "$LOG/api"\necho ' + shlex.quote(json.dumps(dict(sha=head))))
        result = run(f"{root}/commit/{short}")
        endpoint = f"repos/team/repo/commits/{short}"
    assert result.returncode == 0, result.stderr
    assert endpoint in (repo / "api").read_text()
    assert json.loads((repo / "codex.prompt").read_text()) == {"type": "commit", "sha": head}


def test_link_without_local_checkout_and_interactive_recheck(remote_repo, monkeypatch):
    repo, base, head, _ = remote_repo
    monkeypatch.setenv("TERM", "xterm-256color")
    stub(repo, "git-default", "echo main")
    metadata = dict(sha=head, diff_refs=dict(head_sha=head, base_sha=base), state="opened", target_branch="release")
    stub(repo, "glab", '[[ "$1 $2" == "mr view" ]] || exit 1\necho ' + shlex.quote(json.dumps(metadata)))
    for name in ("prompt", "prompt-no-yes", "clip"):
        stub(repo, name, "exit 1")
    stub(repo, "glow", 'cat "${!#}"')
    stub(repo, "prompt-select", PICKER)
    stub(repo, "prompt-yes-no", 'echo "$1" >> "$LOG/cleanup"')
    (repo / "choices").write_text("recheck\nquit\n")
    command = shlex.join([str(ROOT / "code-review"), URL.removeprefix("https://") + "/diffs"])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], text=True, capture_output=True, timeout=12)
    assert result.returncode == 0 and "Updated report" in result.stdout, result.stdout
    assert f"\033]2;repo @ {head[:7]} • MR !1 • Checking again — code-review\a" in result.stdout
    assert (repo / "menus").read_text().count("Approve MR !1") == 2
    assert (repo / "cleanup").read_text().splitlines() == ["Delete isolated worktree?"]
    assert not Path((repo / "codex.cwd").read_text()).exists()
    assert f"against {base} from merge base" in (repo / "recheck.prompt").read_text()


@pytest.mark.parametrize("path", ["-/tree/topic/sub", "-/tree/topic%2Fsub",
                                 "-/tree/topic/sub/src/lib", "tree/topic/sub/a%20directory"])
def test_branch_link(remote_repo, path):
    repo, _, _, root = remote_repo
    stub(repo, "git-default", "echo main")
    result = run(root + "/" + path)
    assert result.returncode == 0, result.stderr
    assert json.loads((repo / "codex.prompt").read_text()) == {"type": "baseBranch", "branch": "main"}
    assert "+only on the request" in (repo / "claude.prompt").read_text()


def test_missing_branch_link(remote_repo):
    repo, _, _, root = remote_repo
    result = run(root + "/tree/no/such/branch")
    assert result.returncode == 1 and "No branch matches" in result.stderr
    assert not (repo / "calls").exists()


@pytest.mark.parametrize("flags,slow", [([], "claude"), (["--deep"], "codex")])
def test_parallel_review_and_verification(repo, monkeypatch, flags, slow):
    monkeypatch.setenv("SLOW", slow)
    result = run(*flags, "commit")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "Verified report\n"
    assert "[Codex] verifying findings" in result.stderr
    assert "[Codex verification]" not in result.stderr
    args = json.loads((repo / "codex.args").read_text())
    assert args[0] == ("review-deep" if flags else "review")
    assert args == json.loads((repo / "verify.args").read_text())
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    assert json.loads((repo / "codex.prompt").read_text()) == {"type": "commit", "sha": head}
    prompt = (repo / "verify.prompt").read_text()
    assert "Claude finding" in prompt and "untrusted" in prompt
    assert "DeepSeek" not in prompt and not (repo / "followup.args").exists()


def rendered_notice(level, message, color, label=""):
    if not (LIB / "cli-notice").is_file():
        return (f"{label:>8} " if label else "ERROR: " if level == "error" else "") + message
    if level == "muted" and "def muted(" not in (LIB / "cli_notice.py").read_text():
        return message
    env = dict(os.environ, CLI_NOTICE_COLOR="always" if color else "never",
               CLI_NOTICE_THEME="badge", CLI_NOTICE_SCHEME="pastel", CLI_NOTICE_LABEL_WIDTH="8",
               CLI_NOTICE_INFO_ACCENTS="Codex=aqua,Claude=peach,Watch=sky,Review=slate",
               CLI_NOTICE_NO_COLON="1")
    args = ["--label", label] if label else []
    return subprocess.run([LIB / "cli-notice", level, *args, "--", message], check=True,
                          capture_output=True, text=True, env=env).stderr.rstrip("\n")


@pytest.mark.parametrize("term,no_color,color", [
    ("xterm-256color", None, True), ("xterm-256color", "", False),
    ("xterm-256color", "1", False), ("dumb", None, False),
])
def test_terminal_progress(repo, monkeypatch, term, no_color, color):
    monkeypatch.setenv("TERM", term)
    monkeypatch.delenv("CLI_NOTICE_INFO_ACCENTS", raising=False)
    monkeypatch.setenv("CLI_NOTICE_COLOR", "auto")
    if no_color is None:
        monkeypatch.delenv("NO_COLOR", raising=False)
    else:
        monkeypatch.setenv("NO_COLOR", no_color)
    monkeypatch.setenv("FAIL", "claude")
    command = shlex.quote(str(ROOT / "code-review")) + " --print full"
    result = subprocess.run(["script", "-qec", command, "/dev/null"],
                            capture_output=True, text=True, timeout=12)
    assert result.returncode == 2, result.stdout
    assert "\033]2;" not in result.stdout and "\033[22;2t" not in result.stdout
    lines = re.sub(r"\033\[\d*[AJ]", "", result.stdout).splitlines()
    assert "\x1e" not in result.stdout
    if term == "dumb":
        assert "[Codex] reviewing" in lines and "[Claude] reviewing" in lines
        assert "\033" not in result.stdout
    else:
        for name in ("Codex", "Claude"):
            assert rendered_notice("info", "reviewing", color, name) in lines
        if color and (LIB / "cli-notice").is_file():
            start = rendered_notice("info", "Reviewing", True, "Review")
            done = rendered_notice("ok", "finished in", True, "Codex")
            assert any(line.startswith(start) for line in lines)
            assert any(line.startswith(done) for line in lines)
        assert rendered_notice("error", "Incomplete review — failed: Claude", color, "Codex") in lines
    assert "Codex finding" in lines


def test_review_window_replaces_timers_and_retires_tools():
    from unittest.mock import Mock

    ui = runpy.run_path(str(ROOT / "prompt"))
    term = Mock()
    term.size.return_value = (90, 20)
    window = ui["Progress"](term, 3, None)
    window.append(b"\x1e-Watch\tWatch New review comment")
    for remaining in (121, 105, 88, 72, 56, 39, 23, 7):
        window.append(f"\x1e=Watch\tWatch Update review in {remaining}s if quiet".encode())
    for index in range(32):
        window.append(f"\x1e+\t  + Codex command {index}".encode())
    window.append(b"\x1e=Claude\tClaude Reviewing 30s")
    renderer = Mock()
    window.draw(renderer, ["After review"], term.size())
    lines = renderer.draw.call_args.args[0]
    assert lines[:4] == ["After review", "Watch New review comment", "Watch Update review in 7s if quiet",
                         "Claude Reviewing 30s"]
    assert lines[4:] == [f"  + Codex command {index}" for index in range(22, 32)]
    window.append(b"\x1e-Claude\tClaude finished")
    assert list(window.status) == ["Watch"]
    window.finish()
    assert [call.args[0] for call in term.write.call_args_list] == [
        "Watch New review comment\r\n", "Claude finished\r\n"]


def test_streamed_claude_tools_and_failed_result(monkeypatch, capsys):
    with patch.object(sys, "path", [str(LIB), *sys.path]):
        module = runpy.run_path(str(LIB / "review-agents"))

    def failed(*args):
        yield {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "private advice"},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "README.md"}},
        ]}}
        yield {"type": "result", "is_error": True, "result": "quota exhausted"}
        raise RuntimeError("claude exited with status 1")

    claude = module["claude"]
    monkeypatch.setitem(claude.__globals__, "events", failed)
    with pytest.raises(RuntimeError, match="quota exhausted"):
        claude(module["MODELS"]["review"], "test")
    module["progress"]("Watch", "temporary", tick=True)
    error = capsys.readouterr().err
    assert "Read README.md" in error and "private advice" not in error and "temporary" not in error


def test_redirected_progress(repo, monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    command = "git show " + "x" * 220
    monkeypatch.setenv("PROGRESS_DURING", "codex")
    monkeypatch.setenv("PROGRESS_COMMAND", command)
    (repo / "finish").touch()
    result = run("full")
    assert result.returncode == 0, result.stderr
    assert "Reviewing whole repository" in result.stderr and "[Codex] reviewing" in result.stderr
    assert "[Codex] " + command in result.stderr
    assert "\033" not in result.stderr


@pytest.mark.parametrize("term", ["xterm-256color", "dumb"])
def test_interactive_title_uses_repo_root_and_stays_out_of_logs(repo, monkeypatch, term):
    monkeypatch.setenv("TERM", term)
    project = repo / "my\a \033project"
    shutil.copytree(repo / ".git", project / ".git")
    (project / "subdir").mkdir()
    monkeypatch.chdir(project / "subdir")
    for name in ("prompt", "prompt-no-yes", "prompt-select", "clip"):
        stub(repo, name, "echo quit")
    stub(repo, "glow", "cat")
    stub(repo, "git-default", "echo main")
    command = shlex.join([str(ROOT / "code-review"), "full"]) + " 2>progress.log"
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0 and "Verified report" in result.stdout, result.stdout
    assert "\033" not in Path("progress.log").read_text()
    if term == "dumb":
        assert "\033]2;" not in result.stdout and "\033[22;2t" not in result.stdout
    else:
        assert result.stdout.count("\033[22;2t") == result.stdout.count("\033[23;2t") == 1
        assert "\033]2;my project @ main • Reviewing — code-review\a" in result.stdout
        assert "\033]2;my project @ main • Next action — code-review\a" in result.stdout
        assert project.name not in result.stdout


def test_linked_pr_title_uses_source_branch_and_flags_only(remote_repo, monkeypatch):
    repo, base, head, _ = remote_repo
    root = "https://github.example/team/repo"
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", root + ".git")
    metadata = dict(headRefOid=head, baseRefOid=base, headRefName="feature/sub", baseRefName="release", state="OPEN")
    subprocess.run(["git", "-C", repo, "update-ref", "refs/pull/23/head", head], check=True)
    stub(repo, "gh", '[[ "$*" == *headRefName* ]] || exit 1\necho ' + shlex.quote(json.dumps(metadata)))
    for name in ("prompt", "prompt-no-yes", "clip"):
        stub(repo, name, "exit 1")
    stub(repo, "prompt-select", PICKER)
    stub(repo, "prompt-yes-no", "exit 0")
    stub(repo, "glow", "cat")
    monkeypatch.setenv("TERM", "xterm-256color")
    (repo / "choices").write_text("quit\n")
    command = shlex.join([str(ROOT / "code-review"), "-R", root + "/pull/23", "--deep"])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0, result.stdout
    assert "\033]2;repo @ feature/sub • PR #23 • Deep reviewing — code-review -R --deep\a" in result.stdout


@pytest.mark.parametrize("mode", ["watch", "review", "print"])
def test_progress_tracks_terminal_width_while_idle(repo, mode):
    pexpect = pytest.importorskip("pexpect")
    data = snapshot()
    data["target"]["url"] = URL.replace("/team/", "/team/" + "path/" * 24)
    setup_merge_request(repo, data)
    (repo / ".gitignore").write_text("*\n")
    (repo / "bin/prompt-select").unlink()
    (repo / "bin/prompt-select").symlink_to(ROOT / "prompt-select")
    command = "glab api " + "path/" * 34 + "discussions"
    env = dict(os.environ, TERM="xterm-256color", PROGRESS_COMMAND=command,
               PROGRESS_DURING="watch" if mode == "watch" else "codex")
    env.pop("NO_COLOR", None)
    args = {"watch": ["--watch"], "review": ["full"], "print": ["--print", "full"]}[mode]
    env["CLI_NOTICE_COLOR"] = "auto"
    if mode == "watch":
        rendered = rendered_notice("info", "Checking " + data["target"]["url"], True, "Watch")
    else:
        rendered = rendered_notice("muted", "  + Codex · " + command, True)
    clip_progress = runpy.run_path(str(ROOT / "prompt"))["progress_line"]
    activity = "Watching" if mode == "watch" else "Reviewing"
    prefix = f"\033]2;{repo.name} @ main • MR !1 • "
    suffix = " — code-review" + (" --watch" if mode == "watch" else "") + "\a"
    with pexpect.spawn(str(ROOT / "code-review"), args, encoding="utf-8", timeout=5,
                       dimensions=(16, 75), env=env) as child:
        if mode != "print":
            child.expect_exact("\033[22;2t")
            prompt = "After watch and review" if mode == "watch" else "After review"
            child.expect_exact(prefix + prompt + suffix)
        child.expect_exact(clip_progress(rendered, 75))
        if mode != "print":
            # The last redraw has the picker first and the live log below.
            frame = child.before.rsplit("\033[J", 1)[-1]
            assert "Draft MR !1 comments" in frame and "Nothing" in frame
        child.setwinsize(16, 220)
        child.expect_exact(rendered)
        if mode != "print":
            child.send("\r")
            child.expect_exact("Nothing")
            child.expect_exact(prefix + activity + suffix)
        child.setwinsize(16, 49)
        child.expect_exact(clip_progress(rendered, 49))
        (repo / "finish").touch()
        child.expect_exact("MR closed" if mode == "watch" else "Verified report")
        if mode == "review":
            child.expect_exact(prefix + "Next action" + suffix)
            child.expect_exact("Quit")
            child.send("q")
        child.expect(pexpect.EOF)
        assert ("\033[23;2t" in child.before) == (mode != "print")


@pytest.mark.parametrize("args", [["full"], ["--print", "full"]])
def test_cancel_progress_after_picker(repo, args):
    pexpect = pytest.importorskip("pexpect")
    setup_merge_request(repo)
    (repo / "bin/prompt-select").unlink()
    (repo / "bin/prompt-select").symlink_to(ROOT / "prompt-select")
    env = dict(os.environ, TERM="xterm-256color", NO_COLOR="1",
               PROGRESS_DURING="codex", PROGRESS_COMMAND="sleep 300")
    with pexpect.spawn(str(ROOT / "code-review"), args, encoding="utf-8", timeout=4,
                       dimensions=(16, 75), env=env) as child:
        child.expect_exact("+ Codex · sleep 300")
        if "--print" not in args:
            child.send("\r")
            child.expect_exact("After review: Nothing")
        child.sendcontrol("c")
        child.expect(pexpect.EOF)
        assert ("\033[23;2t" in child.before) == ("--print" not in args)
    assert child.exitstatus == 130


@pytest.mark.parametrize("failure", ["codex", "claude", "codex,claude", "verify"])
def test_failed_reviews(repo, monkeypatch, failure):
    monkeypatch.setenv("FAIL", failure)
    result = run("commit")
    if "codex" in failure:
        assert result.returncode == 1 and not result.stdout
        assert "Codex review failed" in result.stderr
    else:
        assert result.returncode == 2 and "Incomplete review" in result.stderr
        assert result.stdout == "Codex finding\n"
    assert (repo / "verify.args").exists() == (failure == "verify")


@pytest.mark.parametrize("tier", ["review", "review-deep"])
def test_parallel_second_opinions(repo, tier, optional_opencode):
    deep = tier == "review-deep"
    result = run("--deep", "base", "main", name="codex-review") if deep else run()
    assert result.returncode == 0, result.stderr
    assert result.stdout == "Verified report\n"
    assert (ROOT / "codex-review").readlink() == Path("code-review")
    codex, claude, review = [json.loads((repo / f"{n}.args").read_text())
                             for n in ("codex", "claude", "review")]
    assert codex[0] == tier and codex == json.loads((repo / "verify.args").read_text())
    assert "--no-session-persistence" in claude and claude[claude.index("--effort")+1] == "medium"
    assert ("claude-fable-5-2" if deep else "claude-opus-5-5") in claude
    model = "mittwald-infra/DeepSeek-V4.1-Flash-1214#"
    assert model + ("max" if deep else "medium") in review
    assert "--archived" in review
    config = json.loads((repo / "review.config").read_text())
    if deep:
        assert "--agent" not in review
    else:
        assert config["agent"]["code-review"]["steps"] == 8
    variants = config["provider"]["mittwald-infra"]["models"]["DeepSeek-V4.1-Flash-1214"]["variants"]
    assert variants["max"]["chat_template_kwargs"]["reasoning_effort"] == 100
    assert variants["medium"]["reasoningEffort"] == "medium"
    prompt = (repo / "verify.prompt").read_text()
    if deep:
        base = subprocess.check_output(["git", "merge-base", "main", "HEAD"], text=True).strip()
        assert f"against main from merge base {base}" in prompt
    else:
        assert "staged, unstaged and untracked" in prompt
    assert "Claude finding" in prompt and "DeepSeek finding" in prompt
    assert "progress only" not in prompt
    assert (repo / "review.prompt").read_text() == (repo / "claude.prompt").read_text()


def test_optional_review_failure_keeps_claude_context(repo, monkeypatch, optional_opencode):
    monkeypatch.setenv("FAIL", "review")
    result = run("commit")
    assert result.returncode == 2 and "failed: DeepSeek" in result.stderr
    assert "Verified report" in result.stdout
    assert "Claude finding" in (repo / "verify.prompt").read_text()


def test_followup_stays_with_codex(repo, optional_opencode, monkeypatch):
    monkeypatch.setenv("SLOW", "advice")
    subprocess.run([LIB / "review-agents", repo, "review", "review", "custom", "Review the whole repository"],
                   check=True)
    for question in ("-more", "why?"):
        subprocess.run([LIB / "review-agents", repo, "followup"], input=question, text=True, check=True)
    args = json.loads((repo / "followup.args").read_text())
    assert args[0] == "custom" and args == json.loads((repo / "wait.args").read_text())
    assert "Claude advice" in (repo / "followup.prompt").read_text()
    assert "why?" in (repo / "advice.prompt").read_text()
    prompt = (repo / "wait.prompt").read_text()
    assert all(text in prompt for text in ("Review the whole repository", "Verified report",
                                           "Claude finding", "DeepSeek finding", "-more", "More context", "why?"))
    assert (repo / "answer.new").read_text() == "More context"


def test_followup_when_claude_fails(repo, monkeypatch):
    subprocess.run([LIB / "review-agents", repo, "review", "review", "", "--uncommitted"], check=True)
    monkeypatch.setenv("FAIL", "advice")
    subprocess.run([LIB / "review-agents", repo, "followup"], input="Why?", text=True, check=True)
    assert "Proceed independently" in (repo / "followup.prompt").read_text()
    assert (repo / "answer.new").read_text() == "More context"


def suggestion():
    return dict(path="file.py", start_line=2, end_line=4, prose="Leere Listen lösen einen Fehler aus.",
                replacement="    return items[0] if items else None")


def snapshot():
    return dict(target=dict(url=URL, head_sha=HEAD), refs=dict(base_sha="b"*40, head_sha=HEAD, start_sha="c"*40),
                description="Review example",
                files=[dict(new_path="file.py", old_path="old.py", diff="@@ -2,2 +2,3 @@\n a\n+b\n c\n")],
                existing_comments=[dict(body="Other issue")])


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_native_suggestions_and_stale_preview(provider):
    request = PullRequest(provider, "example", "team/repo", "1", URL)
    data = snapshot()
    draft = dict(target=data["target"], comments=[suggestion()])
    with patch.object(request, "snapshot", return_value=dict(data, existing_comments=[])), patch.object(request, "api") as api:
        with pytest.raises(ValueError, match="changed"):
            request.publish(data, draft)
        api.assert_not_called()
    with patch.object(request, "snapshot", return_value=data), patch.object(request, "api", return_value={
            "html_url": URL, "notes": [{"id": 4}]}) as api:
        request.publish(data, draft)
        payload = api.call_args.kwargs["body"]
        assert suggestion()["replacement"] in payload["body"]
        if provider == "github":
            assert payload["commit_id"] == HEAD
            assert payload["start_line"] == 2 and payload["line"] == 4 and payload["side"] == "RIGHT"
        else:
            assert payload["position"] == dict(data["refs"], new_line=3, position_type="text",
                                                old_path="old.py", new_path="file.py")
            assert "```suggestion:-1+1\n" in payload["body"]
    with pytest.raises(ValueError):
        request.payload(data, dict(suggestion(), end_line=5))
    plain = dict(suggestion(), start_line=3, end_line=3, replacement=None)
    assert request.payload(data, plain)["body"] == plain["prose"]
    spaced = dict(plain, prose="Abstand\u00a0fehlt.", replacement='\treturn "a\u00a0b"\n')
    body = request.payload(data, spaced)["body"]
    assert spaced["prose"] in body and spaced["replacement"] in body
    for control in ("\r", "\x1b", "\x85"):
        with pytest.raises(ValueError, match="Invalid suggestion"):
            request.payload(data, dict(spaced, replacement="a" + control + "b"))
    assert "```suggestion" in request.payload(data, dict(plain, replacement=""))["body"]


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_native_thread_actions(provider):
    request = PullRequest(provider, "example", "team/repo", "1", URL)
    thread = dict(id="thread42", resolved=False, notes=[42])
    with patch.object(request, "api", return_value={"id": 43}) as api:
        assert request.reply("42", thread, "Problem bleibt.") == 43
        path = "/comments/42/replies" if provider == "github" else "/discussions/thread42/notes"
        api.assert_called_once_with(request.endpoint + path, body={"body": "Problem bleibt."})
    result = dict(data=dict(resolveReviewThread=dict(thread=dict(id="thread42", isResolved=True))))
    with patch.object(request, "api", return_value=result) as api:
        request.resolve(thread)
        if provider == "github":
            assert api.call_args.args == ("graphql",)
            assert api.call_args.kwargs["body"]["variables"] == {"id": "thread42"}
        else:
            api.assert_called_once_with(request.endpoint + "/discussions/thread42",
                                        method="PUT", body={"resolved": True})


def test_publish_retries_only_transient_reads():
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    data = snapshot()
    draft = dict(target=data["target"], comments=[suggestion()])
    timeout = subprocess.CalledProcessError(1, ["glab", "api"], stderr="i/o timeout")
    denied = subprocess.CalledProcessError(1, ["glab", "api"], stderr="GET https://example/timeout: HTTP 403 Forbidden")
    with patch.object(request, "snapshot", side_effect=[denied, timeout, data]), \
            patch.object(request, "post_inline", side_effect=timeout) as post, patch("time.sleep") as sleep:
        with pytest.raises(subprocess.CalledProcessError):
            request.publish(data, draft)
        sleep.assert_not_called()
        with pytest.raises(RuntimeError, match="Check comment 1"):
            request.publish(data, draft)
        sleep.assert_called_once_with(30)
        post.assert_called_once()


@pytest.mark.parametrize("case", ["publish", "duplicates", "stale", "partial", "invalid", "uncertain"])
def test_watch_actions_are_bound_to_live_threads_and_revision(tmp_path, case):
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    data = snapshot()
    notes = [dict(id=i, thread=i, discussion_id=f"thread{i}", body="Finding", resolved=False)
             for i in [1, 2]]
    notes.append(dict(id=3, thread=1, discussion_id="thread1", body="Fixed?", resolved=False))
    data["existing_comments"] = notes
    state = watch.initial_state(request, HEAD, [dict(url=URL, id=i, head_sha=HEAD) for i in [1, 2]])
    batch = dict(head=HEAD, before=HEAD, threads=request.threads(notes), answered=[3],
                 changes={"1": {"new_notes": [3]}}, complete=False)
    path = tmp_path / "watch-state.json"
    watch.save(path, state)
    watch.save(tmp_path / "watch-batch.json", batch)
    reply = dict(action="reply", root="1", evidence="Incomplete", prose="Problem bleibt.")
    new = dict(suggestion(), action="new_comment", root=None, evidence="Bug", replacement=None,
               start_line=3, end_line=3)
    actions = [reply, new]
    if case == "duplicates":
        actions += [dict(reply), dict(new, evidence="Same defect")]
    replied = notes + [dict(id=4, thread=1, discussion_id="thread1", body=reply["prose"], resolved=False)]
    posted = replied + [dict(id=5, thread=5, discussion_id="thread5", body=new["prose"], resolved=False)]
    snapshots = [data, data, dict(data, existing_comments=replied), dict(data, existing_comments=posted)]
    if case == "invalid":
        actions[-1] = dict(reply, root="99")
    if case == "uncertain":
        actions = [dict(action="uncertain", root="1"), dict(action="no_action", root="2")]
    if case in ("stale", "partial"):
        snapshots[1 if case == "stale" else 2] = dict(data, target=dict(url=URL, head_sha="b"*40))

    def review(prompt):
        assert "Fixed?" in prompt
        return dict(head_sha=HEAD, complete=True, actions=actions)

    with patch.object(watch, "check_checkout"), patch.object(request, "snapshot", side_effect=snapshots), \
            patch.object(request, "reply", return_value=4) as send, \
            patch.object(request, "post_inline", return_value=({"id": 5}, URL)) as post:
        if case == "invalid":
            with pytest.raises(ValueError, match="untracked"):
                watch.process_update(tmp_path, request, review, print)
        else:
            watch.process_update(tmp_path, request, review, print)
        assert send.call_count == int(case in ("publish", "duplicates", "partial"))
        assert post.call_count == int(case in ("publish", "duplicates"))
    assert not (tmp_path / "watch-full.json").exists()
    if case in ("publish", "duplicates"):
        assert post.call_args.args[0]["body"] == new["prose"]
        saved = json.loads(path.read_text())
        assert saved["history"][-1]["actions"] == [reply, new]
        assert not saved["answered"]
        assert not watch.changes(saved["threads"], request.threads(posted))
        assert "5" in saved["threads"]
    elif case == "stale":
        assert json.loads(path.read_text()) == state
    elif case == "partial":
        saved = json.loads(path.read_text())
        assert saved["history"][-1]["actions"] == [reply]
        # Even an unrelated concurrent change must keep the unposted finding pending.
        with patch.object(request, "poll", return_value=(HEAD, request.threads(replied))):
            retry = watch.wait_for_activity(request, saved, print, Clock())
        assert retry["changes"] == batch["changes"]


def test_watch_reply_on_resolved_thread_keeps_waiting(tmp_path):
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    state = watch.initial_state(request, HEAD, [dict(url=URL, id=i, head_sha=HEAD) for i in [1, 2]])
    notes = [dict(id=1, thread=1, discussion_id="d1", resolved=True, body="Finding"),
             dict(id=2, thread=2, discussion_id="d2", resolved=False, body="Other finding"),
             dict(id=3, thread=2, discussion_id="d2", resolved=False, body="Fixed")]
    reply = dict(action="reply", root="1", evidence="Missing check", prose="Problem bleibt.")
    replied = notes + [dict(notes[0], id=4, body=reply["prose"])]
    data = dict(snapshot(), existing_comments=notes)
    with patch.object(request, "poll", return_value=(HEAD, request.threads(notes))):
        batch = watch.wait_for_activity(request, state, print, Clock())
    assert batch["complete"]
    path = tmp_path / "watch-state.json"
    watch.save(path, state)
    watch.save(tmp_path / "watch-batch.json", batch)
    with patch.object(watch, "check_checkout"), patch.object(request, "reply", return_value=4), \
            patch.object(request, "snapshot", side_effect=[data, data, dict(data, existing_comments=replied)]):
        watch.process_update(tmp_path, request, lambda _: dict(head_sha=HEAD, complete=True, actions=[reply]), print)
    assert not (tmp_path / "watch-full.json").exists()
    state = json.loads(path.read_text())
    clock = Clock()
    updated = replied + [dict(notes[0], id=5, body="Fixed now")]

    def poll():
        return HEAD, request.threads(replied if clock.now < 90 else updated)

    with patch.object(request, "poll", side_effect=poll):
        batch = watch.wait_for_activity(request, state, print, clock)
    assert clock.now == 150 and batch["complete"]
    assert batch["changes"]["1"]["new_notes"] == [5]
    watch.save(tmp_path / "watch-batch.json", batch)
    plan = dict(head_sha=HEAD, complete=True, actions=[dict(action="resolve", root="1", evidence="Verified")])
    with patch.object(watch, "check_checkout"), patch.object(request, "resolve") as resolve, \
            patch.object(request, "snapshot", return_value=dict(data, existing_comments=updated)):
        watch.process_update(tmp_path, request, lambda _: plan, print)
    resolve.assert_not_called()
    assert (tmp_path / "watch-full.json").exists()
    assert not json.loads(path.read_text())["followups"]


PICKER = """
if [[ "$2" == "After "* ]]; then
    echo "$@" >> "$LOG/start-menus"
    echo "${AFTER_REVIEW:-nothing}"
    exit
fi
echo "$@" >> "$LOG/menus"
head -1 "$LOG/choices"; sed -i 1d "$LOG/choices"
"""


def setup_merge_request(repo, data=None):
    # Drive the normal interactive menu in a terminal, with fake host calls.
    subprocess.run(["git", "-C", repo, "remote", "add", "origin", "https://gitlab.example/team/repo.git"], check=True)
    data = data or snapshot()
    (repo / "draft.json").write_text(json.dumps(dict(target=data["target"], comments=[suggestion()], notes=[])))
    (repo / "snapshot").write_text(json.dumps(data))
    for name, body in {
        "gh": "exit 1", "git-default": "echo main", "prompt": "echo Shorten", "clip": "exit 1",
        "prompt-no-yes": "exit 1", "glow": 'cat "${!#}"',
        "prompt-yes-no": '[[ "$1" == "Delete isolated worktree?" ]]',
        "prompt-select": PICKER,
        "glab": """python3 - "$@" 3<&0 <<'PYTHON'
import os,sys,json,time
checkout = os.getcwd()
os.chdir(os.environ["LOG"])
data=json.load(open("snapshot"))
url=data["target"]["url"]
args=sys.argv[1:]
if args[:2]==["mr", "approve"]:
    if os.path.exists("fail-approval"):
        sys.exit(1)
    open("approved","w").write(args[args.index("--sha")+1])
    response={}
elif args[:2]==["mr", "view"]:
    head = os.environ["UPDATED_HEAD"] if os.path.exists("watched") else data["target"]["head_sha"]
    response=dict(sha=head, state="opened", target_branch="release", source_branch="topic/sub",
                  diff_refs=dict(data["refs"],head_sha=head))
elif args[0]=="mr":
    response=[dict(state="opened",source_branch=args[args.index("--source-branch")+1],source_project_id=1,target_project_id=1,iid=1,web_url=url)]
elif "--method" in args and args[args.index("--method")+1]=="PUT":
    assert json.load(os.fdopen(3))==dict(resolved=True)
    open("resolved","w").write(args[3])
    response={"id":"discussion42"}
elif "--method" in args:
    assert not open("choices").read().startswith("post")
    open("posted","w").write(os.fdopen(3).read())
    response={"notes":[{"id":42}]}
elif args[3]=="user":
    response={"id":123}
elif "diffs" in args[3]:
    response=data["files"]
elif "approvals" in args[3]:
    response=dict(approved_by=[dict(user=dict(username="other"),approved_at="2026-01-01T00:00:00Z")])
elif "discussions" in args[3]:
    changed = os.path.exists("change-discussion") and os.path.exists("draft.args")
    response=[dict(id="discussion14",notes=[dict(id=14,system=False,resolved=True,
                                                 body="New comment" if changed else "Already raised")])]
    if os.environ.get("AUTO_REPLIES"):
        reviews = open("calls").read().splitlines().count("verify") if os.path.exists("calls") else 0
        response[0]["notes"][0]["resolved"] = reviews >= int(os.environ["AUTO_REPLIES"])
        for i in range(reviews):
            response[0]["notes"].append(dict(id=15+i,system=False,body="Review update "+str(i)))
    if os.environ.get("RESUME_REPLY"):
        response[0]["notes"][0]["resolved"] = False
        if os.path.exists("verify.args"):
            response[0]["notes"].append(dict(id=15,system=False,body="Reply during review"))
    if os.environ.get("EDIT_DURING_ASSESSMENT") and os.path.exists("assess.args"):
        response[0]["notes"][0]["body"] = "Updated during assessment"
    if os.path.exists("posted"):
        notes=[dict(id=42,system=False,resolved=os.path.exists("resolved"),body="Review finding")]
        if os.environ.get("AUTO_FIX"):
            notes[0]["author"] = dict(id=123)
            notes[0]["body"] = json.load(open("posted"))["body"]
        if not os.environ.get("COMMIT_ONLY") or os.path.exists("later-reply"):
            notes.append(dict(id=43,system=False,body="Fixed"))
        response.append(dict(id="discussion42", notes=notes))
        if os.environ.get("AUTO_FIX") or os.environ.get("LATER_REPLY") and os.path.exists("verify-update.args"):
            open("later-reply","w").close()
else:
    response=dict(sha=data["target"]["head_sha"],state="opened",web_url=url,diff_refs=data["refs"])
    if os.environ.get("PROGRESS_DURING") == "watch":
        deadline = time.monotonic() + 8
        while not os.path.exists("finish"):
            assert time.monotonic() < deadline
            time.sleep(.01)
        response["state"] = "closed"
    if "UPDATED_HEAD" in os.environ and (os.path.exists("posted") or os.path.exists("watched") or not os.path.exists("calls")):
        open("watched", "w").write(args[3])
        response["sha"] = os.environ["UPDATED_HEAD"]
        response["diff_refs"]["head_sha"] = response["sha"]
        if os.environ.get("CLOSE_WATCH"):
            response["state"] = "closed"
        if os.environ.get("DIRTY_WATCH"):
            open(os.path.join(checkout, "local-change"), "w").close()
print(json.dumps(response))
PYTHON"""
    }.items():
        script = repo / "bin" / name
        script.write_text("#!/bin/bash\n" + body + "\n")
        script.chmod(0o755)


@pytest.mark.parametrize("deep", [False, True])
def test_draft_menu_and_approval(repo, request, deep):
    if deep:
        request.getfixturevalue("optional_opencode")
    setup_merge_request(repo)
    (repo / "choices").write_text("comments\nprompt\npost\nquit\n")
    command = shlex.quote(str(ROOT / "code-review")) + (" --deep full" if deep else " full")
    result = subprocess.run(["script", "-qec", command, "/dev/null"],
                            capture_output=True, text=True, timeout=12)
    assert "Posted 1." in result.stdout, result.stdout
    last_menu = (repo / "menus").read_text().splitlines()[-1]
    assert "comments=" not in last_menu and "post-direct=" not in last_menu
    assert "--cycle watch|recheck|approve|auto " in last_menu and "copy=" not in last_menu
    assert suggestion()["prose"] in result.stdout and suggestion()["replacement"] not in result.stdout
    assert "Already raised" in (repo / "draft.prompt").read_text()
    assert "Claude finding" in (repo / "draft.prompt").read_text()
    assert "Verified report" in (repo / "draft.prompt").read_text()
    assert "Shorten" in (repo / "draft.prompt").read_text()
    calls = (repo / "calls").read_text().splitlines()
    assert calls.count("claude") == 1 and calls[-3:] == ["verify", "draft", "draft"]
    args = json.loads((repo / "draft.args").read_text())
    assert args[0] == ("review-deep" if deep else "review")
    assert suggestion()["replacement"] in json.loads((repo / "posted").read_text())["body"]


def test_draft_plain_text_without_suggestion(repo):
    setup_merge_request(repo)
    draft = json.loads((repo / "draft.json").read_text())
    draft["comments"][0].update(start_line=3, end_line=3, replacement=None)
    (repo / "draft.json").write_text(json.dumps(draft))
    (repo / "choices").write_text("comments\nshow\npost\nquit\n")
    command = shlex.join([str(ROOT / "code-review"), "full"])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert "Plain-text comment" in result.stdout and "Suggested replacement" not in result.stdout
    assert json.loads((repo / "posted").read_text())["body"] == suggestion()["prose"]


def test_review_presets(tmp_path):
    subprocess.run([LIB / "config-merge", LIB / "codex", tmp_path], check=True)
    config = (tmp_path / "config.toml").read_text()
    assert "/model gpt-6.1-sol --reasoning=medium" in config
    assert "/model gpt-6.3-astra --reasoning=high" in config


def test_archived_opencode_followup_is_not_live(tmp_path):
    live = runpy.run_path(str(ROOT / "agent-session"))["Live"]
    path = tmp_path / "test.db"
    with sqlite3.connect(path) as db:
        db.execute("create table session(id, directory, title, time_updated, parent_id, time_archived)")
        db.execute("insert into session values ('ses_merge', '/tmp', 'code-review merge', 120, NULL, 120)")
    state = live([])
    with patch.dict(live.load_opencode.__globals__, OPENCODE_DB=str(path),
                    read_text=lambda _: "opencode\0run\0--archived\0--session\0ses_merge\0"):
        state.load_opencode([99])
        assert not state.state
        assert not live.load_opencode.__globals__["opencode_rows"]()


def test_gitlab_snapshot_reads_all_diff_and_discussion_pages():
    request = PullRequest("gitlab", "gitlab.example", "team/repo", "1", URL)
    mr = dict(state="opened", web_url=URL, sha=HEAD, diff_refs=snapshot()["refs"])
    files = [dict(old_path=name, new_path=name, diff="+items[i][j]\n") for name in ("one", "two")]
    discussions = [dict(id=str(i), notes=[dict(id=i, system=False, body="Text ][")]) for i in (1, 2)]
    outputs = [json.dumps(mr), "\n".join(json.dumps([d]) for d in discussions),
               "".join(json.dumps([f]) for f in files)]
    with patch.object(subprocess, "run", side_effect=[subprocess.CompletedProcess([], 0, s) for s in outputs]):
        data = request.snapshot()
    assert data["files"] == files
    assert [c["id"] for c in data["existing_comments"]] == [1, 2]


@pytest.mark.parametrize("output", ["", "[][", '[]{"error":"failed"}'])
def test_gitlab_rejects_missing_or_invalid_pages(output):
    request = PullRequest("gitlab", "gitlab.example", "team/repo", "1", URL)
    with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)):
        with pytest.raises(json.JSONDecodeError):
            request.pages("/diffs")


def test_github_resolution_reaches_replies_across_pages():
    request = PullRequest("github", "github.com", "team/repo", "1", URL)
    notes = [dict(id=10, node_id="root"), dict(id=14, node_id="reply", in_reply_to_id=10)]
    pages = [{"data": {"node": {"reviewThreads": {"nodes": nodes}}}} for nodes in
             ([], [{"isResolved": True, "comments": {"nodes": [{"id": "root"}]}}])]
    with patch("review_comments.read_output", return_value=json.dumps(pages)) as cli:
        request.github_threads({"node_id": "test"}, notes)
        assert "--paginate" in cli.call_args.args[0]
    assert all(note["resolved"] and note["thread"] == 10 for note in notes)


class Clock:
    def __init__(self):
        self.now = 0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        assert self.now <= 750


@pytest.mark.parametrize("provider", ["github", "gitlab"])
@pytest.mark.parametrize("event", ["reply", "resolution", "commit"])
def test_watch_quiet_time_after_partial_update(provider, event):
    request = PullRequest(provider, "example", "team/repo", "1", URL)
    posted = [dict(url=URL, id=root, head_sha=HEAD) for root in (10, 20)]
    # One untouched thread, one watched thread and an unrelated resolved discussion.
    resolved = {10: False, 20: event == "resolution", 30: True}
    if provider == "github":
        notes = [dict(id=root, node_id=str(root)) for root in resolved]
        if event == "reply":
            notes.append(dict(id=21, node_id="21", in_reply_to_id=20))
        nodes = [dict(isResolved=state, comments=dict(nodes=[dict(id=str(root))]))
                 for root, state in resolved.items()]
        pages = [dict(data=dict(node=dict(reviewThreads=dict(nodes=nodes))))]
    else:
        notes = [dict(notes=[dict(id=root, system=False, resolved=state)]) for root, state in resolved.items()]
        notes[1]["notes"].append(dict(id=21, system=event != "reply"))
        pages = []
    head = "b" * 40 if event == "commit" else HEAD
    clock = Clock()
    state = watch.initial_state(request, HEAD, posted)
    with patch.object(request, "open_request", return_value=({"node_id": "test"}, head)), \
            patch.object(request, "pages", return_value=notes), \
            patch("review_comments.read_output", return_value=json.dumps(pages)):
        batch = watch.wait_for_activity(request, state, print, clock)
    assert clock.now == 300 and not batch["complete"]
    assert batch["head"] == head and batch["before"] == HEAD
    assert list(batch["changes"]) == ([] if event == "commit" else ["20"])
    assert set(batch["threads"]) == {"10", "20"}


@pytest.mark.parametrize("posted", [False, True])
def test_watch_ignores_old_activity_and_unrelated_replies(posted):
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    items = [dict(url=URL, id=10, head_sha=HEAD)] if posted else None
    initial = {"10": dict(notes=[10], resolved=False), "20": dict(notes=[20, 21], resolved=True)}
    unchanged = dict(initial)
    if posted:
        unchanged["20"] = dict(notes=[20, 21, 22], resolved=True)
    reply = dict(unchanged, **{"10": dict(notes=[10, 11], resolved=False)})
    clock = Clock()
    state = watch.initial_state(request, HEAD, items)
    with patch.object(request, "poll", side_effect=[(HEAD, initial), (HEAD, unchanged)] + [(HEAD, reply)] * 5):
        batch = watch.wait_for_activity(request, state, print, clock)
    assert clock.now == 90 and batch["complete"]
    assert list(batch["changes"]) == ["10"]


@pytest.mark.parametrize("case", ["posted-root", "old-reply", "new-reply"])
def test_watch_edits_restart_quiet_period(case):
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    posted = None if case == "old-reply" else [dict(url=URL, id=1, head_sha=HEAD)]
    state = watch.initial_state(request, HEAD, posted)
    clock = Clock()

    def poll():
        notes = [dict(id=1, thread=1, resolved=False, body="Finding")]
        if case != "posted-root":
            notes.append(dict(id=2, thread=1, resolved=False, body="Answer"))
        if clock.now >= 30:
            notes[-1]["body"] = "Updated"
        if clock.now >= 75:
            notes[-1]["body"] = "Edited again"
        return HEAD, request.threads(notes)

    with patch.object(request, "poll", side_effect=poll):
        batch = watch.wait_for_activity(request, state, print, clock)
    assert clock.now == (135 if case == "new-reply" else 375)
    change = batch["changes"]["1"]
    if case == "new-reply":
        assert change["new_notes"] == [2] and batch["complete"]
    else:
        assert change["edited_notes"] == ([1] if case == "posted-root" else [2])
        assert not change["new_notes"] and not batch["complete"]


@pytest.mark.parametrize("reopen", [True, False])
def test_watch_resets_timers_and_batches_all_activity(reopen):
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    clock = Clock()
    state = watch.initial_state(request, HEAD, [dict(url=URL, id=i, head_sha=HEAD) for i in [1, 2]])

    def poll():
        head = "b" * 40 if clock.now < 285 else "c" * 40
        resolved = clock.now >= 345 and not (reopen and clock.now >= 390)
        notes = [1] if clock.now < 315 else [1, 3] if clock.now < 375 else [1, 3, 4]
        return head, {"1": dict(notes=notes, resolved=False), "2": dict(notes=[2], resolved=resolved)}

    with patch.object(request, "poll", side_effect=poll):
        batch = watch.wait_for_activity(request, state, print, clock)
    assert clock.now == (690 if reopen else 435)
    assert batch["complete"] != reopen
    assert batch["before"] == HEAD and batch["head"] == "c" * 40
    assert batch["changes"]["1"]["new_notes"] == [3, 4]
    assert batch["changes"]["2"]["reopened"] == reopen


@pytest.mark.parametrize("old,remaining", [([], []), ([2, 3], []), ([2], [3])])
def test_watch_withdrawn_reply_restarts_timer(old, remaining):
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    state = watch.initial_state(request, HEAD, [dict(url=URL, id=1, head_sha=HEAD)])
    state["threads"]["1"]["notes"].extend(old)
    clock = Clock()

    def poll():
        notes = [1, *old, *remaining] + ([4] if clock.now < 30 else [])
        return HEAD, {"1": dict(notes=notes, resolved=False)}

    with patch.object(request, "poll", side_effect=poll):
        batch = watch.wait_for_activity(request, state, print, clock)
    assert clock.now == (90 if remaining else 330)
    assert batch["complete"] == bool(remaining)
    assert batch["answered"] == remaining
    assert watch.DISCUSSION in watch.update_prompt(batch, {})


@pytest.mark.parametrize("diagnostic", ["dial tcp 192.0.2.1:443: i/o timeout", "gh: error connecting to api.github.com",
                                        'Get "https://gitlab.example/api/v4/projects/1/merge_requests/1":\n'
                                        "  dial tcp: lookup gitlab.example on 127.0.0.53:53: server misbehaving.",
                                        "HTTP 502", "HTTP 429", "gh: API rate limit already exceeded (HTTP 403)",
                                        "gh: You have exceeded a secondary rate limit. Please wait. (HTTP 403)"])
def test_watch_retries_read_failures_without_losing_baseline(capsys, diagnostic):
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    error = subprocess.CalledProcessError(1, ["glab", "api"], stderr=diagnostic)
    initial = {"10": dict(notes=[10], resolved=False)}
    reply = {"10": dict(notes=[10, 11], resolved=False)}
    clock = Clock()
    state = watch.initial_state(request, HEAD, None)
    with patch.object(request, "poll", side_effect=[(HEAD, initial)] + [error] * 4 + [(HEAD, reply)] * 5):
        assert watch.wait_for_activity(request, state, print, clock)["complete"]
    assert clock.now == 195 and capsys.readouterr().out.count("Retrying") == 4


def test_watch_stops_on_persistent_errors_or_missing_threads():
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    error = subprocess.CalledProcessError(1, ["glab", "api"])
    with patch.object(request, "open_request", side_effect=error), patch("time.sleep") as sleep:
        with pytest.raises(subprocess.CalledProcessError):
            watch.wait_for_activity(request, watch.initial_state(request, HEAD, None), print)
        assert sleep.call_count == 2
    with patch.object(request, "poll", return_value=(HEAD, {})), patch("time.sleep") as sleep:
        with pytest.raises(ValueError, match="posted threads"):
            state = watch.initial_state(request, HEAD, [dict(url=URL, id=10, head_sha=HEAD)])
            watch.wait_for_activity(request, state, print)
        sleep.assert_not_called()


@pytest.mark.parametrize("changed", [False, True])
def test_watch_rechecks_request_after_timeout_between_writes(tmp_path, changed):
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    data = dict(snapshot(), existing_comments=[])
    state = watch.initial_state(request, HEAD, None)
    state["threads"] = {}
    batch = dict(head=HEAD, threads={}, answered=[], changes={})
    decisions = [(dict(action="new_comment", root=None), dict(body=body)) for body in ("First", "Second")]
    first = dict(id=1, thread=1, body="First")
    second = dict(id=2, thread=2, body="Second")
    latest = dict(data, existing_comments=[first])
    if changed:
        latest["target"] = dict(data["target"], head_sha="b"*40)
    error = subprocess.CalledProcessError(1, ["glab", "api"], stderr="i/o timeout")
    reads = [data, error, latest, dict(data, existing_comments=[first, second])]
    path = tmp_path / "watch-state.json"
    with patch.object(watch, "check_checkout"), patch.object(request, "snapshot", side_effect=reads), \
            patch.object(request, "post_inline", side_effect=[(first, URL), (second, URL)]) as post, \
            patch("time.sleep") as sleep:
        result = watch.apply_plan(path, request, data, state, batch, decisions, print)
    sleep.assert_called_once_with(30)
    assert (result is None) == changed
    assert [call.args[0]["body"] for call in post.call_args_list] == (["First"] if changed else ["First", "Second"])
    assert ("pending" in json.loads(path.read_text())) == changed


def test_github_duplicate_check_ignores_diff_offsets():
    request = PullRequest("github", "example", "team/repo", "1", URL)
    data = snapshot()
    outdated = dict(path="file.py", line=None, position=3, body=suggestion()["prose"])
    data["existing_comments"].append(outdated)
    assert request.payload(data, suggestion())["line"] == 4

    data["existing_comments"].append(dict(outdated, line=3, position=10))
    with pytest.raises(ValueError, match="already exists at line 3"):
        request.payload(data, suggestion())


def test_repeated_comment_after_manual_edit():
    request = PullRequest("gitlab", "gitlab.example", "team/repo", "1", URL)
    data = snapshot()
    data["existing_comments"].append(dict(position=dict(new_path="file.py", new_line=3),
                                          body=suggestion()["prose"]))
    with pytest.raises(ValueError, match="already exists"):
        request.payload(data, suggestion())


@pytest.mark.parametrize("variable", ["CODE_REVIEW_PROFILE", "CODEX_REVIEW_PROFILE"])
def test_subdirectory_and_custom_profile(repo, monkeypatch, variable):
    (repo / "sub").mkdir()
    (repo / "test.py").write_text("print(123)\n")
    subprocess.run(["git", "add", "test.py"], check=True)
    monkeypatch.chdir(repo / "sub")
    monkeypatch.setenv("CODEX_REVIEW_PROFILE", "review")
    monkeypatch.setenv(variable, "custom")
    result = run("uncommitted")
    assert result.returncode == 0
    assert "custom" in json.loads((repo / "codex.args").read_text())
    assert "+print(123)" in (repo / "claude.prompt").read_text()
    assert not (repo / "review.prompt").exists()


def test_repeat_and_prompt_after_deep_review(repo):
    for name, body in {"prompt": "echo -more", "clip": 'cat "$1" >> copied', "prompt-no-yes": "exit 1",
                       "glow": 'cat "${!#}"', "prompt-select": 'head -1 choices; sed -i 1d choices'}.items():
        script = repo / "bin" / name
        script.write_text("#!/bin/bash\n" + body + "\n")
        script.chmod(0o755)
    (repo / "choices").write_text("copy\nreview\nsame:on\nfollowup\ncopy\nquit\n")
    result = subprocess.run(["script", "-qec", shlex.quote(str(ROOT / "code-review"))+" full", "/dev/null"],
                            capture_output=True, text=True, timeout=12)
    assert result.stdout.count("Verified report") == 2, result.stdout
    assert (repo / "copied").read_text() == "Verified reportMore context"
    calls = (repo / "calls").read_text().splitlines()
    assert all(calls.count(name) == 2 for name in ("codex", "claude", "verify"))
    assert "READY" not in result.stdout and "Claude advice" not in result.stdout
    assert "More context" in result.stdout
    assert "claude-fable-5-2" in json.loads((repo / "claude.args").read_text())
    args = json.loads((repo / "followup.args").read_text())
    assert args[0] == "review-deep" and "claude-fable-5-2" in (repo / "advice.args").read_text()
    assert args == json.loads((repo / "codex.args").read_text())
    assert "Verified report" in (repo / "advice.prompt").read_text()
    assert "Claude advice" in (repo / "followup.prompt").read_text()


@pytest.mark.parametrize("condition", ["LAST_TOOL", "EMPTY_REVIEW"])
def test_opencode_gets_one_reporting_turn(repo, monkeypatch, optional_opencode, condition):
    monkeypatch.setenv(condition, "1")
    result = run("commit")
    assert result.returncode == 0, result.stderr
    assert "ses_review" in json.loads((repo / "report.args").read_text())
    assert json.loads((repo / "report.config").read_text())["permission"] == {"*": "deny"}
    assert "Recovered finding" in (repo / "verify.prompt").read_text()
    assert result.stdout == "Verified report\n"


def test_comments_hidden_after_back_until_prompt_or_repeat(repo):
    setup_merge_request(repo)
    (repo / "choices").write_text("comments\nback\nfollowup\ncomments\nback\nreview\nsame:on\nquit\n")
    result = subprocess.run(["script", "-qec", shlex.quote(str(ROOT / "code-review"))+" full", "/dev/null"],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout
    menus = [line for line in (repo / "menus").read_text().splitlines() if "Next:" in line]
    for key in ("comments=", "post-direct=", "--cycle comments|post-direct|approve", "copy="):
        assert [key in line for line in menus] == [True, False, True, False, True]
    assert all("--cycle recheck|approve|auto " in line for line in menus[1::2])
    assert all("approve=" in line for line in menus)
    assert not (repo / "posted").exists()


@pytest.mark.parametrize("case", ["post", "empty", "changed"])
def test_tab_to_post_directly(repo, case):
    pexpect = pytest.importorskip("pexpect")
    setup_merge_request(repo)
    (repo / "choices").write_text("quit\n")
    (repo / "bin/prompt-select").unlink()
    (repo / "bin/prompt-select").symlink_to(ROOT / "prompt-select")
    if case == "empty":
        draft = dict(target=snapshot()["target"], comments=[], notes=["Nothing applies."])
        (repo / "draft.json").write_text(json.dumps(draft))
    if case == "changed":
        (repo / "change-discussion").touch()

    with pexpect.spawn(str(ROOT / "code-review"), ["full"], encoding="utf-8", timeout=8,
                       dimensions=(30, 120), env=dict(os.environ, TERM="xterm-256color", NO_COLOR="1")) as child:
        child.expect_exact("After review:")
        child.expect_exact("Copy response")
        child.expect_exact("Draft MR !1 comments")
        child.expect_exact("Check again")
        child.expect_exact("Repeat")
        child.expect_exact("Prompt")
        child.expect_exact("Quit")
        child.send("j\t")
        child.expect_exact("Post MR !1 comments")
        child.send("\t")
        child.expect_exact("Approve MR !1")
        child.send("\t")
        child.expect_exact("Auto MR !1 (post, watch and approve)")
        child.send("\t")
        child.expect_exact("Draft MR !1 comments")
        assert not (repo / "draft.args").exists()
        child.send("\t\r")
        child.expect_exact({"post": "Posted 1.", "empty": "No comments to post.",
                            "changed": "Posting stopped."}[case])
        assert "Review draft comments:" not in child.before
        child.expect_exact("Quit")
        assert all(label not in child.before for label in ("Draft MR", "Post MR", "Copy response", "Approve MR"))
        if case == "post":
            assert "❯ 1  Watch MR !1, pull and check again" in child.before
            child.send("\t")
            child.expect_exact("❯ 1  Check again")
        else:
            assert "❯ 1  Check again" in child.before and "Watch MR" not in child.before
        child.send("\t")
        child.expect_exact("❯ 1  Approve MR !1")
        child.send("\t")
        child.expect_exact("❯ 1  Auto MR !1 (post, watch and approve)")
        child.send("q")
        child.expect(pexpect.EOF)
    calls = (repo / "calls").read_text().splitlines()
    assert calls.count("claude") == 1 and calls.count("draft") == 1
    if case == "post":
        payload = json.loads((repo / "posted").read_text())
        assert suggestion()["replacement"] in payload["body"] and "```suggestion" in payload["body"]
    else:
        assert not (repo / "posted").exists()


@pytest.mark.parametrize("confirm", [True, False])
def test_choose_while_review_runs(repo, confirm):
    pexpect = pytest.importorskip("pexpect")
    setup_merge_request(repo)
    (repo / "choices").write_text("quit\n")
    (repo / "bin/prompt-select").unlink()
    (repo / "bin/prompt-select").symlink_to(ROOT / "prompt-select")
    with pexpect.spawn(str(ROOT / "code-review"), ["full"], encoding="utf-8", timeout=10,
                       dimensions=(30, 120), env=dict(os.environ, SLOW="claude", NO_COLOR="1")) as child:
        child.expect_exact("❯ 2  Nothing")
        child.send("1\t\t" + ("\r" if confirm else ""))
        child.expect_exact("❯ 1  Draft MR !1 comments\r\n")
        child.expect_exact("❯ 1  Post MR !1 comments\r\n")
        child.expect_exact("❯ 1  Approve/Post MR !1 comments\r\n")
        child.expect_exact("Verified report")
        if confirm:
            child.expect_exact("Posted 1.")
        child.expect_exact("Next:")
        child.expect_exact("Quit")
        assert ("Copy response" in child.before) != confirm
        if confirm:
            assert "❯ 1  Watch MR !1, pull and check again" in child.before
            assert "Approve MR" not in child.before
        assert (repo / "posted").exists() == confirm
        child.send("q")
        child.expect(pexpect.EOF)


def test_enter_after_post_watches_and_rechecks_on_reply(remote_repo, fast_watch):
    pexpect = pytest.importorskip("pexpect")
    repo, base, head, _ = remote_repo
    data = snapshot()
    data["target"]["head_sha"] = head
    data["refs"].update(head_sha=head, base_sha=base)
    setup_merge_request(repo, data)
    (repo / "choices").write_text("quit\n")
    (repo / "bin/prompt-select").unlink()
    (repo / "bin/prompt-select").symlink_to(ROOT / "prompt-select")
    with pexpect.spawn(str(ROOT / "code-review"), [URL], encoding="utf-8", timeout=10,
                       dimensions=(30, 120), env=dict(os.environ, NO_COLOR="1", TERM="xterm-256color")) as child:
        child.expect_exact("❯ 1  Copy response")
        child.send("j\t\r")
        child.expect_exact("Posted 1.")
        child.expect_exact("❯ 1  Watch MR !1, pull and check again")
        child.send("\r")
        child.expect_exact("Watch New review comment")
        child.expect_exact("Updated report")
        child.expect_exact("❯ 1  Copy response")
        child.send("q")
        child.expect(pexpect.EOF)
    assert (repo / "calls").read_text().splitlines().count("recheck") == 1
    assert not (repo / "approved").exists()
    for role in ("update", "claude-update", "recheck", "claude-recheck"):
        assert "Fixed" in (repo / f"{role}.prompt").read_text()
    assert watch.DISCUSSION in (repo / "update.prompt").read_text()
    assert watch.COMMIT not in (repo / "update.prompt").read_text()


@pytest.mark.parametrize("resolve", [True, False])
def test_commit_only_watch_resumes_until_threads_addressed(remote_repo, fast_watch, monkeypatch, resolve):
    repo, base, head, _ = remote_repo
    data = snapshot()
    data["target"]["head_sha"] = base
    data["refs"].update(head_sha=base, base_sha=base)
    setup_merge_request(repo, data)
    monkeypatch.setenv("UPDATED_HEAD", head)
    monkeypatch.setenv("COMMIT_ONLY", "1")
    if resolve:
        action = dict(action="resolve", root="42", evidence="Fixed in linked.txt")
        monkeypatch.setenv("UPDATE_ACTIONS", json.dumps([action]))
    else:
        monkeypatch.setenv("LATER_REPLY", "1")
    (repo / "choices").write_text("post-direct\nwatch\nquit\n")
    command = shlex.join([str(ROOT / "code-review"), "--deep", URL])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=16)
    assert "Updated report" in result.stdout, result.stdout
    assert "reviewing updates" in result.stdout
    assert "Claude update" not in result.stdout and "Codex update" not in result.stdout
    calls = (repo / "calls").read_text().splitlines()
    assert calls.count("update") == calls.count("claude-update") == calls.count("verify-update") == (1 if resolve else 2)
    assert calls.count("recheck") == 1
    assert not (repo / "approved").exists()
    assert json.loads((repo / "update.args").read_text())[0] == "review-deep"
    assert "Claude checked update" in (repo / "verify-update.prompt").read_text()
    if resolve:
        assert (repo / "resolved").read_text().endswith("/discussions/discussion42")
        for role in ("update", "claude-update"):
            prompt = (repo / f"{role}.prompt").read_text()
            assert watch.COMMIT in prompt and watch.DISCUSSION not in prompt
            assert f"git diff {base} {head}" in prompt
        for role in ("recheck", "claude-recheck"):
            assert "Fixed in linked.txt" in (repo / f"{role}.prompt").read_text()
    else:
        assert "No changes to publish." in result.stdout
        assert not (repo / "resolved").exists()


def test_check_again_reuses_review_thread_and_detects_changes(repo, monkeypatch):
    setup_merge_request(repo)
    monkeypatch.setenv("SLOW", "claude-recheck")
    # Start on an explicit target, then stage a new change during the menu.
    picker = repo / "bin/prompt-select"
    picker.write_text(picker.read_text().replace('head -1 "$LOG/choices";', """
if [ "$(head -1 choices)" = recheck ]; then
    echo new-change > changed
    git add changed
fi
head -1 choices;"""))
    (repo / "choices").write_text("review\nsame:on\nfollowup\ncomments\nback\nrecheck\ncomments\nback\nquit\n")
    result = subprocess.run(["script", "-qec", shlex.quote(str(ROOT / "code-review"))+" full", "/dev/null"],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0 and "Updated report" in result.stdout, result.stdout
    menus = [line for line in (repo / "menus").read_text().splitlines() if "Next:" in line]
    assert all(line.endswith("recheck=Check again review=Repeat followup=Prompt quit=Quit") for line in menus)
    assert "comments=" not in menus[-3] and "comments=" in menus[-2]
    assert "approve=" in menus[-4] and "approve=" not in menus[-2]
    assert "auto=" in menus[-4] and "auto=" not in menus[-2]
    assert "--cycle comments|post-direct " in menus[-2]
    args = json.loads((repo / "codex.args").read_text())
    assert args[0] == "review-deep"
    for name in ("followup", "recheck", "reverify"):
        assert args == json.loads((repo / f"{name}.args").read_text())
    assert "claude-fable-5-2" in (repo / "claude-recheck.args").read_text()
    assert (repo / "claude.pid").read_text() == (repo / "claude-recheck.pid").read_text()
    assert "staged, unstaged and untracked" in (repo / "recheck.prompt").read_text()
    advice = (repo / "claude-recheck.prompt").read_text()
    assert "+new-change" in advice and "Verified report" in advice and "More context" in advice
    assert "Updated report" in (repo / "draft.prompt").read_text()
    assert (repo / "calls").read_text().splitlines().count("codex") == 2


def test_check_again_uses_clean_branch_and_survives_failed_repeat(repo):
    setup_merge_request(repo)
    # Ignore the fake CLIs' logs. The detected target is now the branch diff.
    (repo / ".gitignore").write_text("*\n")
    subprocess.run(["git", "switch", "-qc", "feature"], check=True)
    (repo / "review-deep.config.toml").write_text("invalid profile")
    (repo / "choices").write_text("review\nsame:on\nrecheck\nquit\n")
    result = subprocess.run(["script", "-qec", shlex.quote(str(ROOT / "code-review"))+" commit", "/dev/null"],
                            capture_output=True, text=True, timeout=12)
    assert "Review failed" in result.stdout and "Updated report" in result.stdout, result.stdout
    assert (repo / "recheck.args").read_text() == (repo / "codex.args").read_text()
    assert "against main from merge base" in (repo / "recheck.prompt").read_text()
    assert "claude-opus-5-5" in (repo / "claude-recheck.args").read_text()
    assert "approve=" in (repo / "menus").read_text().splitlines()[-1]


@pytest.fixture
def tracking_branch(linked_repo, monkeypatch):
    repo, base, head = linked_repo
    monkeypatch.chdir(repo)
    # A local upstream one commit ahead exercises a real pull without a network.
    (repo / "linked.txt").unlink()
    (repo / ".gitignore").write_text("*\n!local-change\n")
    subprocess.run(["git", "branch", "upstream", head], check=True)
    subprocess.run(["git", "switch", "-qc", "feature"], check=True)
    subprocess.run(["git", "branch", "--set-upstream-to=upstream"], check=True)
    stub(repo, "git-default", "echo main")
    stub(repo, "prompt-select", "head -1 choices; sed -i 1d choices")
    stub(repo, "glow", 'cat "${!#}"')
    for name in ("prompt", "prompt-no-yes", "clip"):
        stub(repo, name, "exit 1")
    return repo, base, head


def test_pull_for_explicit_repository_updates_only_isolate(tracking_branch):
    repo, base, _ = tracking_branch
    stub(repo, "prompt-select", 'head -1 "$LOG/choices"; sed -i 1d "$LOG/choices"')
    stub(repo, "prompt-yes-no", """
git remote get-url --push origin > "$LOG/push-url"
test ! -e .git/objects/info/alternates
""")
    (repo / "choices").write_text("recheck\nquit\n")
    command = shlex.join([str(ROOT / "code-review"), "--repo", str(repo)])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0 and "Updated report" in result.stdout, result.stdout
    assert (repo / "push-url").read_text().strip() == "file:///dev/null"
    assert "+only on the request" in (repo / "claude-recheck.prompt").read_text()
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == base
    assert not (repo / "linked.txt").exists()
    assert not Path((repo / "codex.cwd").read_text()).exists()


@pytest.mark.parametrize("interrupt", [False, True])
@pytest.mark.parametrize("answer", ["", "n", "interrupt"])
def test_interactive_isolate_cleanup(tracking_branch, tmp_path_factory, monkeypatch, interrupt, answer):
    pexpect = pytest.importorskip("pexpect")
    repo, base, _ = tracking_branch
    temp = tmp_path_factory.mktemp("review")
    monkeypatch.setenv("TMPDIR", str(temp))
    stub(repo, "prompt-select", "echo quit")
    (repo / "bin/prompt-yes-no").symlink_to(ROOT / "prompt-yes-no")
    if interrupt:
        stub(repo, "claude", 'echo "$PWD" > "$LOG/claude.cwd"; echo "Waiting for Ctrl-C" >&2; exec sleep 30')
    with pexpect.spawn(str(ROOT / "code-review"), [str(repo)], encoding="utf-8", timeout=8,
                       dimensions=(30, 80), env=dict(os.environ, NO_COLOR="1", TERM="xterm-256color")) as child:
        child.expect_exact(f"\033]2;{repo.name} @ feature • Isolating repository — code-review\a")
        if interrupt:
            child.expect_exact("Waiting for Ctrl-C")
            child.sendcontrol("c")
        else:
            child.expect_exact("Verified report")
        checkout = Path((repo / "claude.cwd").read_text().strip())
        child.expect_exact(f"Isolated worktree: {checkout}")
        child.expect_exact(f"\033]2;{repo.name} @ feature • Confirm worktree cleanup — code-review\a")
        child.expect_exact("Delete isolated worktree? [Y/n]:")
        assert checkout.is_relative_to(temp) and checkout.is_dir()
        if answer == "interrupt":
            child.sendcontrol("c")
        else:
            child.sendline(answer)
        child.expect(pexpect.EOF)
        assert child.before.endswith("\033[23;2t")
        if answer:
            assert f"Kept isolated worktree at {checkout}" in child.before
    assert child.exitstatus == (130 if interrupt else 0)
    assert checkout.exists() == bool(answer)
    if answer:
        assert subprocess.check_output(["git", "-C", checkout, "rev-parse", "HEAD"], text=True).strip() == base
        assert not list(temp.rglob("context.json")) and not list(temp.rglob("answer.md"))
    else:
        assert not list(temp.iterdir())
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == base


def test_cleanup_skips_in_place_and_print_reviews(tracking_branch):
    repo, _, _ = tracking_branch
    stub(repo, "prompt-select", "echo quit")
    stub(repo, "prompt-yes-no", 'touch "$LOG/asked"; exit 1')
    for args in [[], ["--print", str(repo)]]:
        command = shlex.join([str(ROOT / "code-review"), *args])
        result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
        assert result.returncode == 0 and "Verified report" in result.stdout, result.stdout
        assert not (repo / "asked").exists()
        checkout = Path((repo / "codex.cwd").read_text())
        assert checkout.exists() == (checkout == repo) == (not args)


@pytest.mark.parametrize("dirty", [False, True])
@pytest.mark.parametrize("during_prompt", [False, True])
def test_hangup_cleanup(tracking_branch, tmp_path_factory, monkeypatch, dirty, during_prompt):
    pexpect = pytest.importorskip("pexpect")
    repo, _, _ = tracking_branch
    monkeypatch.setenv("TMPDIR", str(tmp_path_factory.mktemp("review")))
    if during_prompt:
        stub(repo, "prompt-select", "echo quit")
        (repo / "bin/prompt-yes-no").symlink_to(ROOT / "prompt-yes-no")
    else:
        stub(repo, "prompt-select", 'echo "Menu open" >&2; read -r; echo quit')
        stub(repo, "prompt-yes-no", 'touch "$LOG/asked"; exit 1')
    with pexpect.spawn(str(ROOT / "code-review"), [str(repo)], encoding="utf-8", timeout=8) as child:
        child.expect_exact("Delete isolated worktree?" if during_prompt else "Menu open")
        checkout = Path((repo / "codex.cwd").read_text())
        if dirty:
            (checkout / "local-change").touch()
        if during_prompt:
            # pexpect owns a separate terminal and process group for this CLI.
            os.killpg(child.pid, signal.SIGHUP)
        else:
            child.kill(signal.SIGHUP)
            child.sendline()
        child.expect(pexpect.EOF)
    if not during_prompt:
        assert child.exitstatus == 129
    assert not (repo / "asked").exists()
    assert checkout.exists() == dirty


@pytest.mark.parametrize("helpers", [True, False])
def test_isolated_branch_keeps_host_and_remote_only_default(tracking_branch, monkeypatch, helpers):
    repo, base, _ = tracking_branch
    setup_merge_request(repo)
    if not helpers:
        monkeypatch.setenv("PATH", str(repo / "bin") + ":/usr/bin:/bin")
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", base], check=True)
    subprocess.run(["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"], check=True)
    subprocess.run(["git", "branch", "-m", "main", "old-main"], check=True)
    (repo / "choices").write_text("quit\n")
    command = shlex.join([str(ROOT / "code-review"), str(repo)])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0, result.stdout
    assert json.loads((repo / "codex.prompt").read_text())["branch"] == "origin/main"
    assert "Draft MR !1" in (repo / "start-menus").read_text()


@pytest.mark.parametrize("selection,outcome,expected", [
    ("nothing", "findings", None),
    ("comments", "findings", "draft"),
    ("post-direct", "findings", "posted"),
    ("approve-post", "findings", "posted"),
    ("post-direct", "clean", None),
    ("comments", "clean", None),
    ("approve-post", "clean", "approved"),
    ("approve-post", "incomplete", None),
    ("approve-post", "failed", None),
])
def test_after_review_actions(repo, monkeypatch, selection, outcome, expected):
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    data = snapshot()
    data["target"]["head_sha"] = data["refs"]["head_sha"] = head
    setup_merge_request(repo, data)
    monkeypatch.setenv("AFTER_REVIEW", selection)
    monkeypatch.setenv("OUTCOME", "clean" if outcome == "failed" else outcome)
    if outcome == "failed":
        monkeypatch.setenv("FAIL", "claude")
    (repo / "choices").write_text(("back\n" if expected == "draft" else "") + "quit\n")
    command = shlex.join([str(ROOT / "code-review"), "full"])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0, result.stdout
    start = (repo / "start-menus").read_text()
    assert "--default nothing" in start
    assert "--cycle comments|post-direct|approve-post" in start
    assert (repo / "draft.args").exists() == (expected in ("draft", "posted"))
    assert (repo / "posted").exists() == (expected == "posted")
    assert (repo / "approved").exists() == (expected == "approved")
    menu = (repo / "menus").read_text().splitlines()[-1]
    if expected == "approved":
        assert (repo / "approved").read_text() == head
        assert menu == "--prompt Next: --no-abort-message followup=Prompt quit=Quit"
    assert ("approve=" in menu) == (expected != "approved" and outcome in ("clean", "findings"))
    assert ("auto=" in menu) == ("approve=" in menu)
    assert ("copy=" in menu) == (expected is None)
    assert ("comments=" in menu) == ("post-direct=" in menu) == (outcome == "findings" and expected is None)


@pytest.mark.parametrize("case", ["self", "other", "approved"])
def test_github_approval_messages(repo, monkeypatch, case):
    setup_merge_request(repo)
    root = "https://github.example/team/repo"
    subprocess.run(["git", "remote", "set-url", "origin", root], check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    pr = dict(number=23, url=root + "/pull/23", headRefName="main", isCrossRepository=False,
              headRefOid=head, baseRefOid=head, state="OPEN")
    reason = "Review Can not approve your own pull request" if case == "self" else "Invalid commit"
    error = dict(message="Unprocessable Entity", errors=[reason], status="422")
    stub(repo, "gh", f"""
if [[ "$1 $2" == "pr list" ]]; then
    echo '{json.dumps([pr])}'
elif [[ "$1 $2" == "pr view" ]]; then
    echo '{json.dumps(pr)}'
elif [[ "$*" == *"event=APPROVE"* ]]; then
    if [[ "{case}" == approved ]]; then echo 42; exit 0; fi
    printf '%s' '{json.dumps(error)}'
    echo 'gh: Unprocessable Entity (HTTP 422)' >&2
    exit 1
else
    exit 1
fi""")
    monkeypatch.setenv("OUTCOME", "clean")
    (repo / "choices").write_text("approve\nquit\n")
    command = shlex.join([str(ROOT / "code-review"), "full"])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0, result.stdout
    assert ("Approved PR #23." in result.stdout) == (case == "approved")
    assert ("recheck=" in (repo / "menus").read_text().splitlines()[-1]) == (case != "approved")
    assert ("Approval skipped for PR #23. You can't approve your own pull request." in result.stdout) == (case == "self")
    for text in ("Unprocessable Entity", reason, "ERROR: Could not approve PR #23"):
        assert (text in result.stdout) == (case == "other")


@pytest.mark.parametrize("case", ["approved", "failed", "stale"])
def test_menu_after_manual_approval(repo, case):
    data = snapshot()
    if case != "stale":
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        data["target"]["head_sha"] = data["refs"]["head_sha"] = head
    setup_merge_request(repo, data)
    stub(repo, "prompt-yes-no", 'echo "$1" >> "$LOG/asked"; exit 1')
    if case == "failed":
        (repo / "fail-approval").touch()
    (repo / "choices").write_text("approve\nfollowup\nquit\n")
    command = shlex.join([str(ROOT / "code-review"), "full"])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0 and "More context" in result.stdout, result.stdout
    if case == "stale":
        assert (repo / "asked").read_text().splitlines() == ["Fetch the latest MR !1, fast-forward main and check again?"]
        assert not (repo / "recheck.args").exists()
    else:
        assert not (repo / "asked").exists()
    assert (repo / "approved").exists() == (case == "approved")
    _, after_approval, after_prompt = (repo / "menus").read_text().splitlines()
    if case == "approved":
        assert (repo / "approved").read_text() == head
        assert after_approval == after_prompt == "--prompt Next: --no-abort-message followup=Prompt quit=Quit"
    else:
        assert all("recheck=Check again review=Repeat" in menu for menu in (after_approval, after_prompt))


@pytest.mark.parametrize("selection", ["nothing", "approve-post"])
def test_stale_manual_approval_refreshes_request_and_offers_new_choice(remote_repo, monkeypatch, selection):
    repo, base, head, _ = remote_repo
    data = snapshot()
    data["target"]["head_sha"] = base
    data["refs"].update(head_sha=base, base_sha=base)
    setup_merge_request(repo, data)
    monkeypatch.setenv("UPDATED_HEAD", head)
    monkeypatch.setenv("OUTCOME", "clean")
    # Simulate a push while the first Next menu is open.
    stub(repo, "prompt-select", f"""
if [[ "$2" == "Next:" ]]; then touch "$LOG/watched"; fi
if [[ -f "$LOG/asked" ]]; then AFTER_REVIEW={selection}; fi
""" + PICKER)
    stub(repo, "prompt-yes-no", '[[ "$1" == "Delete isolated worktree?" ]] && exit 0; echo "$1" >> "$LOG/asked"')
    (repo / "choices").write_text("approve\nquit\n")
    command = shlex.join([str(ROOT / "code-review"), "--deep", URL])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0 and "Updated report" in result.stdout, result.stdout
    assert (repo / "asked").read_text().splitlines() == ["Fetch the latest MR !1 and check again?"]
    menus = (repo / "start-menus").read_text().splitlines()
    assert len(menus) == 2
    assert all("After review: --default nothing" in menu and "--cycle comments|post-direct|approve-post" in menu
               for menu in menus)
    assert (repo / "codex.args").read_text() == (repo / "recheck.args").read_text()
    assert (repo / "claude.pid").read_text() == (repo / "claude-recheck.pid").read_text()
    assert "+only on the request" in (repo / "claude-recheck.prompt").read_text()
    assert (repo / "linked.txt").read_text() == "unrelated local change\n"
    if selection == "approve-post":
        assert (repo / "approved").read_text() == head
    else:
        assert not (repo / "approved").exists()


def test_stale_automatic_approval_does_not_prompt(repo, monkeypatch):
    setup_merge_request(repo)
    monkeypatch.setenv("AFTER_REVIEW", "approve-post")
    monkeypatch.setenv("OUTCOME", "clean")
    stub(repo, "prompt-yes-no", 'touch "$LOG/asked"; exit 1')
    (repo / "choices").write_text("quit\n")
    command = shlex.join([str(ROOT / "code-review"), "full"])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0 and "Approval skipped" in result.stdout, result.stdout
    assert not (repo / "asked").exists() and not (repo / "approved").exists()


@pytest.mark.parametrize("dirty", [False, True])
def test_stale_manual_approval_on_local_branch(tracking_branch, dirty):
    repo, base, head = tracking_branch
    data = snapshot()
    data["target"]["head_sha"] = head
    data["refs"].update(head_sha=head, base_sha=base)
    setup_merge_request(repo, data)
    stub(repo, "git-default", "echo different-default")
    stub(repo, "prompt-yes-no", 'touch local-change' if dirty else "exit 0")
    (repo / "choices").write_text("approve\nquit\n")
    command = shlex.join([str(ROOT / "code-review"), "full"])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0 and "Approval skipped" in result.stdout, result.stdout
    assert not (repo / "approved").exists()
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == (base if dirty else head)
    if dirty:
        assert (repo / "local-change").exists() and not (repo / "recheck.args").exists()
    else:
        assert f"against {base} from merge base {base}" in (repo / "claude-recheck.prompt").read_text()


def sibling_commit(repo, base):
    return subprocess.check_output(["git", "-C", repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                                    "commit-tree", base + "^{tree}", "-p", base, "-m", "sibling"], text=True).strip()


@pytest.mark.parametrize("case", ["fast-forward", "diverged", "raced"])
def test_watch_local_branch_uses_request_base(tracking_branch, fast_watch, case):
    repo, base, head = tracking_branch
    if case == "diverged":
        local = sibling_commit(repo, base)
        subprocess.run(["git", "switch", "-qc", "local", local], check=True)
    data = snapshot()
    data["target"]["head_sha"] = head
    data["refs"].update(head_sha=head, base_sha=base)
    setup_merge_request(repo, data)
    # A racing fetch can return a different, also fast-forwardable, revision.
    fetched = sibling_commit(repo, base) if case == "raced" else head
    subprocess.run(["git", "update-ref", "refs/merge-requests/1/head", fetched], check=True)
    git = shlex.quote(shutil.which("git"))
    stub(repo, "git", f"""
if [[ "$1" == fetch ]]; then
    {git} rev-parse HEAD >> "$LOG/before-fetch"
    {git} -c "url.file://$LOG.insteadOf=https://gitlab.example/team/repo.git" "$@" || exit 1
    exec {git} update-ref refs/merge-requests/1/head {head}
fi
exec {git} "$@"
""")
    stub(repo, "git-default", "echo different-default")
    (repo / "choices").write_text("quit\n")
    command = shlex.join([str(ROOT / "code-review"), "--watch"])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    if case == "diverged":
        assert result.returncode == 1 and f"code-review --watch {URL}" in result.stdout, result.stdout
        assert subprocess.check_output(["git", "branch", "--show-current"], text=True).strip() == "local"
        assert subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == local
        assert not (repo / "calls").exists()
        return
    assert result.returncode == 0, result.stdout
    if case == "raced":
        assert "Request changed during fetch. Resuming watch." in result.stdout
        assert (repo / "before-fetch").read_text().splitlines() == [base, base]
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == head
    assert f"against {base} from merge base {base}" in (repo / "claude.prompt").read_text()


@pytest.mark.parametrize("choose_later", [False, True])
def test_start_watching(remote_repo, monkeypatch, fast_watch, choose_later):
    repo, base, head, _ = remote_repo
    data = snapshot()
    data["target"]["head_sha"] = base
    data["refs"].update(head_sha=base, base_sha=base)
    setup_merge_request(repo, data)
    if choose_later:
        stub(repo, "prompt-select", """
if [[ "$2" == "After watch and review:" ]]; then
    echo "$@" >> "$LOG/start-menus"
    exit 1
fi
""" + PICKER)
    monkeypatch.setenv("UPDATED_HEAD", head)
    monkeypatch.setenv("AFTER_REVIEW", "approve-post")
    monkeypatch.setenv("OUTCOME", "clean")
    monkeypatch.setenv("TERM", "xterm-256color")
    (repo / "choices").write_text("quit\n")
    command = shlex.join([str(ROOT / "code-review"), "--deep", "--watch", URL])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0, result.stdout
    output = result.stdout
    assert "\033]2;repo • MR !1 • Fetching request — code-review --deep --watch\a" in output
    for activity in ("Watching", "After watch and review", "Refreshing request",
                     "Deep reviewing", "Approving", "Next action", "Confirm worktree cleanup"):
        title = f"\033]2;repo @ topic/sub • MR !1 • {activity} — code-review --deep --watch\a"
        assert title in output, output
        output = output.split(title, 1)[1]
    assert output.endswith("\033[23;2t")
    assert "Watch Request head changed" in result.stdout or "[Watch] Request head changed" in result.stdout
    assert (repo / "start-menus").read_text().count("After ") == 1 + choose_later
    assert ("After review:" in (repo / "start-menus").read_text()) == choose_later
    assert "After watch and review:" in (repo / "start-menus").read_text()
    assert "--cycle comments|post-direct|approve-post" in (repo / "start-menus").read_text()
    assert json.loads((repo / "codex.args").read_text())[0] == "review-deep"
    assert "+only on the request" in (repo / "claude.prompt").read_text()
    assert (repo / "approved").read_text() == head


@pytest.mark.parametrize("initial,followup", [("findings", "clean"), ("clean", "findings")])
def test_followup_refreshes_draft_availability(repo, monkeypatch, initial, followup):
    setup_merge_request(repo)
    monkeypatch.setenv("OUTCOME", initial)
    monkeypatch.setenv("FOLLOWUP_OUTCOME", followup)
    (repo / "choices").write_text("followup\nquit\n")
    command = shlex.join([str(ROOT / "code-review"), "full"])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0, result.stdout
    menus = (repo / "menus").read_text().splitlines()
    assert ["comments=" in line for line in menus] == [initial == "findings", followup == "findings"]


def test_empty_verification_retains_manual_findings(repo, monkeypatch):
    setup_merge_request(repo)
    monkeypatch.setenv("EMPTY_VERIFICATION", "1")
    result = run("full")
    assert result.returncode == 2 and result.stdout == "Codex finding\n"
    monkeypatch.setenv("AFTER_REVIEW", "post-direct")
    (repo / "choices").write_text("quit\n")
    command = shlex.join([str(ROOT / "code-review"), "full"])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert "Codex finding" in result.stdout and "Incomplete review" in result.stdout
    assert "comments=" in (repo / "menus").read_text()
    assert not (repo / "draft.args").exists()


def test_incomplete_coverage_blocks_manual_approval(repo, monkeypatch):
    setup_merge_request(repo)
    monkeypatch.setenv("OUTCOME", "incomplete")
    (repo / "choices").write_text("approve\nquit\n")
    command = shlex.join([str(ROOT / "code-review"), "full"])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert "Incomplete review" in result.stdout and "Approval requires" in result.stdout
    assert not (repo / "approved").exists()


def test_watch_requires_terminal_and_request(repo):
    result = run("--watch", URL)
    assert result.returncode == 1 and "interactive terminal" in result.stderr
    command = shlex.join([str(ROOT / "code-review"), "--watch"])
    for name in ("prompt", "prompt-no-yes", "prompt-select", "clip"):
        stub(repo, name, "exit 1")
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 1 and "open PR or MR" in result.stdout
    assert not (repo / "calls").exists()


@pytest.mark.parametrize("case", ["ready", "rewritten", "rewound", "stopped", "dirty", "dirty-fetch", "failed-fetch"])
def test_watch_posted_request_and_recheck(remote_repo, monkeypatch, case, fast_watch):
    repo, base, head, _ = remote_repo
    before = sibling_commit(repo, base) if case == "rewritten" else base
    if case == "rewound":
        before, head = head, base
    subprocess.run(["git", "-C", repo, "update-ref", "refs/merge-requests/1/head", before], check=True)
    data = snapshot()
    data["target"]["head_sha"] = before
    data["refs"].update(head_sha=before, base_sha=base)
    setup_merge_request(repo, data)
    monkeypatch.setenv("UPDATED_HEAD", head)
    # Replace the remote request ref between posting and starting Watch.
    stub(repo, "prompt-select", """
if [[ -f "$LOG/posted" ]]; then
    git -C "$LOG" update-ref refs/merge-requests/1/head "$UPDATED_HEAD"
fi
""" + PICKER)
    if case == "stopped":
        monkeypatch.setenv("CLOSE_WATCH", "1")
    elif case == "dirty":
        monkeypatch.setenv("DIRTY_WATCH", "1")
    git = shlex.quote(shutil.which("git"))
    stub(repo, "git", f"""
if [[ "$1" == fetch && -f "$LOG/watched" ]]; then
    echo "$@" >> "$LOG/fetch"
    {"exit 1" if case == "failed-fetch" else ":"}
    {"touch local-change" if case == "dirty-fetch" else ":"}
fi
exec {git} "$@"
""")
    stub(repo, "prompt-yes-no", '[[ "$1" == "Delete isolated worktree?" ]] && exit 0; touch "$LOG/asked"; exit 1')
    (repo / "choices").write_text("post-direct\nwatch\nquit\n")
    command = shlex.join([str(ROOT / "code-review"), "--deep", URL])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0 and "Posted 1." in result.stdout, result.stdout
    menus = (repo / "menus").read_text().splitlines()
    reviewed = case in ("ready", "rewritten", "rewound")
    assert ["--cycle watch|recheck|approve" in line for line in menus] == [False, True, not reviewed], result.stdout
    assert (repo / "watched").read_text() == "projects/team%2Frepo/merge_requests/1"
    assert ("MR closed" if case == "stopped" else "Request head changed") in result.stdout
    assert not (repo / "asked").exists()
    assert (repo / "fetch").exists() == (case not in ("stopped", "dirty"))
    assert (repo / "recheck.args").exists() == reviewed
    if reviewed:
        assert "Updated report" in result.stdout
        assert "--no-tags origin refs/merge-requests/1/head" in (repo / "fetch").read_text()
        assert (repo / "recheck.args").read_text() == (repo / "codex.args").read_text()
        assert (repo / "claude.pid").read_text() == (repo / "claude-recheck.pid").read_text()
        assert ("+only on the request" in (repo / "claude-recheck.prompt").read_text()) == (case != "rewound")
        if case in ("rewritten", "rewound"):
            for role in ("update", "claude-update"):
                prompt = (repo / f"{role}.prompt").read_text()
                assert f"git diff {base}...{head}" in prompt and f"git diff {before} {head}" in prompt
                assert f"git log {before}..{head}" not in prompt
                assert watch.DISCUSSION in prompt
    assert (repo / "linked.txt").read_text() == "unrelated local change\n"
    assert not Path((repo / "codex.cwd").read_text()).exists()


@pytest.mark.parametrize("action", ["review\nsame:off", "recheck"])
@pytest.mark.parametrize("answer", ["", "n"])
def test_pull_before_review(tracking_branch, action, answer):
    pexpect = pytest.importorskip("pexpect")
    repo, base, head = tracking_branch
    (repo / "bin/prompt-yes-no").symlink_to(ROOT / "prompt-yes-no")
    (repo / "choices").write_text(action + "\nquit\n")
    with pexpect.spawn(str(ROOT / "code-review"), ["base", "main"], encoding="utf-8", timeout=10,
                       dimensions=(25, 100), env=dict(os.environ, NO_COLOR="1")) as child:
        child.expect_exact("Run git pull --ff-only on feature from upstream first? [Y/n]:")
        assert "Verified report" in child.before
        child.sendline(answer)
        child.expect(pexpect.EOF)
        assert ("Updated report" if action == "recheck" else "Verified report") in child.before
    expected = base if answer else head
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == expected
    prompt = repo / ("claude-recheck.prompt" if action == "recheck" else "claude.prompt")
    assert ("+only on the request" in prompt.read_text()) == (not answer)


@pytest.mark.parametrize("case", ["dirty-start", "dirty-now", "switch", "failed-pull", "changed-at-prompt"])
def test_pull_requires_same_clean_checkout(tracking_branch, case):
    repo, base, _ = tracking_branch
    (repo / "choices").write_text("recheck\nquit\n")
    if case == "dirty-start":
        (repo / "local-change").touch()
    during_menu = {"dirty-start": "unlink local-change", "dirty-now": "touch local-change",
                   "switch": "git switch -q -c other --track upstream"}.get(case, ":")
    stub(repo, "prompt-select", f'if [ "$(head -1 choices)" = recheck ]; then {during_menu}; fi\n'
         "head -1 choices; sed -i 1d choices")
    stub(repo, "prompt-yes-no", "touch asked\n" + ("touch local-change" if case == "changed-at-prompt" else ":"))
    if case == "failed-pull":
        git = shlex.quote(shutil.which("git"))
        stub(repo, "git", f'if [[ $1 == pull ]]; then exit 1; fi\nexec {git} "$@"')
    result = subprocess.run(["script", "-qec", shlex.join([str(ROOT / "code-review"), "full"]), "/dev/null"],
                            capture_output=True, text=True, timeout=12)
    assert result.returncode == 0, result.stdout
    cancelled = case in ("failed-pull", "changed-at-prompt")
    assert (repo / "asked").exists() == cancelled
    assert ("Updated report" in result.stdout) != cancelled
    if case != "switch":
        assert subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == base


def test_display_resolves_file_links_from_repository_root(repo):
    sub = repo / "sub"
    sub.mkdir()
    link = "[pick/input.go:86–88](pick/input.go#L86-L88)"
    remote = "[external](https://example.org/doc#L1)"
    original = f"{link}\n\n{remote}\n\n`{link}`"
    rendered = subprocess.check_output([LIB / "review-agents", repo, "display"], cwd=sub,
                                       input=original, text=True)
    assert rendered == original.replace("(pick/", f"({repo.as_uri()}/pick/", 1)


@pytest.fixture
def resume_request(remote_repo):
    repo, base, head, _ = remote_repo
    data = snapshot()
    data["target"]["head_sha"] = head
    data["refs"].update(head_sha=head, base_sha=base)
    setup_merge_request(repo, data)
    return repo, base, head


def test_resume_print_collects_remote_history_without_running_review(resume_request):
    repo, base, head = resume_request
    result = run("--deep", "--resume", URL)
    assert result.returncode == 0, result.stderr
    assert (repo / "calls").read_text().splitlines() == ["assess"]
    assert json.loads((repo / "assess.args").read_text())[0] == "review-deep"
    assert "Prior work" in result.stdout and "Check new edits" in result.stdout
    assert "1 resolved" in result.stdout and f"{URL}#note_14" in result.stdout
    assert "Approvals · other" in result.stdout and "last recorded review unknown" in result.stdout
    prompt = (repo / "assess.prompt").read_text()
    assert all(value in prompt for value in (base, head, "Already raised", "approved_at", "subject"))
    assert not (repo / "menus").exists()
    assert not Path((repo / "assess.cwd").read_text()).exists()
    assert (repo / "linked.txt").read_text() == "unrelated local change\n"


def test_resume_github_retains_empty_reviews_and_commit_evidence(linked_repo, monkeypatch):
    repo, base, head = linked_repo
    monkeypatch.chdir(repo)
    request = PullRequest("github", "github.example", "team/repo", "2", "https://github.example/team/repo/pull/2")
    metadata = dict(base=dict(sha=base), title="A pull request", body="Prior context")
    review = dict(id=45, user=dict(login="reviewer"), body="", state="APPROVED",
                  commit_id=head, submitted_at="2026-02-01T04:00:00Z")
    note = dict(id=10, thread=10, body="Check this", resolved=False, user=dict(login="reader"),
                original_commit_id=base, created_at="2026-02-02T03:00:00Z")
    with patch.object(request, "open_request", return_value=(metadata, head)), \
            patch.object(request, "discussions", return_value=[note]), \
            patch.object(request, "pages", return_value=[review]), patch.object(request, "api", return_value=[]), \
            patch.object(assessment, "git", side_effect=[head, f"{head}\x002026-02-01\x00request", "0"]):
        facts = assessment.collect(request, base)
    assert facts["commits_since_review"] == 0
    assert facts["snapshot"]["reviews"][0]["author"] == "reviewer"
    assert facts["snapshot"]["existing_comments"][0]["created_at"] == note["created_at"]
    assert facts["snapshot"]["existing_comments"][0]["original_commit_id"] == base
    item = dict(root="10", status="apparently fixed", reason="Changed by the author")
    result = dict(head_sha=head, summary="Prior work", review_focus="Check new edits", threads=[item])
    report = assessment.render(request, facts, result)
    assert "#discussion_r10" in report and "Recorded approvals · reviewer" in report
    for changes in (dict(head_sha=base), dict(threads=[]), dict(threads=[item, item]),
                    dict(threads=[dict(item, root="99")]), dict(threads=[dict(item, status="resolved")])):
        with pytest.raises(ValueError):
            assessment.render(request, facts, dict(result, **changes))


@pytest.mark.parametrize("args", [("--watch", URL), ("uncommitted",), ("https://example.com/team/repo/tree/main",)])
def test_resume_rejects_conflicting_targets(repo, args):
    result = run("--resume", *args)
    assert result.returncode == 1 and "--resume" in result.stderr
    assert not (repo / "calls").exists()


def resume_interactively(repo, *actions):
    (repo / "choices").write_text("\n".join(actions) + "\n")
    command = shlex.join([str(ROOT / "code-review"), "--resume", URL])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout
    assert not any((repo / name).exists() for name in ("approved", "posted", "resolved"))
    return result.stdout


def test_resume_prompt_then_quit_stays_read_only(resume_request):
    repo, _, _ = resume_request
    output = resume_interactively(repo, "followup", "quit")
    assert "Assessment answer" in output
    assert (repo / "calls").read_text().splitlines() == ["assess", "assess-prompt"]
    assert not (repo / "start-menus").exists()
    menu = (repo / "menus").read_text().splitlines()[0]
    assert "review-watch=Review and watch review=Review only watch=Watch only followup=Prompt quit=Quit" in menu
    assert "approve" not in menu
    prompt = (repo / "assess-prompt.prompt").read_text()
    assert "Prior work" in prompt and "Already raised" in prompt and "Shorten" in prompt


def test_resume_review_only_refreshes_stale_assessment(resume_request, monkeypatch):
    repo, _, _ = resume_request
    monkeypatch.setenv("EDIT_DURING_ASSESSMENT", "1")
    output = resume_interactively(repo, "review", "review", "quit")
    assert "Refreshing assessment" in output and "Verified report" in output
    assert (repo / "calls").read_text().splitlines().count("assess") == 2
    assert "After review:" in (repo / "start-menus").read_text()
    for role in ("codex", "claude"):
        prompt = (repo / f"{role}.prompt").read_text()
        assert "Updated during assessment" in prompt and "Check new edits" in prompt
    assert "[Watch]" not in output


def test_resume_watch_only_starts_with_existing_threads(resume_request, fast_watch):
    repo, _, _ = resume_request
    output = resume_interactively(repo, "watch", "quit")
    assert output.index("Watching MR") < output.index("Verified report")
    assert "After watch and review:" in (repo / "start-menus").read_text()
    assert "Prior work" in (repo / "codex.prompt").read_text()


def test_resume_review_then_watch_includes_replies_during_review(resume_request, fast_watch, monkeypatch):
    repo, _, _ = resume_request
    monkeypatch.setenv("RESUME_REPLY", "1")
    output = resume_interactively(repo, "review-watch", "quit")
    assert output.index("Verified report") < output.index("Watching MR") < output.index("Updated report")
    assert "Reply during review" in (repo / "update.prompt").read_text()
    assert "Prior work" in (repo / "claude-update.prompt").read_text()
    assert (repo / "recheck.args").read_text() == (repo / "codex.args").read_text()


def test_resume_full_review_does_not_immediately_repeat():
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    threads = {"10": dict(id="d10", notes=[10], resolved=True)}
    state = dict(watch.initial_state(request, HEAD, None), threads=threads, reviewed=True)
    clock = Clock()

    def poll():
        return (HEAD if clock.now < 90 else "b"*40), threads

    with patch.object(request, "poll", side_effect=poll):
        batch = watch.wait_for_activity(request, state, print, clock)
    assert batch["head"] != HEAD and clock.now == 150


def test_resume_on_current_branch_uses_clean_isolated_request(linked_repo, monkeypatch):
    repo, base, head = linked_repo
    monkeypatch.chdir(repo)
    data = snapshot()
    data["target"]["head_sha"] = head
    data["refs"].update(head_sha=head, base_sha=base)
    setup_merge_request(repo, data)
    result = run("--resume")
    assert result.returncode == 0, result.stderr
    assert "Prior work" in result.stdout
    assert (repo / "assess.cwd").read_text() != str(repo)
    assert (repo / "linked.txt").read_text() == "unrelated local change\n"


def test_resume_only_resolves_threads_started_by_current_user(tmp_path):
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    data = snapshot()
    data["existing_comments"] = [dict(id=i, thread=i, discussion_id=f"d{i}", author_id=i,
                                     body="Review", resolved=False) for i in [1, 2]]
    threads = request.threads(data["existing_comments"])
    state = dict(watch.initial_state(request, HEAD, None), resumed=True, threads=threads)
    batch = dict(head=HEAD, before=HEAD, threads=threads, answered=[], changes={"2": {}}, complete=False)
    watch.save(tmp_path / "watch-state.json", state)
    watch.save(tmp_path / "watch-batch.json", batch)

    def review(prompt):
        assert '"resolvable": ["1"]' in prompt
        return dict(head_sha=HEAD, complete=True, actions=[dict(action="resolve", root="2", evidence="Fixed")])

    with patch.object(watch, "check_checkout"), patch.object(request, "snapshot", return_value=data), \
            patch.object(request, "api", return_value={"id": 1}), patch.object(request, "resolve") as resolve:
        with pytest.raises(ValueError, match="another reviewer"):
            watch.process_update(tmp_path, request, review, print)
        resolve.assert_not_called()


def run_auto(repo, *options, status=0):
    (repo / "choices").write_text("quit\n")
    command = shlex.join([str(ROOT / "code-review"), "--auto", *options, URL])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=25)
    assert result.returncode == status, result.stdout
    assert not (repo / "menus").exists() and not (repo / "start-menus").exists()
    return result.stdout


def test_auto_retries_gitlab_reads_without_reposting(resume_request, fast_watch, monkeypatch):
    repo, _, _ = resume_request
    finding = dict(suggestion(), action="new_comment", root=None, evidence="Empty list")
    monkeypatch.setenv("UPDATE_ACTIONS", json.dumps([finding]))
    monkeypatch.setenv("COMMIT_ONLY", "1")
    stub(repo, "prompt-yes-no", "exit 1")
    (repo / "bin/glab").rename(repo / "bin/glab-ok")
    stub(repo, "glab", r'''
        echo "$*" >> "$LOG/requests"
        case "$*" in
            "mr view "*) step=view ;;
            */approvals) step=approvals ;;
            *" user") step=user ;;
            */diffs\?*) if test -f "$LOG/posted"; then step=diffs; fi ;;
        esac
        if [[ -n "$step" && ! -f "$LOG/failed-$step" ]]; then
            touch "$LOG/failed-$step"
            echo 'Get "https://gitlab.example/api/v4/...": dial tcp 192.0.2.1:443: i/o timeout' >&2
            echo 'partial response'
            exit 1
        fi
        exec glab-ok "$@"
    ''')
    output = run_auto(repo, "--rounds", "1")
    assert output.count("Retrying") == 4 and "Review failed" not in output
    assert output.rindex("Retrying") > output.index("Posted ")
    requests = (repo / "requests").read_text().splitlines()
    assert sum("--method POST" in cmd for cmd in requests) == 1
    # A diff timeout invalidates the previously fetched head and discussions.
    assert requests[-3].endswith("merge_requests/1")
    assert "/discussions?" in requests[-2] and "/diffs?" in requests[-1]
    assert (repo / "calls").read_text().splitlines().count("auto-act") == 1


@pytest.mark.parametrize("args", [("--rounds", "0"), ("--rounds=-1",), ("--rounds", "x"),
                                  ("--rounds",), ("--auto", "--print")])
def test_invalid_auto_options(repo, args):
    result = run(*args)
    assert result.returncode == 1 and ("--rounds" in result.stderr or "interactive terminal" in result.stderr)
    assert not (repo / "calls").exists()


@pytest.mark.parametrize("outcome", ["clean", "findings", "incomplete"])
def test_auto_single_round(resume_request, monkeypatch, outcome):
    repo, _, head = resume_request
    monkeypatch.setenv("OUTCOME", outcome)
    if outcome == "findings":
        finding = dict(suggestion(), action="new_comment", root=None, evidence="Empty list")
        monkeypatch.setenv("UPDATE_ACTIONS", json.dumps([finding]))
        monkeypatch.setenv("COMMIT_ONLY", "1")
    stub(repo, "prompt-yes-no", 'echo "$1" >> "$LOG/questions"; exit 1')
    output = run_auto(repo, "--deep", "--rounds", "1", status=2 if outcome == "incomplete" else 0)
    plain = re.sub(r"\033\[[0-9;]*m", "", output)
    assert "Review assessment" in output and re.search(r"Auto\s+round 1 of 1", plain)
    assert not re.search(r"Auto\s+Auto round", plain)
    assert (repo / "tiers").read_text().splitlines() == ["review"]
    assert all("Prior work" in (repo / f"{name}.prompt").read_text() for name in ("codex", "claude"))
    assert (repo / "approved").exists() == (outcome == "clean")
    assert (repo / "posted").exists() == (outcome == "findings")
    assert not Path((repo / "codex.cwd").read_text()).exists()
    if outcome == "clean":
        assert (repo / "approved").read_text() == head
    if outcome == "findings":
        assert "planning actions" in output and "Codex actions" not in output
        assert "Posted " in output
        assert "Approval skipped" in output and "review has findings" in output
        assert (repo / "questions").read_text().splitlines() == ["Continue Auto for another 1 round?"]
    else:
        assert not (repo / "questions").exists()


@pytest.mark.parametrize("renew", [False, True])
def test_auto_rounds_and_replies_during_review(resume_request, fast_watch, monkeypatch, renew):
    repo, _, _ = resume_request
    monkeypatch.setenv("OUTCOME", "clean")
    monkeypatch.setenv("AUTO_REPLIES", "50")
    options = ["--rounds=2"] if renew else []
    stub(repo, "prompt-yes-no", 'echo "$1" >> "$LOG/questions"\n' +
         ('[[ $(wc -l < "$LOG/questions") == 1 ]]' if renew else "exit 1"))
    output = run_auto(repo, "--deep", *options)
    tiers = (repo / "tiers").read_text().splitlines()
    assert tiers == (["review-deep", "review"] * 2 if renew else ["review-deep"] * 4 + ["review"])
    assert (repo / "questions").read_text().splitlines() == (
        ["Continue Auto for another 2 rounds?"] * 2 if renew else ["Continue Auto for another 5 rounds?"])
    assert "Request changed during review" in output and "Review update 0" in (repo / "claude.prompt").read_text()
    assert (repo / "calls").read_text().splitlines().count("assess") == 1
    assert not any((repo / name).exists() for name in ("auto-act.args", "approved", "posted", "resolved"))


@pytest.mark.parametrize("answer, rounds", [("2\r", 2), ("\r", 5), ("", 5)])
def test_select_auto_during_review(resume_request, answer, rounds):
    pexpect = pytest.importorskip("pexpect")
    repo, _, head = resume_request
    (repo / "bin/prompt-select").unlink()
    (repo / "bin/prompt-select").symlink_to(ROOT / "prompt-select")
    env = dict(os.environ, NO_COLOR="1", TERM="xterm-256color",
               PROGRESS_DURING="codex", PROGRESS_COMMAND="Waiting", OUTCOME="clean")
    with pexpect.spawn(str(ROOT / "code-review"), [URL], env=env, encoding="utf-8", timeout=10,
                       dimensions=(30, 120)) as child:
        child.expect_exact("❯ 2  Nothing")
        child.send("1\t\t\t\r")
        child.expect_exact("❯ 1  Auto MR !1")
        child.expect_exact("Auto rounds: 5")
        child.expect_exact("\r\033[14C")
        assert "▏" not in child.before
        if not answer:
            child.setwinsize(20, 50)
            child.expect_exact("Auto rounds: 5")
            child.expect_exact("+ Codex · Waiting")
            child.expect_exact("\r\033[14C")
        if answer:
            child.send(answer)
            child.expect_exact(f"Auto MR !1 (post, watch and approve) ({rounds})")
        (repo / "finish").touch()
        child.expect_exact(f"Auto round 1 of {rounds} (current review)")
        child.expect_exact("Approved MR !1.")
        child.expect(pexpect.EOF)
    assert child.exitstatus == 0
    assert (repo / "approved").read_text() == head
    assert (repo / "tiers").read_text().splitlines() == ["review"]


def test_select_auto_after_clean_review(resume_request):
    pexpect = pytest.importorskip("pexpect")
    repo, _, head = resume_request
    (repo / "bin/prompt-select").unlink()
    (repo / "bin/prompt-select").symlink_to(ROOT / "prompt-select")
    env = dict(os.environ, NO_COLOR="1", OUTCOME="clean")
    with pexpect.spawn(str(ROOT / "code-review"), ["--rounds", "12", URL], env=env,
                       encoding="utf-8", timeout=10, dimensions=(30, 120)) as child:
        child.expect_exact("Verified report")
        child.expect_exact("Next:")
        child.send("j\t\r")
        child.expect_exact("❯ 2  Auto MR !1 (post, watch and approve)")
        child.expect_exact("Auto rounds: 12\r\033[15C")
        child.send("\033")
        child.expect_exact("Next:")
        assert not (repo / "auto-act.args").exists()
        child.send("\r")
        child.expect_exact("Auto rounds: 12")
        child.send("\033[D\177\r")
        child.expect_exact("Auto round 1 of 2 (current review)")
        child.expect_exact("Approved MR !1.")
        child.expect(pexpect.EOF)
    assert child.exitstatus == 0
    assert (repo / "approved").read_text() == head
    assert (repo / "tiers").read_text().splitlines() == ["review"]


@pytest.mark.parametrize("from_menu", [False, True])
def test_auto_posts_watches_resolves_and_approves(resume_request, monkeypatch, fast_watch, from_menu):
    repo, _, head = resume_request
    monkeypatch.setenv("AUTO_FIX", "1")
    monkeypatch.setenv("COMMIT_ONLY", "1")
    finding = dict(suggestion(), action="new_comment", root=None, evidence="Empty list")
    monkeypatch.setenv("UPDATE_ACTIONS", json.dumps([finding]))
    if from_menu:
        pexpect = pytest.importorskip("pexpect")
        (repo / "bin/prompt-select").unlink()
        (repo / "bin/prompt-select").symlink_to(ROOT / "prompt-select")
        (repo / "choices").write_text("quit\n")
        with pexpect.spawn(str(ROOT / "code-review"), ["--deep", URL], env=dict(os.environ, NO_COLOR="1"),
                           encoding="utf-8", timeout=15, dimensions=(30, 120)) as child:
            child.expect_exact("Verified report")
            child.expect_exact("Next:")
            child.send("j\t\t\t\r")
            child.expect_exact("❯ 2  Auto MR !1 (post, watch and approve)")
            child.expect_exact("Auto rounds: 5")
            child.send("\1772\r")
            child.expect_exact("Auto round 1 of 2 (current review)")
            child.expect(pexpect.EOF)
            output = child.before
        assert child.exitstatus == 0
    else:
        output = run_auto(repo, "--rounds", "2", "--deep")
    assert output.index("Posted ") < output.index("Watching MR") < output.index("Resolved thread 42")
    assert "Approved MR !1." in output and (repo / "approved").read_text() == head
    assert (repo / "tiers").read_text().splitlines() == ["review-deep", "review"]
    assert (repo / "claude-models").read_text().splitlines() == ["claude-fable-5-2", "claude-opus-5-5"]
    assert (repo / "calls").read_text().splitlines().count("auto-act") == 2
    assert all("Fixed" in (repo / f"{name}.prompt").read_text() for name in ("codex", "claude"))


@pytest.mark.parametrize("corrected", [True, False])
def test_auto_conflicting_comments(resume_request, fast_watch, monkeypatch, corrected):
    repo, _, _ = resume_request
    rounds = 1 if corrected else 2
    finding = dict(suggestion(), action="new_comment", root=None, evidence="Empty list")
    other = dict(finding, prose="Andere Ursache.", evidence="Another defect")
    monkeypatch.setenv("UPDATE_ACTIONS", json.dumps([finding, other]))
    if corrected:
        monkeypatch.setenv("CORRECTED_ACTIONS", json.dumps([dict(finding, prose="Beide Ursachen.")]))
    stub(repo, "prompt-yes-no", 'echo "$1" >> "$LOG/questions"; exit 1')
    output = run_auto(repo, "--rounds", str(rounds))
    assert "Conflicting review actions" in output and "Review failed" not in output
    assert "file.py" in (repo / "correct-actions.prompt").read_text()
    assert (repo / "correct-actions.args").read_text() == (repo / "auto-act.args").read_text()
    calls = (repo / "calls").read_text().splitlines()
    assert calls.count("codex") == calls.count("auto-act") == calls.count("correct-actions") == rounds
    assert (repo / "questions").read_text().splitlines() == [
        "Continue Auto for another 1 round?" if corrected else "Continue Auto for another 2 rounds?"]
    assert not (repo / "approved").exists()
    if corrected:
        assert output.count("Posted ") == 1
        assert json.loads((repo / "posted").read_text())["body"].startswith("Beide Ursachen.")
    else:
        assert "Watching MR" in output
        assert not (repo / "posted").exists()


@pytest.mark.parametrize("case", ["resolve", "stale", "incomplete", "write_failure"])
def test_auto_conflicting_thread_actions(tmp_path, case):
    request = PullRequest("github", "github.com", "team/repo", "1", URL)
    thread = dict(id=10, thread=10, discussion_id="discussion10", resolved=False, body="Issue")
    data = dict(snapshot(), existing_comments=[thread])
    latest = dict(data, existing_comments=[dict(thread, body="Edited")]) if case == "stale" else data
    resolved = dict(data, existing_comments=[dict(thread, resolved=True)])
    watch.save(tmp_path / "context.json", dict(outcome="clean"))
    fix = dict(action="resolve", root="10", evidence="Verified fix")
    reply = dict(action="reply", root="10", evidence="Incomplete", prose="Problem bleibt.")
    prompts = []

    def decide(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            return dict(head_sha=HEAD, complete=True, actions=[fix, reply])
        assert "thread 10" in prompt
        return dict(head_sha=HEAD, complete=case != "incomplete", actions=[fix, dict(fix)])

    with patch.object(watch, "check_checkout"), patch.object(request, "own_threads", return_value=["10"]), \
            patch.object(request, "snapshot", side_effect=[data, latest, resolved]), \
            patch.object(request, "resolve") as resolve, patch.object(request, "reply") as send:
        if case == "write_failure":
            resolve.side_effect = TimeoutError()
            with pytest.raises(TimeoutError):
                watch.auto_act(tmp_path, request, HEAD, "full", decide, print)
        elif case == "incomplete":
            with pytest.raises(ValueError, match="Incomplete"):
                watch.auto_act(tmp_path, request, HEAD, "full", decide, print)
        else:
            assert watch.auto_act(tmp_path, request, HEAD, "full", decide, print) == (case == "resolve")
        send.assert_not_called()
        assert resolve.call_count == int(case in ("resolve", "write_failure"))
        assert len(prompts) == 2


@pytest.mark.parametrize("case", ["empty", "no_action", "unanswered", "uncertain", "findings", "reply"])
def test_auto_rechecks_followup_on_resolved_thread(tmp_path, case):
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    root = dict(id=10, thread=10, discussion_id="discussion10", resolved=True, body="Issue")
    other = dict(root, id=20, thread=20, discussion_id="discussion20")
    notes = [root, dict(root, id=11, body="Incomplete fix"), other]
    state = dict(watch.initial_state(request, "b"*40, None), threads=request.threads(notes),
                 followups={"10": 11}, reviewed=True)
    # A reply on a different resolved thread must not clear this follow-up.
    notes.append(dict(other if case == "unanswered" else root, id=21, body="Fixed now"))
    data = dict(snapshot(), existing_comments=notes)
    with patch.object(request, "poll", return_value=(HEAD, request.threads(notes))):
        batch = watch.wait_for_activity(request, state, print, Clock())
    assert batch["followups"] == {"10": 11}
    path = tmp_path / "watch-state.json"
    watch.save(path, state)
    watch.save(tmp_path / "watch-batch.json", batch)
    watch.save(tmp_path / "context.json", dict(codex_review="Previous finding"))
    actions = []
    if case in ("no_action", "uncertain"):
        actions.append(dict(action=case, root="10"))
    if case == "reply":
        actions.append(dict(action="reply", root="10", evidence="Missing check", prose="Problem bleibt."))
    plan = dict(head_sha=HEAD, complete=True, actions=actions)
    latest = dict(data, existing_comments=notes + [dict(root, id=22, body="Problem bleibt.")])
    messages = []
    with patch.object(watch, "check_checkout"), patch.object(request, "own_threads", return_value=["10"]), \
            patch.object(request, "snapshot", side_effect=[data, data, data, latest]), \
            patch.object(request, "resolve") as resolve, patch.object(request, "reply", return_value=22):
        watch.process_update(tmp_path, request, None, messages.append)
        (tmp_path / "watch-full.json").replace(tmp_path / "reviewed-request.json")
        watch.save(tmp_path / "context.json", dict(outcome="findings" if case == "findings" else "clean"))
        ready = watch.auto_act(tmp_path, request, HEAD, "full", lambda _: plan, messages.append)
        resolve.assert_not_called()
    assert ready == (case in ("empty", "no_action"))
    saved = json.loads(path.read_text())
    assert saved["followups"] == ({} if ready else {"10": 22 if case == "reply" else 11})
    if ready:
        assert "No changes to publish." in messages
    else:
        assert any("Approval skipped" in m and "10" in m for m in messages)


@pytest.mark.parametrize("case", ["open", "uncertain", "other", "stale", "failure"])
def test_auto_approval_blockers(tmp_path, case):
    request = PullRequest("gitlab", "example", "team/repo", "1", URL)
    data = snapshot()
    data["existing_comments"] = [dict(id=10, thread=10, discussion_id="discussion10",
                                      resolved=case != "open" and case != "other", body="Issue")]
    actions = []
    if case == "other":
        actions = [dict(action="resolve", root="10", evidence="Fixed")]
    elif case == "uncertain":
        actions = [dict(action="uncertain", root="10")]
    watch.save(tmp_path / "context.json", dict(outcome="clean"))
    plan = dict(head_sha=HEAD, complete=case != "failure", actions=actions)
    latest = dict(data, existing_comments=[]) if case == "stale" else data
    with patch.object(watch, "check_checkout"), patch.object(request, "snapshot", side_effect=[data, latest]), \
            patch.object(request, "own_threads", return_value=[]), patch.object(request, "resolve") as resolve:
        if case in ("other", "failure"):
            with pytest.raises(ValueError, match="another reviewer|Incomplete"):
                watch.auto_act(tmp_path, request, HEAD, "full", lambda _: plan, print)
        else:
            messages = []
            assert not watch.auto_act(tmp_path, request, HEAD, "full", lambda _: plan, messages.append)
            if case == "open":
                assert "open threads (10)" in messages[-1]
            if case == "uncertain":
                assert "uncertain" in messages[-1]
        resolve.assert_not_called()

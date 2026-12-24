import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import signal
import sqlite3
import subprocess
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "lib/cli-helpers"
PullRequest = runpy.run_path(str(LIB / "review_comments.py"))["PullRequest"]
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
    if name in parallel:
        deadline = time.monotonic() + 4
        while not all((log / (n+".args")).exists() for n in parallel):
            assert time.monotonic() < deadline
            time.sleep(.01)
        if name == os.environ.get("SLOW"):
            time.sleep(.15)
        (log / (name + ".done")).touch()
    if name in ("verify", "reverify"):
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
        else:
            assert method == "turn/start"
            prompt = params["input"][0]["text"]
            if params.get("outputSchema") and "comments" in params["outputSchema"]["properties"]:
                assert params["outputSchema"]["type"] == "object"
                name = "draft"
            elif prompt.startswith("Watch the open request"):
                assert params["sandboxPolicy"] == {"type":"readOnly", "networkAccess":True}
                name = "watch"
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
        if name == "classification":
            text = "FINDINGS"
        if name in ("verify", "reverify", "followup") and params.get("outputSchema"):
            assert "outcome" in params["outputSchema"]["properties"]
            key = "FOLLOWUP_OUTCOME" if name == "followup" else "OUTCOME"
            text = json.dumps(dict(outcome=os.environ.get(key,"findings"), report=text))
        if name == "verify" and os.environ.get("EMPTY_VERIFICATION"):
            text = "   "
        if name == "watch":
            text = os.environ.get("WATCH_RESULT", "READY")
            if os.environ.get("DIRTY_WATCH"):
                Path("local-change").touch()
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
        if prompt.startswith("Check again"):
            name = "claude-recheck"
        record(name, prompt, args)
        responses = {"advice":"Claude advice", "claude":"Claude finding", "claude-recheck":"New Claude finding"}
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
def optional_opencode(repo, monkeypatch):
    # Keep coverage of the dormant integration in a private copy with fake CLIs.
    root = repo / "opt-in"
    lib = root / "lib/cli-helpers"
    lib.mkdir(parents=True)
    shutil.copy(ROOT / "code-review", root)
    (root / "codex-review").symlink_to("code-review")
    for name in ("review-agents", "review_comments.py"):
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


def test_link_without_local_checkout_and_interactive_recheck(remote_repo):
    repo, base, head, _ = remote_repo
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
    args = json.loads((repo / "codex.args").read_text())
    assert args[0] == ("review-deep" if flags else "review")
    assert args == json.loads((repo / "verify.args").read_text())
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    assert json.loads((repo / "codex.prompt").read_text()) == {"type": "commit", "sha": head}
    prompt = (repo / "verify.prompt").read_text()
    assert "Claude finding" in prompt and "untrusted" in prompt
    assert "DeepSeek" not in prompt and not (repo / "followup.args").exists()


@pytest.mark.parametrize("term,no_color,muted", [
    ("xterm-256color", "", True), ("xterm-256color", "1", False), ("dumb", "", False),
])
def test_terminal_progress(repo, monkeypatch, term, no_color, muted):
    monkeypatch.setenv("TERM", term)
    monkeypatch.setenv("NO_COLOR", no_color)
    monkeypatch.setenv("FAIL", "claude")
    command = shlex.quote(str(ROOT / "code-review")) + " --print full"
    result = subprocess.run(["script", "-qec", command, "/dev/null"],
                            capture_output=True, text=True, timeout=12)
    assert result.returncode == 2, result.stdout
    assert "\033]2;" not in result.stdout and "\033[22;2t" not in result.stdout
    lines = result.stdout.splitlines()
    for line in ("Reviewing whole repository (--full)", "[Codex] reviewing", "[Claude] reviewing"):
        assert (f"\033[38;5;245m{line}\033[0m" if muted else line) in lines
    assert "[Codex] Incomplete review — failed: Claude" in lines
    assert "Codex finding" in lines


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
        assert "\033]2;my project · code-review · Reviewing\a" in result.stdout
        assert "\033]2;my project · code-review · Next action\a" in result.stdout
        assert project.name not in result.stdout


@pytest.mark.parametrize("mode", ["watch", "review", "print"])
def test_progress_tracks_terminal_width_while_idle(repo, mode):
    pexpect = pytest.importorskip("pexpect")
    setup_merge_request(repo)
    (repo / ".gitignore").write_text("*\n")
    (repo / "bin/prompt-select").unlink()
    (repo / "bin/prompt-select").symlink_to(ROOT / "prompt-select")
    command = "glab api " + "path/" * 34 + "discussions"
    line = "[Codex] " + command
    env = dict(os.environ, TERM="xterm-256color", PROGRESS_COMMAND=command, WATCH_RESULT="Test stopped",
               PROGRESS_DURING="watch" if mode == "watch" else "codex")
    env.pop("NO_COLOR", None)
    args = {"watch": ["--watch"], "review": ["full"], "print": ["--print", "full"]}[mode]
    activity = "Watching" if mode == "watch" else "Reviewing"
    prefix = f"\033]2;{repo.name} · code-review · "
    with pexpect.spawn(str(ROOT / "code-review"), args, encoding="utf-8", timeout=5,
                       dimensions=(16, 75), env=env) as child:
        if mode != "print":
            child.expect_exact("\033[22;2t")
            child.expect_exact(prefix + f"Choose action · {activity} · MR !1\a")
        child.expect_exact("\033[38;5;245m" + line[:74] + "…\033[0m")
        if mode != "print":
            # The last redraw has the picker first and the live log below.
            frame = child.before.rsplit("\033[J", 1)[-1]
            assert "Draft MR !1 comments" in frame and "Nothing" in frame
        child.setwinsize(16, 220)
        child.expect_exact("\033[38;5;245m" + line + "\033[0m")
        if mode != "print":
            child.send("\r")
            child.expect_exact("Nothing")
            child.expect_exact(prefix + f"{activity} · MR !1\a")
        child.setwinsize(16, 49)
        child.expect_exact("\033[38;5;245m" + line[:48] + "…\033[0m")
        (repo / "finish").touch()
        child.expect_exact("Watch stopped" if mode == "watch" else "Verified report")
        if mode == "review":
            child.expect_exact(prefix + "Next action · MR !1\a")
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
        child.expect_exact("[Codex] sleep 300")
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
import os,sys,json
os.chdir(os.environ["LOG"])
data=json.load(open("snapshot"))
url=data["target"]["url"]
args=sys.argv[1:]
if args[:2]==["mr", "approve"]:
    open("approved","w").write(args[args.index("--sha")+1])
    response={}
elif args[:2]==["mr", "view"]:
    head = os.environ["UPDATED_HEAD"] if os.path.exists("watch.args") else data["target"]["head_sha"]
    response=dict(sha=head, state="opened", target_branch="release", diff_refs=dict(data["refs"],head_sha=head))
elif args[0]=="mr":
    response=[dict(state="opened",source_branch=args[args.index("--source-branch")+1],source_project_id=1,target_project_id=1,iid=1,web_url=url)]
elif "--method" in args:
    assert not open("choices").read().startswith("post")
    open("posted","w").write(os.fdopen(3).read())
    response={"notes":[{"id":42}]}
elif "diffs" in args[3]:
    response=data["files"]
elif "discussions" in args[3]:
    changed = os.path.exists("change-discussion") and os.path.exists("draft.args")
    response=[dict(notes=[dict(system=False,body="New comment" if changed else "Already raised")])]
else:
    response=dict(sha=data["target"]["head_sha"],state="opened",web_url=url,diff_refs=data["refs"])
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
    assert "approve=" in last_menu and "copy=" not in last_menu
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


def test_github_resolution_reaches_replies_across_pages():
    request = PullRequest("github", "github.com", "team/repo", "1", URL)
    notes = [dict(id=10, node_id="root"), dict(id=14, node_id="reply", in_reply_to_id=10)]
    pages = [{"data": {"node": {"reviewThreads": {"nodes": nodes}}}} for nodes in
             ([], [{"isResolved": True, "comments": {"nodes": [{"id": "root"}]}}])]
    with patch.object(subprocess, "check_output", return_value=json.dumps(pages)) as cli:
        request.github_threads({"node_id": "test"}, notes)
        assert "--paginate" in cli.call_args.args[0]
    assert all(note["resolved"] and note["thread"] == 10 for note in notes)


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
                       dimensions=(30, 120), env=dict(os.environ, TERM="xterm-256color")) as child:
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
        child.expect_exact("Draft MR !1 comments")
        assert not (repo / "draft.args").exists()
        child.send("\t\r")
        child.expect_exact({"post": "Posted 1.", "empty": "No comments to post.",
                            "changed": "Posting stopped."}[case])
        assert "Review draft comments:" not in child.before
        child.expect_exact("Quit")
        assert all(label not in child.before for label in ("Draft MR", "Post MR", "Copy response"))
        assert "Approve MR" in child.before
        if case == "post":
            child.send("j\t")
            child.expect_exact("Watch MR !1, pull and check again")
            child.send("\t")
            child.expect_exact("Check again")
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
        assert (repo / "posted").exists() == confirm
        child.send("q")
        child.expect(pexpect.EOF)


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
    assert "approve=" in menus[-4] and "approve=" in menus[-2]
    assert "--cycle comments|post-direct|approve " in menus[-2]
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
        child.expect_exact(f"\033]2;{repo.name} · code-review · Isolating repository\a")
        if interrupt:
            child.expect_exact("Waiting for Ctrl-C")
            child.sendcontrol("c")
        else:
            child.expect_exact("Verified report")
        checkout = Path((repo / "claude.cwd").read_text().strip())
        child.expect_exact(f"Isolated worktree: {checkout}")
        child.expect_exact(f"\033]2;{repo.name} · code-review · Confirm worktree cleanup\a")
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
    if expected == "approved":
        assert (repo / "approved").read_text() == head
    menu = (repo / "menus").read_text().splitlines()[-1]
    assert ("approve=" in menu) == (expected != "approved")
    assert ("copy=" in menu) == (expected is None)
    assert ("comments=" in menu) == ("post-direct=" in menu) == (outcome == "findings" and expected is None)


def test_start_watching(remote_repo, monkeypatch):
    repo, base, head, _ = remote_repo
    data = snapshot()
    data["target"]["head_sha"] = base
    data["refs"].update(head_sha=base, base_sha=base)
    setup_merge_request(repo, data)
    monkeypatch.setenv("UPDATED_HEAD", head)
    monkeypatch.setenv("AFTER_REVIEW", "approve-post")
    monkeypatch.setenv("OUTCOME", "clean")
    monkeypatch.setenv("TERM", "xterm-256color")
    (repo / "choices").write_text("quit\n")
    command = shlex.join([str(ROOT / "code-review"), "--deep", "--watch", URL])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0, result.stdout
    output = result.stdout
    for activity in ("Fetching request", "Watching", "Choose action · Watching", "Pulling",
                     "Deep reviewing", "Approving", "Next action", "Confirm worktree cleanup"):
        title = f"\033]2;repo · code-review · {activity} · MR !1\a"
        assert title in output, output
        output = output.split(title, 1)[1]
    assert output.endswith("\033[23;2t")
    assert (repo / "calls").read_text().splitlines()[0] == "watch"
    assert (repo / "start-menus").read_text().count("After ") == 1
    assert "After watch and review:" in (repo / "start-menus").read_text()
    assert "--cycle comments|post-direct|approve-post" in (repo / "start-menus").read_text()
    assert "all existing review threads" in (repo / "watch.prompt").read_text()
    assert json.loads((repo / "watch.args").read_text())[0] == "review-deep"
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


@pytest.mark.parametrize("case", ["ready", "stopped", "dirty", "failed-pull"])
def test_watch_posted_request_and_recheck(remote_repo, monkeypatch, case):
    repo, base, head, _ = remote_repo
    data = snapshot()
    data["target"]["head_sha"] = base
    data["refs"].update(head_sha=base, base_sha=base)
    setup_merge_request(repo, data)
    monkeypatch.setenv("UPDATED_HEAD", head)
    if case == "stopped":
        monkeypatch.setenv("WATCH_RESULT", "Cannot read the discussion")
    elif case == "dirty":
        monkeypatch.setenv("DIRTY_WATCH", "1")
    git = shlex.quote(shutil.which("git"))
    stub(repo, "git", f"""
if [[ "$1" == pull ]]; then
    echo "$@" >> "$LOG/pull"
    {"exit 1" if case == "failed-pull" else ":"}
fi
exec {git} "$@"
""")
    stub(repo, "prompt-yes-no", '[[ "$1" == "Delete isolated worktree?" ]] && exit 0; touch "$LOG/asked"; exit 1')
    (repo / "choices").write_text("post-direct\nwatch\nquit\n")
    command = shlex.join([str(ROOT / "code-review"), "--deep", URL])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], capture_output=True, text=True, timeout=12)
    assert result.returncode == 0 and "Posted 1." in result.stdout, result.stdout
    menus = (repo / "menus").read_text().splitlines()
    assert ["--cycle recheck|watch" in line for line in menus] == [False, True, case != "ready"]
    prompt = (repo / "watch.prompt").read_text()
    assert all(text in prompt for text in [URL + "#note_42", base, "5 minutes", "sleep 300",
                                            "EVERY item", "reply", "later commit", "glab"])
    assert not (repo / "asked").exists()
    assert (repo / "pull").exists() == (case in ("ready", "failed-pull"))
    assert (repo / "recheck.args").exists() == (case == "ready")
    if case == "ready":
        assert "Updated report" in result.stdout
        assert "--ff-only --no-tags origin refs/merge-requests/1/head" in (repo / "pull").read_text()
        assert (repo / "recheck.args").read_text() == (repo / "codex.args").read_text()
        assert (repo / "claude.pid").read_text() == (repo / "claude-recheck.pid").read_text()
        assert "+only on the request" in (repo / "claude-recheck.prompt").read_text()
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

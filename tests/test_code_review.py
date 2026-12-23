import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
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
            if params.get("outputSchema"):
                assert params["outputSchema"]["type"] == "object"
                name = "draft"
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
        emit(id=i, result={"turn":{"id":str(i)}})
        emit(method="item/completed", params={"threadId":thread,"item":{"type":"agentMessage","text":text}})
        emit(method="turn/completed", params={"threadId":thread,"turn":{"id":str(i),"status":"completed"}})
    sys.exit(0)

prompt = sys.stdin.read()
if Path(sys.argv[0]).name == "claude":
    name = "advice" if prompt.startswith("Give a second opinion") else "claude"
    if prompt.startswith("Check again"):
        name = "claude-recheck"
    record(name, prompt, args)
    responses = {"advice":"Claude advice", "claude":"Claude finding", "claude-recheck":"New Claude finding"}
    emit(result=responses[name], is_error=name in failures)
    sys.exit(0)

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
    assert (repo / "claude.cwd").read_text() == str(repo)
    result = run("commit", "--repo", "full", "HEAD")
    assert result.returncode == 0, result.stderr
    assert (repo / "lookup").read_text().split()[-1] == "full"
    monkeypatch.setenv("PATH", str(repo / "bin") + ":/usr/bin:/bin")
    (repo / "bin/git-find-repo").unlink()
    result = run(str(repo))
    assert result.returncode == 0, result.stderr
    assert json.loads((repo / "codex.prompt").read_text()) == {"type": "uncommittedChanges"}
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
    stub(repo, "prompt-select", 'echo "$@" >> "$LOG/menus"; head -1 "$LOG/choices"; sed -i 1d "$LOG/choices"')
    (repo / "choices").write_text("recheck\nquit\n")
    command = shlex.join([str(ROOT / "code-review"), URL.removeprefix("https://") + "/diffs"])
    result = subprocess.run(["script", "-qec", command, "/dev/null"], text=True, capture_output=True, timeout=12)
    assert result.returncode == 0 and "Updated report" in result.stdout, result.stdout
    assert (repo / "menus").read_text().count("Approve MR !1") == 2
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
    lines = result.stdout.splitlines()
    for line in ("Reviewing whole repository (--full)", "[Codex] reviewing", "[Claude] reviewing"):
        assert (f"\033[38;5;248m{line}\033[0m" if muted else line) in lines
    assert "[Codex] Incomplete review — failed: Claude" in lines
    assert "Codex finding" in lines


def test_redirected_progress(repo, monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    result = run("full")
    assert result.returncode == 0, result.stderr
    assert "Reviewing whole repository" in result.stderr and "[Codex] reviewing" in result.stderr
    assert "\033" not in result.stderr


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


def setup_merge_request(repo):
    # Drive the normal interactive menu in a terminal, with fake host calls.
    subprocess.run(["git", "remote", "add", "origin", "https://gitlab.example/team/repo.git"], check=True)
    data = snapshot()
    (repo / "draft.json").write_text(json.dumps(dict(target=data["target"], comments=[suggestion()], notes=[])))
    (repo / "snapshot").write_text(json.dumps(data))
    for name, body in {
        "gh": "exit 1", "git-default": "echo main", "prompt": "echo Shorten", "clip": "exit 1",
        "prompt-no-yes": "exit 1", "glow": 'cat "${!#}"',
        "prompt-select": 'echo "$@" >> menus; head -1 choices; sed -i 1d choices',
        "glab": """python3 - "$@" 3<&0 <<'PYTHON'
import os,sys,json
data=json.load(open("snapshot"))
url=data["target"]["url"]
args=sys.argv[1:]
if args[0]=="mr":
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
    assert "approve=" not in last_menu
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
    for key in ("comments=", "post-direct=", "approve=", "--cycle comments|post-direct|approve"):
        assert [key in line for line in menus] == [True, False, True, False, True]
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
        child.expect_exact("Copy response")
        child.expect_exact("Draft MR !1 comments")
        child.expect_exact("Check again")
        child.expect_exact("Repeat")
        child.expect_exact("Prompt")
        child.expect_exact("Quit")
        child.send("j\t")
        child.expect_exact("Post directly to MR !1 with suggestions (no preview)")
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
        assert all(label not in child.before for label in ("Draft MR", "Post directly", "Approve MR"))
        child.send("q")
        child.expect(pexpect.EOF)
    calls = (repo / "calls").read_text().splitlines()
    assert calls.count("claude") == 1 and calls.count("draft") == 1
    if case == "post":
        payload = json.loads((repo / "posted").read_text())
        assert suggestion()["replacement"] in payload["body"] and "```suggestion" in payload["body"]
    else:
        assert not (repo / "posted").exists()


def test_check_again_reuses_review_thread_and_detects_changes(repo, monkeypatch):
    setup_merge_request(repo)
    monkeypatch.setenv("SLOW", "claude-recheck")
    # Start on an explicit target, then stage a new change during the menu.
    picker = repo / "bin/prompt-select"
    picker.write_text(picker.read_text().replace("head -1 choices;", """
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
    assert "--cycle comments|post-direct " in menus[-2]
    args = json.loads((repo / "codex.args").read_text())
    assert args[0] == "review-deep"
    for name in ("followup", "recheck", "reverify"):
        assert args == json.loads((repo / f"{name}.args").read_text())
    assert "claude-fable-5-2" in (repo / "claude-recheck.args").read_text()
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


def test_display_resolves_file_links_from_repository_root(repo):
    sub = repo / "sub"
    sub.mkdir()
    link = "[pick/input.go:86–88](pick/input.go#L86-L88)"
    remote = "[external](https://example.org/doc#L1)"
    original = f"{link}\n\n{remote}\n\n`{link}`"
    rendered = subprocess.check_output([LIB / "review-agents", repo, "display"], cwd=sub,
                                       input=original, text=True)
    assert rendered == original.replace("(pick/", f"({repo.as_uri()}/pick/", 1)

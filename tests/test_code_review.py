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

# Synchronize the fake reviewers so a sequential implementation fails.
CLI = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
log = Path(os.environ["LOG"])
cli = name = Path(sys.argv[0]).name
prompt = sys.stdin.read()
if name == "codex" and args[-1] == "-":
    if "--output-schema" in args:
        name = "draft"
    else:
        name = "merge" if prompt.startswith("Merge the independent reviews") else "followup"
if name == "opencode":
    assert os.environ.get("TEST_OPENCODE")
    name = "followup" if "--session" in args else args[args.index("--title")+1].split()[-1]
    (log / (name + ".config")).write_text(os.environ["OPENCODE_CONFIG_CONTENT"])
(log / (name + ".prompt")).write_text(prompt)
(log / (name + ".args")).write_text(json.dumps(args))
reviewers = ["codex", "claude"] + (["review"] if os.environ.get("TEST_OPENCODE") else [])
if name in reviewers:
    deadline = time.monotonic() + 3
    while not all((log / (n+".args")).exists() for n in reviewers):
        assert time.monotonic() < deadline
        time.sleep(.02)
    (log / (name + ".done")).touch()
if name == "merge":
    assert len(list(log.glob("*.done"))) == len(reviewers)
if name == "merge" and os.environ.get("EMPTY_MERGE"):
    print(json.dumps({"type":"step_finish","sessionID":"ses_merge","part":{"reason":"stop"}}))
    sys.exit(0)
if name == "review" and os.environ.get("LAST_TOOL"):
    print(json.dumps({"type":"step_finish","sessionID":"ses_review","part":{"reason":"tool-calls"}}))
    sys.exit(0)
if name == os.environ.get("FAIL"):
    print(json.dumps({"type":"error","error":{"message":"unavailable"}}))
    sys.exit(1)
if cli == "codex":
    text = {"codex":"Codex finding", "merge":"Combined result", "followup":"More context"}.get(name)
    if name == "draft":
        assert json.loads(Path(args[args.index("--output-schema")+1]).read_text())["type"] == "object"
        text = (log / "draft.json").read_text()
    Path(args[args.index("--output-last-message")+1]).write_text(text)
elif name == "claude":
    print(json.dumps({"result":"Claude finding"}))
else:
    text = {"merge":"Combined result", "review":"DeepSeek finding", "followup":"More context"}.get(name)
    if name == "draft":
        text = "```json\n" + (log / "draft.json").read_text() + "\n```"
    for kind, part in [("text",{"text":"progress only"}), ("step_start",{}),
                       ("text",{"text":text}), ("step_finish",{"reason":"stop"})]:
        print(json.dumps({"type":kind,"part":part,"sessionID":"ses_"+name}))
'''


@pytest.fixture
def repo(tmp_path, monkeypatch):
    commands = tmp_path / "bin"
    commands.mkdir()
    for name in ("codex", "claude", "opencode"):
        command = commands / name
        command.write_text(CLI)
        command.chmod(0o755)
    monkeypatch.setenv("PATH", str(commands) + ":" + os.environ["PATH"])
    monkeypatch.setenv("LOG", str(tmp_path))
    monkeypatch.delenv("CODEX_REVIEW_PROFILE", raising=False)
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


@pytest.mark.parametrize("flags", [[], ["--deep"]])
def test_default_pair_uses_codex_to_merge(repo, flags):
    result = run(*flags, "commit")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "Combined result\n"
    args = json.loads((repo / "merge.args").read_text())
    assert args[:3] == ["exec", "--profile", "review"]
    assert "--ephemeral" in args and "read-only" in args
    prompt = (repo / "merge.prompt").read_text()
    assert "Codex finding" in prompt and "Claude finding" in prompt
    assert "DeepSeek" not in prompt and "Incomplete review" not in result.stdout


def test_single_result_needs_no_coordinator(repo, monkeypatch):
    monkeypatch.setenv("FAIL", "codex")
    result = run("commit")
    assert result.returncode == 2
    assert "Claude finding" in result.stdout
    assert not (repo / "merge.args").exists()


@pytest.mark.parametrize("tier,mode", [("review", "uncommitted"), ("review-deep", "base")])
def test_parallel_reviews_and_merge(repo, tier, mode, optional_opencode):
    deep = tier == "review-deep"
    result = run("--deep", "base", "main", name="codex-review") if deep else run()
    assert result.returncode == 0, result.stderr
    assert result.stdout == "Combined result\n"
    assert (ROOT / "codex-review").readlink() == Path("code-review")
    codex, claude, review, merge = [json.loads((repo / f"{n}.args").read_text())
                                    for n in ("codex", "claude", "review", "merge")]
    assert codex[2] == tier and "--ephemeral" in codex and "--" + mode in codex
    assert "--no-session-persistence" in claude and claude[claude.index("--effort")+1] == "medium"
    assert ("claude-fable-5-2" if deep else "claude-opus-5-5") in claude
    model = "mittwald-infra/DeepSeek-V4.1-Flash-1214#"
    assert model + ("max" if deep else "medium") in review and model+"medium" in merge
    assert "--archived" in review and "--archived" in merge
    config = json.loads((repo / "review.config").read_text())
    if deep:
        assert "--agent" not in review
    else:
        assert config["agent"]["code-review"]["steps"] == 8
    variants = config["provider"]["mittwald-infra"]["models"]["DeepSeek-V4.1-Flash-1214"]["variants"]
    assert variants["max"]["chat_template_kwargs"]["reasoning_effort"] == 100
    assert variants["medium"]["reasoningEffort"] == "medium"
    prompt = (repo / "merge.prompt").read_text()
    assert all(f"{name} finding" in prompt for name in ("Codex", "Claude", "DeepSeek"))
    assert "progress only" not in prompt
    assert (repo / "review.prompt").read_text() == (repo / "claude.prompt").read_text()


@pytest.mark.parametrize("failure", ["review", "merge", "claude", "codex"])
def test_failure_retains_the_other_reviews(repo, monkeypatch, failure, optional_opencode):
    monkeypatch.setenv("FAIL", failure)
    result = run("commit", "HEAD")
    assert result.returncode == 2, result.stderr
    assert "Incomplete review" in result.stdout
    if failure == "merge":
        assert "Claude finding" in result.stdout and "DeepSeek finding" in result.stdout
    else:
        assert "Combined result" in result.stdout


def test_followup_resumes_merge(repo, optional_opencode):
    subprocess.run([LIB / "review-agents", repo, "review", "review-deep", "review", "Review the whole repository"],
                   check=True)
    subprocess.run([LIB / "review-agents", repo, "followup"], input="-more", text=True, check=True)
    args = json.loads((repo / "followup.args").read_text())
    assert args[-2:] == ["--session", "ses_merge"] and "--archived" in args
    assert any(arg.endswith("#medium") for arg in args)
    assert (repo / "followup.prompt").read_text() == "-more"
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


def test_draft_menu_and_approval(repo):
    # Drive the normal interactive menu in a terminal, with fake host calls.
    subprocess.run(["git", "remote", "add", "origin", "https://gitlab.example/team/repo.git"], check=True)
    data = snapshot()
    (repo / "draft.json").write_text(json.dumps(dict(target=data["target"], comments=[suggestion()], notes=[])))
    (repo / "snapshot").write_text(json.dumps(data))
    for name, body in {
        "gh": "exit 1", "git-default": "echo main", "prompt": "exit 1", "clip": "exit 1",
        "prompt-no-yes": "exit 1", "glow": 'cat "${!#}"',
        "prompt-select": 'head -1 choices; sed -i 1d choices',
        "glab": """python3 - "$@" 3<&0 <<'PYTHON'
import os,sys,json
data=json.load(open("snapshot"))
url=data["target"]["url"]
args=sys.argv[1:]
if args[0]=="mr":
    response=[dict(state="opened",source_branch="main",source_project_id=1,target_project_id=1,iid=1,web_url=url)]
elif "--method" in args:
    assert not open("choices").read().startswith("post")
    open("posted","w").write(os.fdopen(3).read())
    response={"notes":[{"id":42}]}
elif "diffs" in args[3]:
    response=data["files"]
elif "discussions" in args[3]:
    response=[dict(notes=[dict(system=False,body="Already raised")])]
else:
    response=dict(sha=data["target"]["head_sha"],state="opened",web_url=url,diff_refs=data["refs"])
print(json.dumps(response))
PYTHON"""
    }.items():
        script = repo / "bin" / name
        script.write_text("#!/bin/bash\n" + body + "\n")
        script.chmod(0o755)
    (repo / "choices").write_text("comments\npost\nquit\n")
    result = subprocess.run(["script", "-qec", shlex.quote(str(ROOT / "code-review"))+" full", "/dev/null"],
                            capture_output=True, text=True, timeout=12)
    assert "Posted 1." in result.stdout, result.stdout
    assert suggestion()["prose"] in result.stdout and suggestion()["replacement"] not in result.stdout
    assert "Already raised" in (repo / "draft.prompt").read_text()
    assert "Claude finding" in (repo / "draft.prompt").read_text()
    assert "--ephemeral" in json.loads((repo / "draft.args").read_text())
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


def test_subdirectory_and_custom_profile(repo, monkeypatch):
    (repo / "sub").mkdir()
    (repo / "test.py").write_text("print(123)\n")
    subprocess.run(["git", "add", "test.py"], check=True)
    monkeypatch.chdir(repo / "sub")
    monkeypatch.setenv("CODEX_REVIEW_PROFILE", "custom")
    result = run("uncommitted")
    assert result.returncode == 0
    assert "custom" in json.loads((repo / "codex.args").read_text())
    assert "+print(123)" in (repo / "claude.prompt").read_text()
    assert not (repo / "review.prompt").exists()


def test_repeat_and_prompt_after_deep_review(repo):
    for name, body in {"prompt": "echo -more", "clip": "exit 1", "prompt-no-yes": "exit 1",
                       "glow": 'cat "${!#}"', "prompt-select": 'head -1 choices; sed -i 1d choices'}.items():
        script = repo / "bin" / name
        script.write_text("#!/bin/bash\n" + body + "\n")
        script.chmod(0o755)
    (repo / "choices").write_text("review\nsame:on\nfollowup\nquit\n")
    result = subprocess.run(["script", "-qec", shlex.quote(str(ROOT / "code-review"))+" full", "/dev/null"],
                            capture_output=True, text=True, timeout=12)
    assert result.stdout.count("Combined result") == 2, result.stdout
    assert "More context" in result.stdout
    assert "claude-fable-5-2" in json.loads((repo / "claude.args").read_text())
    args = json.loads((repo / "followup.args").read_text())
    assert "--ephemeral" in args and "read-only" in args
    assert "Combined result" in (repo / "followup.prompt").read_text()


def test_final_tool_call_gets_a_reporting_turn(repo, monkeypatch, optional_opencode):
    monkeypatch.setenv("LAST_TOOL", "1")
    result = run("commit")
    assert result.returncode == 0, result.stderr
    assert "ses_review" in json.loads((repo / "followup.args").read_text())
    assert json.loads((repo / "followup.config").read_text())["permission"] == {"*": "deny"}
    assert "More context" in (repo / "merge.prompt").read_text()


def test_empty_merge_gets_one_retry_in_same_session(repo, monkeypatch, optional_opencode):
    monkeypatch.setenv("EMPTY_MERGE", "1")
    result = run("commit")
    assert result.returncode == 0, result.stderr
    assert "ses_merge" in json.loads((repo / "followup.args").read_text())
    assert result.stdout == "More context\n"

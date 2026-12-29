import importlib.machinery
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib/cli-helpers"))
from review_comments import PullRequest, RequestClosed  # noqa: E402

LOADER = importlib.machinery.SourceFileLoader("review_feedback", str(ROOT / "review-feedback"))
feedback = importlib.util.module_from_spec(importlib.util.spec_from_loader("review_feedback", LOADER))
LOADER.exec_module(feedback)

GITHUB = "https://github.com/team/repo/pull/7"
GITLAB = "https://gitlab.example/group/team/repo/-/merge_requests/7"
HEAD = "a" * 40


class Clock:
    def __init__(self):
        self.now = 0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0
        self.now += seconds
        assert self.now < 5000


def conversation(root, *bodies, resolved=False, thread=True):
    notes = [dict(id=root if i == 0 else f"{root}{i}", body=body, author="reviewer", created_at="")
             for i, body in enumerate(bodies)]
    return dict(id=root, thread=thread, resolved=resolved, discussion_id=f"node{root}",
                url=f"{GITHUB}#{root}", notes=notes)


def found(*conversations):
    return HEAD, {c["id"]: c for c in conversations}


@pytest.fixture
def request_(tmp_path):
    request = feedback.open_request(GITHUB)
    with patch.object(feedback, "output", return_value=HEAD):
        yield request


@pytest.fixture
def path(tmp_path):
    return tmp_path / "state/request.json"


def wait(request, path, *results):
    clock = Clock()
    results = list(results)

    def poll():
        result = results.pop(0) if len(results) > 1 else results[0]
        if isinstance(result, Exception):
            raise result
        return result

    with patch.object(request, "conversations", side_effect=poll):
        return feedback.wait(request, path, clock), clock.now


def ids(result):
    return [c["id"] for c in result["conversations"]]


# --------------------------------------------------------------------- request

@pytest.mark.parametrize("link,provider,endpoint,url", [
    (GITHUB + "/files#r1", "github", "repos/team/repo/pulls/7", GITHUB),
    (GITLAB + "/diffs?tab=1#note_3", "gitlab", "projects/group%2Fteam%2Frepo/merge_requests/7", GITLAB),
])
def test_request_link(link, provider, endpoint, url):
    request = feedback.open_request(link)
    assert (request.github, request.endpoint, request.url) == (provider == "github", endpoint, url)


@pytest.mark.parametrize("link", ["https://github.com/team/repo", "github.com/team/repo/pull/7",
                                  "https://github.com/team/repo/pull/7x"])
def test_invalid_request_link(link):
    with pytest.raises(ValueError, match="link"):
        feedback.open_request(link)


@pytest.mark.parametrize("remote", ["git@host.example:group/team/repo.git", "ssh://git@host.example:2222/group/team/repo.git",
                                    "https://user@host.example/group/team/repo", "host.example:group/team/repo.git"])
def test_remote_location(remote):
    assert feedback.remote_location(remote) == ("host.example", "group/team/repo")


def test_remote_location_keeps_web_port():
    assert feedback.remote_location("https://host.example:8443/team/repo.git") == ("host.example:8443", "team/repo")


@pytest.mark.parametrize("url,field", [(GITHUB, "html_url"), (GITLAB, "web_url")])
def test_link_with_other_case_shares_the_state(url, field):
    request = feedback.open_request(url.replace("team", "Team"))
    with patch.object(request, "api", return_value={field: url}):
        feedback.adopt_canonical_url(request)
    assert request.url == url
    assert feedback.state_path(request) == feedback.state_path(feedback.open_request(url))


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """A feature branch, and gh and glab stubs that print what the test puts into found.json."""
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-b", "topic")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
        "commit", "--allow-empty", "-m", "start")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("gh", "glab"):
        stub = bin_dir / name
        stub.write_text(f'#!/bin/sh\n[ "$1" = auth ] && exit 1\necho "{name} $*" >> "{tmp_path}/calls"\n'
                        f'cat "{tmp_path}/found.json"\n')
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.chdir(tmp_path)
    return tmp_path, git


def github_request(number, owner="team", branch="topic"):
    return dict(url=f"https://github.com/team/repo/pull/{number}", headRefName=branch,
                headRepositoryOwner=dict(login=owner))


def test_find_request_of_github_branch(checkout):
    path, git = checkout
    git("remote", "add", "origin", "git@github.com:Team/repo.git")
    listed = path / "found.json"
    listed.write_text(json.dumps([github_request(1, owner="someone"), github_request(7)]))
    assert feedback.find_url() == GITHUB
    assert " --repo github.com/Team/repo " in (path / "calls").read_text()
    listed.write_text(json.dumps([github_request(1, owner="someone")]))
    with pytest.raises(ValueError, match="No open PR/MR for branch topic"):
        feedback.find_url()
    listed.write_text(json.dumps([github_request(7), github_request(8)]))
    with pytest.raises(ValueError, match="--url.*/7.*/8"):
        feedback.find_url()


def test_find_request_keeps_original_branch_across_timeout(checkout):
    _, git = checkout
    git("remote", "add", "origin", "git@github.com:team/repo.git")
    error = subprocess.CalledProcessError(1, ["gh", "pr", "list"], stderr="i/o timeout")
    with patch.object(feedback, "read_output", side_effect=[error, json.dumps([github_request(7)])]) as read, \
            patch("time.sleep", side_effect=lambda _: git("switch", "-c", "other")):
        assert feedback.find_url() == GITHUB
    assert read.call_args_list[0] == read.call_args_list[1]


def test_find_request_uses_upstream_branch_but_not_the_base(checkout):
    path, git = checkout
    git("remote", "add", "origin", "https://gitlab.example/group/team/repo.git")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git("config", "branch.topic.remote", "origin")
    request = dict(web_url=GITLAB, state="opened", source_project_id=1, target_project_id=1)
    for upstream, source in [("main", "topic"), ("renamed", "renamed")]:
        git("config", "branch.topic.merge", f"refs/heads/{upstream}")
        (path / "found.json").write_text(json.dumps([dict(request, source_branch=source)]))
        assert feedback.find_url() == GITLAB
        call = (path / "calls").read_text().splitlines()[-1]
        assert f" --repo https://gitlab.example/group/team/repo --source-branch {source} " in call


def test_find_request_without_remote_head(checkout):
    path, git = checkout
    git("remote", "add", "origin", "https://gitlab.example/group/team/repo.git")
    git("config", "branch.topic.remote", "origin")
    git("config", "branch.topic.merge", "refs/heads/trunk")
    (path / "found.json").write_text(json.dumps([dict(web_url=GITLAB, state="opened", source_branch="topic",
                                                      source_project_id=1, target_project_id=1)]))
    git_default = path / "bin/git-default"
    git_default.write_text("#!/bin/sh\necho trunk\n")
    git_default.chmod(0o755)
    assert feedback.find_url() == GITLAB
    git_default.unlink()
    git("config", "branch.topic.merge", "refs/heads/main")
    assert feedback.find_url() == GITLAB


def test_github_conversations():
    request = feedback.open_request(GITHUB)
    user = dict(login="reviewer")
    comments = [dict(id=10, node_id="n10", body="Fehler", user=user, path="a.py", start_line=2, line=4, side="RIGHT",
                     original_start_line=1, original_line=3, original_commit_id="old", commit_id=HEAD, html_url=GITHUB + "#discussion_r10"),
                dict(id=11, node_id="n11", in_reply_to_id=10, body="Noch da", user=user),
                dict(id=12, node_id="n12", body="Weg", user=user, path="b.py", line=None, original_line=9,
                     original_commit_id="old", commit_id=HEAD)]
    reviews = [dict(id=10, state="CHANGES_REQUESTED", body="Bitte ändern", user=user, submitted_at="now"),
               dict(id=21, state="PENDING", body="Entwurf", user=user), dict(id=22, state="APPROVED", body="")]
    nodes = [dict(id=f"thread{n}", isResolved=n == 12, comments=dict(nodes=[dict(id=f"n{n}")])) for n in (10, 12)]
    pages = [dict(data=dict(node=dict(reviewThreads=dict(nodes=nodes))))]
    with patch.object(request, "open_request", return_value=(dict(node_id="pr"), HEAD)), \
            patch.object(request, "pages", side_effect=lambda s: comments if s == "/comments" else reviews), \
            patch.object(request, "api", return_value=[dict(id=10, body="Allgemein", user=user)]), \
            patch("review_comments.read_output", return_value=json.dumps(pages)):
        head, result = request.conversations()
    assert head == HEAD and list(result) == ["10", "12", "review-10", "comment-10"]
    thread = result["10"]
    assert (thread["path"], thread["start_line"], thread["line"], thread["commit"]) == ("a.py", 2, 4, HEAD)
    assert thread["thread"] and thread["discussion_id"] == "thread10"
    assert [(n["id"], n["author"]) for n in thread["notes"]] == [("10", "reviewer"), ("11", "reviewer")]
    assert result["12"]["resolved"] and (result["12"]["line"], result["12"]["commit"]) == (9, "old")
    assert not result["review-10"]["thread"] and not result["comment-10"]["thread"]


def test_gitlab_conversations():
    request = feedback.open_request(GITLAB)
    position = dict(new_path="a.py", new_line=4, old_line=None, head_sha="old",
                    line_range=dict(start=dict(new_line=2)))
    removed = dict(position, new_line=None, old_line=8, line_range=None)
    author = dict(username="reviewer")
    discussions = [
        dict(id="d1", individual_note=False, notes=[
            dict(id=10, system=False, resolved=False, body="Fehler", author=author, position=position),
            dict(id=11, system=True, body="changed this line"),
            dict(id=12, system=False, resolved=False, body="Noch da", author=author)]),
        dict(id="d2", individual_note=False,
             notes=[dict(id=20, system=False, resolved=True, body="Weg", author=author, position=removed)]),
        dict(id="d3", individual_note=True, notes=[dict(id=30, system=False, body="Allgemein", author=author)])]
    with patch.object(request, "open_request", return_value=({}, HEAD)), \
            patch.object(request, "pages", return_value=discussions):
        result = request.conversations()[1]
    thread = result["10"]
    assert (thread["path"], thread["start_line"], thread["line"], thread["side"]) == ("a.py", 2, 4, "RIGHT")
    assert thread["url"] == GITLAB + "#note_10" and thread["discussion_id"] == "d1"
    assert [n["id"] for n in thread["notes"]] == ["10", "12"]
    assert (result["20"]["line"], result["20"]["side"], result["20"]["resolved"]) == (8, "LEFT", True)
    assert not result["30"]["thread"] and result["30"]["discussion_id"] == "d3"


@pytest.mark.parametrize("url,data,reason", [
    (GITHUB, dict(state="closed", merged=True), "PR merged"),
    (GITHUB, dict(state="closed", merged=False), "PR closed"),
    (GITLAB, dict(state="merged"), "MR merged"),
    (GITLAB, dict(state="closed"), "MR closed"),
])
def test_closed_request_ends_wait(url, data, reason, path):
    request = feedback.open_request(url)
    with patch.object(request, "api", return_value=data):
        assert feedback.wait(request, path, Clock()) == dict(status="closed", reason=reason, url=url)


def test_merge_in_progress_is_not_closed():
    request = feedback.open_request(GITLAB)
    with patch.object(request, "api", return_value=dict(state="locked", web_url=GITLAB, sha=HEAD)):
        with pytest.raises(ValueError) as error:
            request.open_request()
    assert not isinstance(error.value, RequestClosed)


# ------------------------------------------------------------------------ wait

def test_wait_collects_a_review_until_a_quiet_minute(request_, path):
    first = conversation("1", "Eins")
    second = conversation("2", "Zwei", thread=False)
    old = conversation("9", "Alt", resolved=True)
    # Idle twice, then a second comment 45 seconds after the first one.
    result, elapsed = wait(request_, path, found(old), found(old), found(old, first), found(old, first),
                           found(old, first), found(old, first, second))
    assert result["status"] == "feedback" and ids(result) == ["1", "2"] and result["head"] == HEAD
    assert elapsed == 2 * feedback.IDLE_POLL_SECONDS + 45 + feedback.QUIET_SECONDS


def test_wait_drops_withdrawn_feedback(request_, path):
    result, _ = wait(request_, path, found(conversation("1", "Falsch")), found(), RequestClosed("PR closed"))
    assert result["status"] == "closed"


def test_wait_repeats_feedback_until_it_is_handled(request_, path):
    both = found(conversation("1", "Eins"), conversation("2", "Zwei"))
    assert ids(wait(request_, path, both)[0]) == ["1", "2"]
    # A new session after a crash gets the same feedback again.
    assert ids(wait(request_, path, both)[0]) == ["1", "2"]
    feedback.skip(path, ["1"])
    assert ids(wait(request_, path, both)[0]) == ["2"]
    with pytest.raises(ValueError, match="Not in the last feedback: 1"):
        feedback.skip(path, ["2", "1"])
    assert ids(wait(request_, path, both)[0]) == ["2"]


@pytest.mark.parametrize("printed", [True, False])
def test_wait_reports_a_reply_that_came_with_the_resolution(request_, path, printed):
    """The reviewer replied and resolved before the thread was answered, or even printed."""
    old = conversation("2", "Alt", resolved=True)
    unanswered = found(conversation("1", "Eins"), old)
    resolved = found(conversation("1", "Eins", "Bitte anders", resolved=True), old)
    if printed:
        wait(request_, path, unanswered)
    result, _ = wait(request_, path, *([] if printed else [unanswered]), resolved)
    assert ids(result) == ["1"] and result["conversations"][0]["resolved"]
    assert [n["new"] for n in result["conversations"][0]["notes"]] == [True, True]


def test_wait_reports_a_thread_created_and_resolved_between_polls(request_, path):
    result, _ = wait(request_, path, found(), found(conversation("1", "Eins", "Bitte noch", resolved=True)))
    assert ids(result) == ["1"]


def test_wait_reports_edits_followups_and_reopened_threads(request_, path):
    settled = conversation("1", "Eins", resolved=True)
    wait(request_, path, found(settled), RequestClosed("PR closed"))
    reopened, _ = wait(request_, path, found(dict(settled, resolved=False)))
    assert reopened["conversations"][0]["reopened"] and not reopened["conversations"][0]["notes"][0]["new"]
    feedback.skip(path, ["1"])
    assert wait(request_, path, found(dict(settled, resolved=False)), RequestClosed("PR closed"))[0]["status"] == "closed"
    # A reply in a thread stays relevant when its author also resolves it.
    followup, _ = wait(request_, path, found(conversation("1", "Eins", "Doch nicht", resolved=True)))
    assert [n["new"] for n in followup["conversations"][0]["notes"]] == [False, True]
    feedback.skip(path, ["1"])
    edited, _ = wait(request_, path, found(conversation("1", "Eins", "Bearbeitet", resolved=True)))
    assert [n["new"] for n in edited["conversations"][0]["notes"]] == [False, True]


def test_wait_survives_failed_reads(request_, path):
    error = subprocess.CalledProcessError(1, ["gh", "api"])
    result, _ = wait(request_, path, error, KeyError("n1"), found(conversation("1", "Eins")))
    assert ids(result) == ["1"]
    with pytest.raises(subprocess.CalledProcessError):
        wait(request_, path, error)


def test_network_outage_does_not_exhaust_wait_retries(request_, path):
    error = subprocess.CalledProcessError(1, ["gh", "api"], stderr="connection reset by peer")
    failures = [error] * (feedback.MAX_FAILURES + 1)
    result, elapsed = wait(request_, path, *failures, found(conversation("1", "Eins")))
    assert ids(result) == ["1"]
    assert elapsed == 30 * len(failures) + feedback.QUIET_SECONDS


# --------------------------------------------------------------------- answers

def test_reply_and_resolve(request_, path):
    data = found(conversation("1", "Eins"))
    wait(request_, path, data)
    with patch.object(request_, "conversations", return_value=data), \
            patch.object(request_, "reply", return_value=11) as reply, patch.object(request_, "resolve") as resolve:
        result = feedback.act(request_, path, "1", "Behoben.", resolve=True)
    assert result["replied"] and result["resolved"]
    assert reply.call_args.args[0] == "1" and reply.call_args.args[2] == "Behoben."
    resolve.assert_called_once_with(dict(id="node1"))
    # Neither our own reply nor our resolution counts as feedback.
    answered = conversation("1", "Eins", "Behoben.", resolved=True)
    assert wait(request_, path, found(answered), RequestClosed("PR closed"))[0]["status"] == "closed"
    assert ids(wait(request_, path, found(dict(answered, resolved=False)))[0]) == ["1"]


def test_failed_resolution_keeps_the_reply(request_, path):
    data = found(conversation("1", "Eins"))
    wait(request_, path, data)
    with patch.object(request_, "conversations", return_value=data), \
            patch.object(request_, "reply", return_value=11), \
            patch.object(request_, "resolve", side_effect=ValueError("failed")):
        with pytest.raises(RuntimeError, match="Reply posted, but 1 is not resolved: failed"):
            feedback.act(request_, path, "1", "Behoben.", resolve=True)
    replied = found(conversation("1", "Eins", "Behoben."))
    with patch.object(request_, "conversations", return_value=replied), \
            patch.object(request_, "reply") as reply, patch.object(request_, "resolve") as resolve:
        feedback.act(request_, path, "1", resolve=True)
    reply.assert_not_called()
    resolve.assert_called_once()


@pytest.mark.parametrize("case", ["comment", "push"])
def test_activity_during_the_reply_keeps_the_thread_open(request_, path, case):
    data = found(conversation("1", "Eins"))
    wait(request_, path, data)
    later = conversation("1", "Eins", "Behoben.", *(["Noch etwas"] if case == "comment" else []))
    second = ("b" * 40 if case == "push" else HEAD, {"1": later})
    error = subprocess.CalledProcessError(1, ["gh", "api"], stderr="i/o timeout")
    with patch.object(request_, "conversations", side_effect=[data, error, second]), \
            patch.object(request_, "reply", return_value=11) as reply, patch.object(request_, "resolve") as resolve, \
            patch("time.sleep") as sleep:
        with pytest.raises(RuntimeError, match="Reply posted"):
            feedback.act(request_, path, "1", "Behoben.", resolve=True)
    sleep.assert_called_once_with(30)
    reply.assert_called_once()
    resolve.assert_not_called()
    result, _ = wait(request_, path, second, RequestClosed("PR closed"))
    if case == "push":
        assert result["status"] == "closed"
    else:
        result, _ = wait(request_, path, second)
        assert [n["new"] for n in result["conversations"][0]["notes"]] == [False, False, True]


def test_failed_standalone_resolution_keeps_the_feedback(request_, path):
    data = found(conversation("1", "Eins"))
    wait(request_, path, data)
    with patch.object(request_, "conversations", return_value=data), \
            patch.object(request_, "resolve", side_effect=ValueError("failed")):
        with pytest.raises(ValueError, match="failed"):
            feedback.act(request_, path, "1", resolve=True)
    assert ids(wait(request_, path, data)[0]) == ["1"]


@pytest.mark.parametrize("answer", ["skip", "reply"])
def test_reopening_after_a_followup_in_a_resolved_thread(request_, path, answer):
    settled = conversation("1", "Eins", resolved=True)
    wait(request_, path, found(settled), RequestClosed("PR closed"))
    followup = conversation("1", "Eins", "Doch nicht", resolved=True)
    wait(request_, path, found(followup))
    if answer == "skip":
        feedback.skip(path, ["1"])
    else:
        with patch.object(request_, "conversations", return_value=found(followup)), \
                patch.object(request_, "reply", return_value=12):
            feedback.act(request_, path, "1", "Ergänzt.")
        followup["notes"].append(dict(id="12", body="Ergänzt.", author="me", created_at=""))
    result, _ = wait(request_, path, found(dict(followup, resolved=False)))
    assert result["conversations"][0]["reopened"]


@pytest.mark.parametrize("printed", [True, False])
def test_unseen_reopening_blocks_the_resolution(request_, path, printed):
    """Resolved in the last wait, or by an earlier session, then reopened without a comment."""
    if printed:
        wait(request_, path, found(conversation("1", "Eins")), found(conversation("1", "Eins", resolved=True)))
    else:
        wait(request_, path, found(conversation("1", "Eins", resolved=True)), RequestClosed("PR closed"))
    reopened = found(conversation("1", "Eins"))
    with patch.object(request_, "conversations", return_value=reopened), \
            patch.object(request_, "resolve") as resolve:
        with pytest.raises(ValueError, match="New activity"):
            feedback.act(request_, path, "1", resolve=True)
        resolve.assert_not_called()
        assert wait(request_, path, reopened)[0]["conversations"][0]["reopened"]
        feedback.act(request_, path, "1", resolve=True)
        resolve.assert_called_once()


def test_wait_retries_the_first_read_of_a_link(monkeypatch, capsys):
    error = subprocess.CalledProcessError(1, ["gh", "api"])
    merged = dict(state="closed", merged=True, html_url=GITHUB)
    monkeypatch.setattr(sys, "argv", ["review-feedback", "--url", GITHUB, "wait"])
    with patch.object(PullRequest, "api", side_effect=[error, merged, merged]), patch("time.sleep") as sleep, \
            patch.object(feedback, "state_path"):
        feedback.main()
    sleep.assert_called_once()
    assert json.loads(capsys.readouterr().out)["reason"] == "PR merged"


@pytest.mark.parametrize("case", ["unseen", "edited", "unpushed", "general", "unknown"])
def test_refused_answers_write_nothing(request_, path, case):
    wait(request_, path, found(conversation("1", "Eins"), conversation("2", "Zwei", thread=False)))
    now = found(conversation("1", *dict(unseen=["Eins", "Neu"], edited=["Anders"]).get(case, ["Eins"])),
                conversation("2", "Zwei", thread=False))
    root = dict(general="2", unknown="3").get(case, "1")
    before = path.read_text()
    with patch.object(request_, "conversations", return_value=now), patch.object(request_, "api") as api, \
            patch.object(feedback, "output", return_value="b" * 40 if case == "unpushed" else HEAD):
        with pytest.raises(ValueError):
            feedback.act(request_, path, root, "Behoben.", resolve=True)
    api.assert_not_called()
    assert path.read_text() == before


@pytest.mark.parametrize("url", [GITHUB, GITLAB])
def test_answer_to_a_general_comment(url, path):
    request = feedback.open_request(url)
    general = conversation("comment-5" if request.github else "5", "Allgemein", thread=False)
    wait(request, path, found(general))
    with patch.object(request, "conversations", return_value=found(general)), \
            patch.object(request, "api", return_value=dict(id=6)) as api:
        feedback.act(request, path, general["id"], "Ergänzt.")
    if request.github:
        body = f"Zu [diesem Kommentar]({general['url']}): Ergänzt."
        api.assert_called_once_with("repos/team/repo/issues/7/comments", body=dict(body=body))
        answer = conversation("comment-6", body, thread=False)
    else:
        api.assert_called_once_with(request.endpoint + "/discussions/node5/notes", body=dict(body="Ergänzt."))
        general["notes"].append(dict(id="6", body="Ergänzt.", author="me", created_at=""))
        answer = general
    assert wait(request, path, found(general, answer), RequestClosed("closed"))[0]["status"] == "closed"


@pytest.mark.parametrize("text", ["", "/merge", "Zeile\nZeile", "wort " * 21])
def test_unsuitable_reply_fails_before_any_request(tmp_path, text):
    result = subprocess.run([ROOT / "review-feedback", "--url", GITHUB, "reply", "1"], input=text, text=True,
                            capture_output=True, env=dict(PATH="/nonexistent:/usr/bin", XDG_STATE_HOME=str(tmp_path)))
    assert result.returncode == 1 and "at most 20 words" in result.stderr
    assert not list(tmp_path.iterdir())

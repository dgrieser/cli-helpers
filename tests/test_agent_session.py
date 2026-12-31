import json
import os
from pathlib import Path
import re
import runpy
import shutil
import sqlite3
import subprocess
import time
from unittest.mock import patch

import pytest

Live = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'agent-session'))['Live']
# what the functions of agent-session look their names up in: runpy hands out a copy
NAMESPACE = Live.load_codex.__globals__


def event(kind, **payload):
    return {'type': 'event_msg', 'payload': {'type': kind, **payload}}


def response(kind, **payload):
    return {'type': 'response_item', 'payload': {'type': kind, **payload}}


def call(name, call_id='question', **arguments):
    return response('function_call', name=name, call_id=call_id,
                    arguments=json.dumps(arguments))


def message(kind, **fields):
    return event('item_completed', item={'type': kind, **fields})


def live_status(tmp_path, records, children=()):
    rollout = tmp_path / 'rollout-test.jsonl'
    rollout.write_text(''.join(json.dumps(record, separators=(',', ':')) + '\n'
                               for record in records))
    namespace = Live.load_codex.__globals__
    with (patch.dict(namespace, {'CODEX_SESSIONS': str(tmp_path)}),
          patch.object(namespace['os'], 'listdir', return_value=['3']),
          patch.object(namespace['os'], 'readlink', return_value=str(rollout)),
          patch.dict(namespace, {'agent_processes': lambda: {'codex': [123]},
                                 'process_children': lambda pid: children,
                                 'read_text': lambda path: 'background-mcp\n'})):
        live = Live(['codex'])
    key = ('codex', 'test')
    return live.state[key], live.detail.get(key)


def test_open_question_survives_other_calls_and_background_process(tmp_path):
    records = [event('task_started'), call('request_user_input'),
               call('update_plan', 'other'),
               response('function_call_output', call_id='other'),
               *[event('token_count')] * 51,
               response('function_call_output', call_id='large', output='x' * 530_000)]
    assert live_status(tmp_path, records, children=[456]) == ('waiting', 'question')
    records.append(response('function_call_output', call_id='question'))
    assert live_status(tmp_path, records) == ('working', None)


def test_async_question_tracks_delivered_message_and_user_reply(tmp_path):
    records = [event('task_started'), call('request_user_input_async'),
               message('AgentMessage', phase='final_answer', delivery='async',
                       questions=[{'title': 'Which option?'}]),
               response('function_call_output', call_id='question', output='{"accepted":true}'),
               message('AgentMessage', phase='commentary'),
               response('message', role='user', content=[
                   {'type': 'input_text', 'text': '<environment_context>example'}]),
               call('update_plan', 'other')]
    assert live_status(tmp_path, records, children=[456]) == ('waiting', 'question')
    assert live_status(tmp_path, records + [event('task_complete')]) == ('waiting', 'question')
    assert live_status(tmp_path, records + [message('UserMessage')]) == ('working', None)
    assert live_status(tmp_path, records + [message('AgentMessage', phase='final_answer'),
                                            event('task_complete')]) == ('open', None)
    assert live_status(tmp_path, records + [event('turn_aborted')]) == ('open', None)
    unaccepted = [event('task_started'), call('request_user_input_async')]
    assert live_status(tmp_path, unaccepted) == ('working', None)


def test_previous_turn_calls_and_marker_text_are_ignored(tmp_path):
    records = [event('task_started'), call('request_user_input'),
               event('task_complete'), event('task_started'),
               response('function_call_output', call_id='other', output='task_complete')]
    assert live_status(tmp_path, records) == ('working', None)


def test_approval_checks_tool_arguments_and_reviewer(tmp_path):
    start = [event('task_started')]
    shell = call('exec_command', cmd='true', sandbox_permissions='require_escalated')
    assert live_status(tmp_path, start + [shell]) == ('waiting', 'approval')
    assert live_status(tmp_path, start + [shell], children=[456]) == ('working', None)
    context = {'type': 'turn_context', 'payload': {'approvals_reviewer': 'auto_review'}}
    assert live_status(tmp_path, start + [context, shell]) == ('working', None)
    settings = event('thread_settings_applied', thread_settings={'approvals_reviewer': 'user'})
    assert live_status(tmp_path, start + [context, settings, shell]) == ('waiting', 'approval')
    shell_text = call('exec_command', cmd='echo require_escalated')
    assert live_status(tmp_path, start + [shell_text]) == ('working', None)
    assert live_status(tmp_path, start + [call('request_permissions')]) == ('waiting', 'approval')


def test_code_mode_command_approval_resolves_with_its_own_output(tmp_path):
    command = response('custom_tool_call', name='exec', call_id='shell',
                       input='await tools.exec_command({cmd: "true", '
                             'sandbox_permissions: "require_escalated"});')
    records = [event('task_started'), command, call('update_plan', 'other')]
    assert live_status(tmp_path, records) == ('waiting', 'approval')
    records.append(response('custom_tool_call_output', call_id='shell'))
    assert live_status(tmp_path, records) == ('working', None)


def session_question(running, in_tmux, can_send=False, tmux=False, environment=None):
    """The command the question of the selected session is asked with."""
    namespace = Live.load_codex.__globals__
    asked = []
    with patch.dict(namespace, {'tty_run': lambda command: asked.append(command),
                                'which': lambda command: '/usr/bin/tmux' if tmux else None}), \
            patch.dict(os.environ, environment or {}, clear=True):
        namespace['ask_session_action'](running, in_tmux, can_send)
    return asked[0]


def session_choices(running, in_tmux, can_send=False, tmux=False, environment=None):
    return [entry.split('=', 1)[1]
            for entry in session_question(running, in_tmux, can_send, tmux, environment)
            if '=' in entry]


def test_session_actions_order():
    tail = ['Copy', 'Copy last message', 'Copy messages', 'Copy session ID', 'Print', 'Print last message']
    assert session_choices(False, False) == ['Resume', 'Fork'] + tail
    assert session_choices(True, False) == ['Focus terminal', 'Fork', 'Take over',
                                            'Terminate'] + tail
    assert session_choices(True, True) == ['Focus terminal', 'Connect', 'Fork', 'Take over',
                                           'Terminate'] + tail
    assert session_choices(True, True, True) == ['Focus terminal', 'Connect', 'Send message',
                                                 'Fork', 'Take over', 'Terminate'] + tail
    assert session_choices(False, False, True) == ['Resume', 'Fork'] + tail


def test_ctrl_c_cancels_the_picker_from_prompts(tmp_path, capsys):
    from unittest.mock import mock_open
    settings = codex_sessions(tmp_path, {'one': (WORK, 1)})
    key = str(tmp_path / 'codex/sessions/rollout-one.jsonl')
    answers = str(tmp_path / 'answers')
    options = NAMESPACE['Options']()
    options.agents = ['codex']
    state = str(tmp_path / 'state')
    options.write_state(state)
    tty_run = NAMESPACE['tty_run']

    def interrupt(command, capture=True):
        with patch('builtins.open', mock_open()), patch.object(subprocess, 'run',
                return_value=subprocess.CompletedProcess(command, 130)):
            return tty_run(command, capture)

    with patch.dict(NAMESPACE, settings), patch.dict(NAMESPACE, {
            'Live': lambda agents: Live([]), 'which': lambda name: name, 'tty_run': interrupt}):
        for action in ('ask', 'takeover-ask', 'terminate-ask'):
            args = ['--fzf-answers', answers, '--fzf-action']
            NAMESPACE['main'](args + [action, 'codex', key])
            NAMESPACE['main'](args + ['become', 'codex', key])
            assert capsys.readouterr().out == 'abort'
        NAMESPACE['main'](['--fzf-state', state, '--fzf-new'])
        assert capsys.readouterr().out == 'abort'


def test_starting_actions_share_their_row_with_a_tmux_variant():
    tail = ['Copy', 'Copy last message', 'Copy messages', 'Copy session ID', 'Print', 'Print last message']
    # each right after the action it is the variant of, which the row starts with
    assert session_choices(False, False, tmux=True) == [
        'Resume', 'Resume with tmux', 'Fork', 'Fork with tmux'] + tail
    assert session_choices(True, True, True, tmux=True) == [
        'Focus terminal', 'Connect', 'Send message', 'Fork', 'Fork with tmux', 'Take over',
        'Take over with tmux', 'Terminate'] + tail

    def cycles(command):
        return [command[position + 1] for position, part in enumerate(command) if part == '--cycle']

    assert cycles(session_question(False, False, tmux=True))[:2] == [
        'resume|resume-tmux', 'fork|fork-tmux']
    assert cycles(session_question(True, False, tmux=True))[:2] == [
        'fork|fork-tmux', 'takeover|takeover-tmux']
    # without tmux there is no variant, and no row to walk
    assert cycles(session_question(False, False)) == [
        'clipboard|clipboard-last|clipboard-messages|clipboard-id', 'print|print-last']
    # over ssh the agent would end with the connection: the rows start with tmux
    ssh = {'SSH_CONNECTION': '10.0.0.1 50000 10.0.0.2 22'}
    assert session_choices(False, False, tmux=True, environment=ssh) == [
        'Resume with tmux', 'Resume', 'Fork with tmux', 'Fork'] + tail
    assert cycles(session_question(True, False, tmux=True, environment=ssh))[:2] == [
        'fork-tmux|fork', 'takeover-tmux|takeover']
    # inside tmux it outlives the connection as it is, and without tmux there is none
    inside = dict(ssh, TMUX='/tmp/tmux-1000/default,1,0')
    assert session_choices(False, False, tmux=True, environment=inside)[:2] == [
        'Resume', 'Resume with tmux']
    assert session_choices(False, False, environment=ssh) == ['Resume', 'Fork'] + tail


def test_tmux_session_is_named_after_the_agent_and_the_project(tmp_path):
    name = NAMESPACE['tmux_session_name']
    repository = tmp_path / 'my.project'
    (repository / '.git').mkdir(parents=True)
    (repository / '.git' / 'HEAD').write_text('ref: refs/heads/main\n')
    (repository / 'src').mkdir()
    plain = tmp_path / 'some notes'
    plain.mkdir()
    free = lambda candidate: False
    # the repository the folder lies in; no dot, which tmux takes for a window
    assert name('claude', str(repository / 'src'), free) == 'claude-my-project'
    assert name('codex', str(plain), free) == 'codex-some-notes'
    assert name('claude', '/', free) == 'claude-root'
    # a number behind it while sessions of that name are there
    taken = {'claude-my-project', 'claude-my-project-2'}
    assert name('claude', str(repository), taken.__contains__) == 'claude-my-project-3'


def test_tmux_starts_the_agent_in_a_named_session(tmp_path):
    started = []

    class Started(Exception):
        pass

    def exec_on_tty(command, cwd=None):
        started.append((command, cwd))
        raise Started

    def run(command, **_):
        started.append((command, 'run'))
        return subprocess.CompletedProcess(command, 0)

    folder = str(tmp_path / 'project')
    os.mkdir(folder)
    patches = {'exec_on_tty': exec_on_tty, 'require': lambda command: command,
               'tmux_has_session': lambda name: False, 'muted': lambda message: None,
               'desktop_display': lambda: []}
    launch = NAMESPACE['launch']
    with patch.dict(NAMESPACE, patches), patch.object(subprocess, 'run', run):
        # as it is, on this terminal
        with patch.dict(os.environ, {}, clear=True):
            try:
                launch('claude', ['claude', '--resume', 'id'], folder)
            except Started:
                pass
            assert started.pop() == (['claude', '--resume', 'id'], folder)
            # in a session of its own, this terminal attached to it
            try:
                launch('claude', ['claude', '--resume', 'id'], folder, True)
            except Started:
                pass
            assert started == [(['tmux', 'new-session', '-s', 'claude-project', '-c', folder, '--',
                                 'claude', '--resume', 'id'], folder)]
        # inside tmux the session is made beside this one, and the client switched
        del started[:]
        with patch.dict(os.environ, {'TMUX': '/tmp/tmux-1000/default,1,0'}):
            try:
                launch('codex', ['codex', 'resume', 'id'], folder, True)
            except Started:
                pass
        assert started == [
            (['tmux', 'new-session', '-d', '-s', 'codex-project', '-c', folder, '--',
              'codex', 'resume', 'id'], 'run'),
            (['tmux', 'switch-client', '-t', '=codex-project'], None)]


def test_desktop_display_is_that_of_the_user_manager():
    def display(output, active=True):
        with patch.object(subprocess, 'run', lambda command, **_: subprocess.CompletedProcess(
                command, 0 if active or 'is-active' not in command else 3, output)):
            return NAMESPACE['desktop_display']()

    assert display('GNOME_SETUP_DISPLAY=:1\nDISPLAY=:0\nHOME=/home/me\nWAYLAND_DISPLAY=wayland-0\n') == [
        'DISPLAY=:0', 'WAYLAND_DISPLAY=wayland-0']
    assert display('HOME=/home/me\nXAUTHORITY=/run/auth\nWAYLAND_DISPLAY=\n') == []
    # kept by the manager after a logout
    assert display('WAYLAND_DISPLAY=wayland-0\n', active=False) == []
    with patch.object(subprocess, 'run', side_effect=FileNotFoundError):
        assert NAMESPACE['desktop_display']() == []


@pytest.mark.skipif(not shutil.which('tmux'), reason='needs tmux')
def test_copying_in_tmux_reaches_the_desktop_and_leaves_no_buffer(tmp_path):
    def tmux(*arguments, **options):
        environ = {name: value for name, value in os.environ.items() if name not in ('TMUX', 'TMUX_PANE')}
        return subprocess.run(['tmux', '-S', str(tmp_path / 'socket'), '-f', '/dev/null', *arguments],
                              env=dict(environ, SSH_CONNECTION='a 1 b 22', SSH_TTY='/dev/pts/5',
                                       PATH=f'{tmp_path}:{os.environ["PATH"]}'),
                              check=True, capture_output=True, text=True, **options).stdout

    desktop = tmp_path / 'desktop'
    desktop.touch()
    systemctl = tmp_path / 'systemctl'
    # another client loads a buffer while the hook asks for the desktop
    systemctl.write_text(f'#!/bin/sh\n[ -e {tmp_path}/late ] && tmux set-buffer late\n[ -e {desktop} ]\n')
    systemctl.chmod(0o755)
    # stands in for the agent: notes its environment, then loads a buffer when told to
    agent = ['sh', '-c', 'env > "$0"; while read -r line; do printf %s "$line" | tmux load-buffer $line;'
             ' tmux wait-for -S done; done', str(tmp_path / 'environ')]
    wrap = NAMESPACE['tmux_clipboard']
    with patch.dict(NAMESPACE, {'desktop_display': lambda: []}):
        assert wrap('plain', agent) == (agent, [])
    with patch.dict(NAMESPACE, {'desktop_display': lambda: ['WAYLAND_DISPLAY=wayland-7']}):
        command, setup = wrap('agent', agent)
    try:
        tmux('new-session', '-d', '-s', 'agent', '--', *command, *setup)

        def copy(session, arguments):
            tmux('send-keys', '-t', f'={session}:', '--', arguments, 'Enter')
            tmux('wait-for', 'done', timeout=10)
            return tmux('list-buffers', '-F', '#{buffer_sample}').splitlines()

        assert copy('agent', '-w -') == []
        environ = (tmp_path / 'environ').read_text().splitlines()
        assert 'WAYLAND_DISPLAY=wayland-7' in environ
        assert not [line for line in environ if line.startswith('SSH_') and 'AUTH' not in line]
        (tmp_path / 'late').touch()
        assert copy('agent', '-w -') == ['late']
        (tmp_path / 'late').unlink()
        tmux('delete-buffer')
        # a buffer that is not on its way to the clipboard stays
        assert copy('agent', '-') == ['-']
        # so does any once the desktop is gone, and those of other panes and sessions
        desktop.unlink()
        assert copy('agent', '-w -') == ['-w -', '-']
        desktop.touch()
        tmux('split-window', '-t', '=agent:', '--', *agent[:-1], '/dev/null')
        assert copy('agent', '-w -') == ['-w -', '-w -', '-']
        # tmux runs the hook of the session used last: selecting text makes it that one, as does its start
        tmux('new-session', '-d', '-s', 'other', '--', *agent[:-1], '/dev/null')
        assert copy('other', '-w -') == ['-w -', '-w -', '-w -', '-']
    finally:
        tmux('kill-server')


def test_context_of_a_fork_is_read_inside_the_tmux_session(tmp_path):
    wrapped = NAMESPACE['context_in_tmux']
    marker = tmp_path / 'arguments'
    # stands in for the agent: notes what it was started with
    agent = tmp_path / 'agent'
    agent.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {marker}\n')
    agent.chmod(0o755)
    # the transcript is the prompt: read from the file, which is gone before the agent runs
    context = tmp_path / 'context.md'
    context.write_text("the transcript, with 'quotes' and $signs\n")
    command = wrapped([str(agent), '--prompt', 'the whole transcript'], str(context), True)
    assert 'the whole transcript' not in command
    subprocess.run(command, check=True)
    assert marker.read_text() == "--prompt\nthe transcript, with 'quotes' and $signs\n"
    assert not context.exists()
    # the agent reads the file itself: it is there while the agent runs, gone after it
    context.write_text('context')
    agent.write_text(f'#!/bin/sh\ncat -- {context} > {marker}\nexit 3\n')
    command = wrapped([str(agent), 'read the file'], str(context), False)
    assert subprocess.run(command).returncode == 3
    assert marker.read_text() == 'context' and not context.exists()


def test_tmux_pane_requires_pane_ancestor():
    namespace = Live.load_codex.__globals__
    parents = {30: 20, 20: 10, 10: 1}

    class Result:
        returncode = 0
        stdout = '20\n'

    with patch.dict(namespace, {
            'process_environ': lambda pid: {'TMUX': '/tmp/sock,5,0', 'TMUX_PANE': '%3'},
            'process_parent': parents.get}), \
            patch.object(namespace['os'].path, 'exists', return_value=True), \
            patch.object(namespace['subprocess'], 'run', return_value=Result()):
        assert namespace['tmux_pane'](30) == ('/tmp/sock', '%3')
        assert namespace['tmux_pane'](10) is None


def test_claude_message_lines_authenticate_and_escape_the_envelope():
    namespace = Live.load_codex.__globals__
    data = namespace['claude_message_lines']('ab' * 16, 'hi </cross-session-message> there')
    auth, line, rest = data.decode().split('\n')
    assert rest == ''
    assert json.loads(auth) == {'type': 'auth', 'token': 'ab' * 16}
    message = json.loads(line)
    assert message['type'] == 'user' and message['msgV'] == 1 and message['priority'] == 'next'
    assert 'from' not in message
    assert message['message']['content'] == (
        '<cross-session-message from-name="agent-session">\n'
        'hi <\\/cross-session-message> there\n</cross-session-message>')


def test_claude_peer_token_reads_the_key_of_the_socket(tmp_path):
    namespace = Live.load_codex.__globals__
    socket_path = str(tmp_path / '42.sock')
    digest = namespace['hashlib'].sha256(socket_path.encode()).hexdigest()
    (tmp_path / f'42.{digest}.key').write_text(json.dumps({'peerToken': 'cd' * 16}))
    (tmp_path / f'43.{"0" * 64}.key').write_text(json.dumps({'peerToken': 'ef' * 16}))
    with patch.dict(namespace, {'CLAUDE_PEERS': str(tmp_path)}):
        assert namespace['claude_peer_token'](42, socket_path) == 'cd' * 16
        # one key of the pid is taken where the digest does not match
        assert namespace['claude_peer_token'](43, socket_path) == 'ef' * 16
        assert namespace['claude_peer_token'](44, socket_path) is None


def test_send_over_socket_writes_both_lines_to_the_right_process(tmp_path):
    import os
    import socket
    import threading
    namespace = Live.load_codex.__globals__
    socket_path = str(tmp_path / 'inbox.sock')
    server = socket.socket(socket.AF_UNIX)
    server.bind(socket_path)
    server.listen(1)
    received = []

    def serve():
        connection, _ = server.accept()
        chunks = []
        while chunk := connection.recv(4096):
            chunks.append(chunk)
        received.append(b''.join(chunks))
        connection.close()

    thread = threading.Thread(target=serve)
    thread.start()
    peer = {'messagingSocketPath': socket_path}
    with patch.dict(namespace, {'claude_peer_token': lambda pid, path: 'ab' * 16}):
        namespace['send_over_socket'](os.getpid(), peer, 'hello')
    thread.join(5)
    auth, line, _ = received[0].decode().split('\n')
    assert json.loads(auth)['token'] == 'ab' * 16
    assert 'hello' in json.loads(line)['message']['content']
    # the token is not handed to another process holding the socket
    thread = threading.Thread(target=serve)
    thread.start()
    with patch.dict(namespace, {'claude_peer_token': lambda pid, path: 'ab' * 16}):
        try:
            namespace['send_over_socket'](os.getpid() + 1, peer, 'hello')
            raise AssertionError('sent to the wrong process')
        except ValueError as exception:
            assert 'not by' in str(exception)
    thread.join(5)
    assert received[1] == b''
    server.close()


def test_claude_message_lines_counts_utf16_units():
    import pytest
    namespace = Live.load_codex.__globals__
    limit = namespace['CLAUDE_INBOX_MAX_CHARS']
    namespace['claude_message_lines']('ab' * 16, '\U0001F600' * (limit // 4))
    with pytest.raises(SystemExit):
        namespace['claude_message_lines']('ab' * 16, '\U0001F600' * (limit // 2))


def session_meta(source='exec'):
    return {'type': 'session_meta', 'payload': {'cwd': '/work', 'source': source}}


def user_message(text):
    return message('UserMessage', content=[{'type': 'text', 'text': text}])


def codex_sessions(tmp_path, sessions):
    """Writes codex sessions, each a name with its records and its age in
    hours, and returns what agent-session is to be patched with to see them."""
    folder = tmp_path / 'codex' / 'sessions'
    folder.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for name, (records, hours) in sessions.items():
        rollout = folder / f'rollout-{name}.jsonl'
        rollout.write_text(''.join(json.dumps(record, separators=(',', ':')) + '\n'
                                   for record in records))
        os.utime(rollout, (now - hours * 3600, now - hours * 3600))
    cache = tmp_path / 'cache'
    return {'CODEX_HOME': str(tmp_path / 'codex'), 'CODEX_SESSIONS': str(folder),
            'CACHE_FOLDER': str(cache), 'INDEX_FILE': str(cache / 'index.sqlite')}


class OpenSessions:
    """Stands in for Live: the sessions open in a running agent."""

    def __init__(self, *paths):
        self.paths = paths

    def files(self, agents):
        return [NAMESPACE['file_candidate']('codex', str(path)) for path in self.paths]


def listed(tmp_path, sessions, live=(), **settings):
    with patch.dict(NAMESPACE, codex_sessions(tmp_path, sessions)):
        options = NAMESPACE['Options']()
        options.agents = ['codex']
        for name, value in settings.items():
            setattr(options, name, value)
        folder = tmp_path / 'codex' / 'sessions'
        rows = NAMESPACE['collect'](
            options, OpenSessions(*(folder / f'rollout-{name}.jsonl' for name in live)),
            NAMESPACE['Index']())
    return [row['id'] for row in rows]


REVIEW_MODE = message('EnteredReviewMode', target={'type': 'uncommittedChanges'})
REVIEW = [session_meta(), REVIEW_MODE, user_message('Review the current code changes')]
# the event of older versions, after the context as an item for the model
REVIEW_OLD = [session_meta(),
              response('message', role='user', content=[
                  {'type': 'input_text', 'text': '<environment_context>'}]),
              event('entered_review_mode', target={'type': 'uncommittedChanges'}),
              event('user_message', message='Review the current code changes')]
WORK = [session_meta('cli'), user_message('fix the bug')]
# a review in the interactive codex, and one asked for after something was said
# - as an event or, in the first shape of all, as an item for the model - are
# parts of a session to work in
INTERACTIVE = [session_meta('cli'), REVIEW_MODE, user_message('now fix what you found')]
REVIEWED = [session_meta(), user_message('fix the bug'), REVIEW_MODE]
REVIEWED_ITEMS = [session_meta(),
                  response('message', role='user', content=[
                      {'type': 'input_text', 'text': 'fix the bug'}]),
                  event('entered_review_mode', target={'type': 'uncommittedChanges'})]


def test_review_sessions_are_those_codex_exec_starts_in_review_mode(tmp_path):
    sessions = {'review': (REVIEW, 1), 'old': (REVIEW_OLD, 2), 'work': (WORK, 3),
                'interactive': (INTERACTIVE, 4), 'reviewed': (REVIEWED, 5),
                'items': (REVIEWED_ITEMS, 6)}
    assert listed(tmp_path, sessions, show='all') == [
        'review', 'old', 'work', 'interactive', 'reviewed', 'items']
    assert listed(tmp_path, sessions, show='recent') == [
        'work', 'interactive', 'reviewed', 'items']


def test_recent_lists_the_open_sessions_and_those_of_the_last_hours(tmp_path):
    sessions = {'new': (WORK, 1), 'open': (WORK, 100), 'old': (WORK, 30), 'review': (REVIEW, 2),
                'open-review': (REVIEW, 3)}
    live = ('open', 'new', 'open-review')
    assert listed(tmp_path, sessions, live, show='recent') == ['new', 'open']
    assert listed(tmp_path, sessions, live, show='open') == ['open', 'new']
    assert listed(tmp_path, sessions, live, show='recent', reviews=True) == [
        'new', 'review', 'open-review', 'open']
    assert listed(tmp_path, sessions, live, show='open', reviews=True) == [
        'open', 'new', 'open-review']
    # a search finds the review sessions as well
    assert listed(tmp_path, sessions, live, show='recent', igrep='review the') == [
        'review', 'open-review']
    assert listed(tmp_path, sessions, live, show='open', grep='code changes') == ['open-review']
    assert listed(tmp_path, sessions, live) == ['new', 'review', 'open-review', 'old', 'open']


def test_recent_hides_only_empty_sessions_older_than_an_hour(tmp_path):
    empty = [session_meta('cli')]
    reply = message('AgentMessage', content=[{'type': 'text', 'text': 'hello'}])
    sessions = {'new': (empty, 0.5), 'hour': (empty, 1), 'older': (empty, 1.01),
                'untitled': (empty + [reply], 2), 'open': (empty, 30)}
    live = ('new', 'older', 'open')
    with patch.object(time, 'time', return_value=int(time.time())):
        assert listed(tmp_path, sessions, live, show='recent') == ['new', 'hour', 'untitled']
        assert listed(tmp_path, sessions, live, show='open') == list(live)
        assert listed(tmp_path, sessions, live, show='all') == list(sessions)


def test_tab_walks_what_is_listed_and_the_age_window_is_the_one_of_all(tmp_path):
    def walk(folder):
        options = NAMESPACE['Options']()
        options.launch_directory = options.current_directory = str(folder)
        options.settle('recent')
        state_file = str(tmp_path / 'state')
        seen = []
        for action in ('cycle-show', 'cycle-show', 'cycle-show', 'cycle-show', 'cycle-days'):
            NAMESPACE['picker_state_action'](options, state_file, action, [])
            options = NAMESPACE['Options']()
            options.read_state(state_file)
            seen.append((options.show, options.days))
        return seen

    plain = tmp_path / 'plain'
    plain.mkdir()
    assert walk(plain) == [('all', 7), ('open', 7), ('recent', 7), ('all', 7), ('all', 30)]
    # inside a repository its sessions come after the recent ones
    repository = tmp_path / 'repository'
    (repository / '.git').mkdir(parents=True)
    (repository / '.git' / 'HEAD').write_text('ref: refs/heads/main\n')
    assert walk(repository) == [('repo', 7), ('all', 7), ('open', 7), ('recent', 7), ('all', 30)]


def test_prompt_names_what_is_listed():
    def prompt(show, reviews=False):
        options = NAMESPACE['Options']()
        options.show = show
        options.reviews = reviews
        return NAMESPACE['ANSI_PATTERN'].sub('', NAMESPACE['fzf_prompt'](options))

    assert prompt('recent') == 'recent all > '
    assert prompt('open') == 'open all > '
    assert prompt('all') == 'all 7d > '
    assert prompt('recent', True) == 'recent +reviews all > '
    assert prompt('all', True) == 'all 7d > '


def preview_key(tmp_path, row, width):
    import shlex
    command = NAMESPACE['preview_key_command'](str(tmp_path / 'state'))
    command = command.replace('{2}', shlex.quote(row[0])).replace('{3}', shlex.quote(row[1]))
    return subprocess.check_output(['sh', '-c', command], text=True,
                                   env=dict(os.environ, FZF_PREVIEW_COLUMNS=width))


def test_preview_identity_and_recovery(tmp_path):
    a = ('claude', "/a b/it's here")
    b = ('codex', '/c')
    first = preview_key(tmp_path, a, '56')
    other = preview_key(tmp_path, b, '56')
    assert first and first != other
    assert first == preview_key(tmp_path, a, '56')
    assert first != preview_key(tmp_path, a, '70')
    assert preview_key(tmp_path, ('folder', '/home'), '56') == ''
    requests = []
    with patch.dict(NAMESPACE, {'fzf_request': lambda port, action: requests.append((port, action))}):
        NAMESPACE['retry_preview'](str(tmp_path / 'state'), 1234, a[1])
    assert requests == [(1234, 'trigger(focus)')]
    assert first != preview_key(tmp_path, a, '56')
    assert other == preview_key(tmp_path, b, '56')


def test_copy_messages_in_fzf(tmp_path):
    """Drive the action menu and nested picker with a private clipboard."""
    import pytest
    import shutil
    pexpect = pytest.importorskip('pexpect')
    if not shutil.which('fzf'):
        pytest.skip('fzf required')
    records = [session_meta('cli'), user_message('first message\nmore text'),
               message('AgentMessage', content=[{'type': 'text', 'text': 'skip this'}]),
               message('AgentMessage', content=[{'type': 'text', 'text': 'final reply\tend'}])]
    settings = codex_sessions(tmp_path, {'one': (records, 1)})
    root = Path(__file__).resolve().parents[1]
    script = shutil.copy(root / 'agent-session', tmp_path)
    lib = tmp_path / "lib/cli-helpers"
    lib.mkdir(parents=True)
    shutil.copy(root / "lib/cli-helpers/cli_log.py", lib)
    clip = tmp_path / 'clip'
    clip.write_text('#!/bin/sh\ncat > "$HOME/copied"\n')
    clip.chmod(0o755)
    copied = tmp_path / 'copied'
    answers = tmp_path / 'answers'
    for keys, expected in [('\t\x1b[B\t\r', 'first message\nmore text\n\nfinal reply\tend'),
                           ('\r', 'final reply\tend'), ('\x1b', None), ('\x03', None)]:
        child = pexpect.spawn(
            script, ['--fzf-answers', str(answers), '--fzf-action', 'ask', 'codex',
                     str(tmp_path / 'codex/sessions/rollout-one.jsonl')],
            env=dict(os.environ, HOME=str(tmp_path), CODEX_HOME=settings['CODEX_HOME'],
                     XDG_CACHE_HOME=str(tmp_path / 'cache'), PATH=str(root) + ':' + os.environ['PATH'],
                     TERM='xterm-256color', FZF_DEFAULT_OPTS='', FZF_DEFAULT_OPTS_FILE=''),
            encoding='utf-8', timeout=6, dimensions=(32, 132))
        try:
            child.expect_exact('Continue session')
            child.send('jj\t\t')
            child.expect_exact('Copy messages')
            child.send('\r')
            child.expect_exact('Copy messages >')
            child.expect_exact('final reply')
            child.send(keys)
            if keys == '\x1b':
                child.expect_exact('Continue session')
                child.send('\x1b')
            child.expect(pexpect.EOF)
        finally:
            child.close(force=True)
        assert child.exitstatus == 0
        if expected is not None:
            assert copied.read_text() == expected
            copied.unlink()
        else:
            assert not copied.exists()
        assert NAMESPACE['read_answers'](str(answers)) == (
            {'action': 'abort'} if keys == '\x03' else None)


def test_shared_session_preview_in_fzf(tmp_path):
    """Drive the actual picker bindings without a live watcher or session store."""
    import pytest
    import shutil
    pexpect = pytest.importorskip('pexpect')
    if not shutil.which('fzf'):
        pytest.skip('fzf required')
    picker = Path(__file__).resolve().parents[1] / 'fzf-with-header'
    (tmp_path / 'rows').write_text('NAME\tAGENT\tKEY\nfirst\tclaude\t/a b\n'
                                  'second\tcodex\t/c\nfolder\tfolder\t/home\n')
    starts = tmp_path / 'starts'
    state = str(tmp_path / 'state')
    child = pexpect.spawn(
        str(picker), ['--command', 'cat rows', '--delimiter', '\t', '--columns', '1',
                      '--preview-key-command', NAMESPACE['preview_key_command'](state),
                      '--preview-action', 'trigger(focus)', '--',
                      '--preview', 'echo "$FZF_PREVIEW_COLUMNS" {3} >> starts; echo showing-{3}',
                      '--preview-window', f"right,{NAMESPACE['PREVIEW_PERCENT']}%,wrap,follow",
                      '--bind', 'ctrl-r:reload-sync(cat rows)'],
        env=dict(os.environ, TERM='xterm-256color', TMPDIR=str(tmp_path),
                 FZF_DEFAULT_OPTS='', FZF_DEFAULT_OPTS_FILE=''),
        cwd=str(tmp_path), encoding='utf-8', timeout=5, dimensions=(32, 132))

    def shown(path):
        child.expect_exact('showing-' + path)

    try:
        shown('/a b')
        child.send('\x12')  # same session after a reload
        child.send('\x1b[A')
        shown('/c')
        child.send('\x10')  # hide, move, show
        child.send('\x1b[B')
        child.send('\x10')
        shown('/a b')
        child.send('\x12')
        child.send('\x07')  # change width, then resize the terminal
        shown('/a b')
        child.setwinsize(32, 165)
        shown('/a b')
        child.send('zzz')
        child.expect_exact('0/3')
        child.send('\x10')  # hide with no results and clear the query
        child.send('\x15')
        child.expect_exact('3/3')
        child.send('\x10')
        shown('/a b')
        child.send('folder')
        child.expect_exact('1/3')
        child.send('\x15')
        shown('/a b')
        child.send('\r')
        child.expect(pexpect.EOF)
    finally:
        child.close(force=True)
    widths, paths = zip(*(line.split(' ', 1) for line in starts.read_text().splitlines()))
    assert paths == ('/a b', '/c', '/a b', '/a b', '/a b', '/a b', '/a b')
    assert widths[0] == widths[1] == widths[2]
    assert len(set(widths[2:5])) == 3
    assert widths[4] == widths[5] == widths[6]


def claude_session(directory):
    return [{'type': 'user', 'cwd': directory, 'message': {'role': 'user', 'content': 'hello'}}]


def test_recent_lists_the_last_older_sessions_of_the_current_folder(tmp_path):
    projects = tmp_path / 'projects'
    now = time.time()
    # the hours ago each session was last written to, by its folder
    sessions = {'/work/here': {'new': 1, 'day': 30, 'week': 200, 'month': 700, 'year': 9000},
                '/work/other': {'elsewhere': 2, 'elsewhere-old': 30}}
    for directory, ages in sessions.items():
        folder = Path(NAMESPACE['claude_project_folder'](directory).replace(
            NAMESPACE['CLAUDE_PROJECTS'], str(projects)))
        folder.mkdir(parents=True)
        for name, hours in ages.items():
            path = folder / f'{name}.jsonl'
            path.write_text(''.join(json.dumps(record, separators=(',', ':')) + '\n'
                                    for record in claude_session(directory)))
            os.utime(path, (now - hours * 3600, now - hours * 3600))
        # A named session without a message must not take one of the three slots.
        if directory == '/work/here':
            empty = folder / 'empty.jsonl'
            empty.write_text('{"type":"metadata","cwd":"/work/here"}\n'
                             '{"type":"ai-title","aiTitle":"Named but empty"}\n')
            os.utime(empty, (now - 25 * 3600, now - 25 * 3600))
    cache = tmp_path / 'cache'

    def recent(**settings):
        options = NAMESPACE['Options']()
        options.agents = ['claude']
        options.show = 'recent'
        options.launch_directory = '/work/here'
        for name, value in settings.items():
            setattr(options, name, value)
        return [row['id'] for row in NAMESPACE['collect'](options, OpenSessions(),
                                                           NAMESPACE['Index']())]

    with patch.dict(NAMESPACE, {'CLAUDE_PROJECTS': str(projects), 'CACHE_FOLDER': str(cache),
                                'INDEX_FILE': str(cache / 'index.sqlite')}):
        # the three newest of the older ones of the folder, none of another folder
        assert recent() == ['new', 'elsewhere', 'day', 'week', 'month']
        # held to another folder, its older sessions are the ones
        assert recent(current_directory='/work/other', current_directory_only=True) == [
            'elsewhere', 'elsewhere-old']
        # the folders view lists every folder, with the older sessions of the one held to
        held = NAMESPACE['Options']()
        held.agents = ['claude']
        held.show = 'recent'
        held.launch_directory = '/work/here'
        held.current_directory = '/work/other'
        held.current_directory_only = True
        assert [row['id'] for row in NAMESPACE['collect'](
            held, OpenSessions(), NAMESPACE['Index'](), all_directories=True)] == [
                'new', 'elsewhere', 'elsewhere-old']
        # a count asked for holds for the older ones as well
        limited = NAMESPACE['Options']()
        limited.agents = ['claude']
        limited.show = 'recent'
        limited.launch_directory = '/work/here'
        assert [row['id'] for row in NAMESPACE['collect'](
            limited, OpenSessions(), NAMESPACE['Index'](), limit=3)] == ['new', 'elsewhere', 'day']
        # and they come before a session that is open, but was last active longer ago
        year = Path(NAMESPACE['claude_project_folder']('/work/here').replace(
            NAMESPACE['CLAUDE_PROJECTS'], str(projects))) / 'year.jsonl'
        still_open = OpenSessions()
        still_open.files = lambda agents: [NAMESPACE['file_candidate']('claude', str(year))]
        assert [row['id'] for row in NAMESPACE['collect'](
            limited, still_open, NAMESPACE['Index'](), limit=3)] == ['new', 'elsewhere', 'day']
        assert [row['id'] for row in NAMESPACE['collect'](
            limited, still_open, NAMESPACE['Index']())] == [
                'new', 'elsewhere', 'day', 'week', 'month', 'year']
        # all sessions are those of the age window, wherever they ran
        assert recent(show='all', days=2) == ['new', 'elsewhere', 'empty', 'day', 'elsewhere-old']
        # the sessions of the current folder stand out by their directory
        options = NAMESPACE['Options']()
        options.agents = ['claude']
        options.show = 'recent'
        options.launch_directory = '/work/here'
        rows = NAMESPACE['collect'](options, OpenSessions(), NAMESPACE['Index']())
        lines, _ = NAMESPACE['format_rows'](rows, Live([]), options)
        here = [NAMESPACE['C_DIRECTORY_HERE'] in line for line in lines[1:]]
        assert here == [row['cwd'] == '/work/here' for row in rows] == [
            True, False, True, True, True]
        # An archived older session leaves a place for the next one.
        with patch.dict(NAMESPACE, {'ARCHIVE_FILE': str(tmp_path / 'archive.sqlite')}):
            NAMESPACE['set_archived']('claude', 'day', True)
            assert recent() == ['new', 'elsewhere', 'week', 'month', 'year']


def test_directory_is_the_name_of_its_git_repository(tmp_path):
    def git_dir(path, common=None):
        path.mkdir(parents=True)
        (path / 'HEAD').write_text('ref: refs/heads/main\n')
        if common:
            (path / 'commondir').write_text(common + '\n')

    main = tmp_path / 'workspace' / 'project'
    git_dir(main / '.git')
    (main / 'src' / 'deep').mkdir(parents=True)
    # a linked worktree, in a folder named after its branch
    linked = tmp_path / 'worktrees' / 'project' / 'fix' / 'bug'
    (linked / 'lib').mkdir(parents=True)
    git_dir(main / '.git' / 'worktrees' / 'bug', '../..')
    (linked / '.git').write_text(f"gitdir: {main / '.git' / 'worktrees' / 'bug'}\n")
    # a submodule, its git dir in the one of its parent
    module = main / 'vendor' / 'module'
    module.mkdir(parents=True)
    git_dir(main / '.git' / 'modules' / 'module')
    (module / '.git').write_text('gitdir: ../../.git/modules/module\n')
    plain = tmp_path / 'notes'
    plain.mkdir()

    project = NAMESPACE['git_project']
    assert project(str(main)) == ('project', False)
    assert project(str(main / 'src' / 'deep')) == ('project', False)
    assert project(str(linked)) == ('project', True)
    assert project(str(linked / 'lib')) == ('project', True)
    assert project(str(module)) == ('module', False)
    assert project(str(plain)) == (None, False)
    assert project(str(tmp_path / 'gone' / 'folder')) == (None, False)
    # a folder of a repository that is gone has the repository it lay in
    assert project(str(main / 'gone' / 'folder')) == ('project', False)
    # a link into a repository is where it leads to
    (tmp_path / 'link').symlink_to(main / 'src')
    (tmp_path / 'root-link').symlink_to(main)
    assert project(str(tmp_path / 'link')) == ('project', False)
    assert project(str(tmp_path / 'root-link' / 'src')) == ('project', False)
    assert project(str(tmp_path / 'root-link')) == ('project', False)
    cwd = NAMESPACE['format_cwd']
    assert cwd(str(main / 'src')) == 'project'
    assert cwd(str(linked)) == 'project*'
    assert cwd(str(plain)) == NAMESPACE['shorten_path'](NAMESPACE['display_path'](str(plain)), 35)


def test_shorten_uses_one_ellipsis_only_when_truncated():
    shorten = NAMESPACE['shorten']
    for ending in ('…', '...', '… ', '... ', '… ... '):
        prefix = 'Disconnecting' + ending
        assert shorten(prefix + 'Wi-Fi', len(prefix) + 1) == 'Disconnecting…'
        assert shorten(prefix, len(prefix)) == prefix
    assert shorten('abc...def', 5) == 'abc…'
    assert shorten('abc…defgh', 7) == 'abc…de…'
    assert shorten('東京abc', 4) == '東…'
    assert shorten('東京', 4) == '東京'
    assert shorten('abc', 1) == '…'
    assert shorten('abc', 0) == ''


def test_picker_shortens_a_long_title(tmp_path):
    long_title = 'a title that goes on and on, far beyond what the list has room for'
    row = {'agent': 'claude', 'id': 'one', 'cwd': '/work/here', 'mtime': time.time() - 120,
           'display_title': long_title, 'prompt': 'hello'}
    options = NAMESPACE['Options']()
    lines, _ = NAMESPACE['format_rows']([row], Live([]), options)
    title = NAMESPACE['shorten'](long_title, NAMESPACE['FZF_TITLE_MAX_WIDTH'])
    assert len(title) == 36 and title.endswith('…')
    assert title in lines[1] and long_title not in lines[1]
    # the directory follows the title after two blanks
    assert lines[0].index('DIRECTORY') == lines[0].index('TITLE') + 36 + 2


def fitted(width, titles, **settings):
    """The lines of the picker for a list of this width, colors taken out."""
    rows = [{'agent': 'claude', 'id': str(number), 'cwd': f'/work/folder-{number}',
             'mtime': time.time() - 120, 'display_title': title, 'prompt': 'hello'}
            for number, title in enumerate(titles)]
    options = NAMESPACE['Options']()
    options.width = width
    for name, value in settings.items():
        setattr(options, name, value)
    lines, _ = NAMESPACE['format_rows'](rows, Live([]), options)
    return [re.sub(r'\x1b\[[0-9;]*m', '', line) for line in lines]


def test_age_shows_only_the_largest_unit():
    now = time.time()
    rows = [dict(agent='codex', id=str(age), cwd='/work', mtime=now - age,
                 display_title='Example', prompt='Hello')
            for age in (42, 119, 7199, 172799, 13 * 86400)]
    options = NAMESPACE['Options']()
    with patch.object(time, 'time', return_value=now):
        for options.print in (True, False):
            lines, _ = NAMESPACE['format_rows'](rows, Live([]), options)
            ages = [NAMESPACE['ANSI_PATTERN'].sub('', line).split()[1] for line in lines[1:]]
            assert ages == ['42s' if options.print else '1m', '1m', '1h', '1d', '1w']


def test_waiting_keyboard_aligns_with_all_states_and_the_header():
    live = Live([])
    rows = []
    for state in ('waiting', 'working', 'open', None):
        if state:
            live.state['codex', state] = state
        rows.append(dict(agent='codex', id=state, cwd=os.getcwd(), mtime=time.time() - 120,
                         display_title='Example', prompt='Hello'))
    options = NAMESPACE['Options']()
    options.prompt_column = True
    width = NAMESPACE['visible_width']
    for options.print in (True, False):
        lines, _ = NAMESPACE['format_rows'](rows, live, options)
        assert NAMESPACE['C_LIVE_WAITING'] + '⌨︎' in lines[1]
        for column, value in [('AGE', '2m'), ('TITLE', 'Example'), ('PROMPT', 'Hello')]:
            assert {width(line.split(value)[0]) for line in lines[1:]} == {lines[0].rindex(column)}


def test_title_takes_the_room_the_list_has_left():
    long_title = 'a title that goes on and on, far beyond what a narrow list has room for'
    titles = ['short', long_title]
    # a narrow list: every row ends where the list does, the long title cut
    lines = fitted(60, titles)
    assert [len(line) for line in lines[1:]] == [60, 60]
    assert '…  /work/folder-1' in lines[2] and 'short ' in lines[1]
    assert lines[0].index('DIRECTORY') == lines[1].index('/work/folder-0')
    # it grows with the list
    wider = fitted(80, titles)
    assert [len(line) for line in wider[1:]] == [80, 80]
    # The wider cut lands on a space. Keep the padding after the ellipsis.
    assert 'far beyond what a…   /work/folder-1' in wider[2]
    assert wider[2].index('/work/folder-1') == lines[2].index('/work/folder-1') + 20
    # up to the longest title, and no further
    assert fitted(200, titles) == fitted(300, titles)
    assert long_title + '  /work/folder-1' in fitted(200, titles)[2]
    # a list too narrow for all columns leaves the title a few words
    narrow = fitted(20, titles)
    assert 'a title tha…  /work/folder-1' in narrow[2]
    # the prompt column takes its share first
    with_prompt = fitted(80, titles, prompt_column=True)
    assert [len(line) for line in with_prompt[1:]] == [80, 80]
    # without a width the title has its fixed limit, and --print its own
    assert fitted(None, titles) == fitted(0, titles)
    assert fitted(60, titles, print=True) == fitted(None, titles, print=True)


def test_list_is_made_again_for_another_width(tmp_path):
    state_file = str(tmp_path / 'state')
    command = NAMESPACE['list_fit'](state_file, 'reload(list)')
    script = command[len('transform') + 1:-1]

    def fit(columns, preview=None):
        environment = {'PATH': os.environ['PATH'], 'FZF_COLUMNS': columns}
        if preview is not None:
            environment['FZF_PREVIEW_COLUMNS'] = preview
        output = subprocess.run(['sh', '-c', script], capture_output=True, text=True,
                                check=True, env=environment).stdout.strip()
        with patch.dict(os.environ, environment, clear=True):
            # the list command measures the same width as the fit
            assert NAMESPACE['measured_width']() == (NAMESPACE['read_width'](state_file)
                                                     if columns != '0' else None)
        return output, NAMESPACE['read_width'](state_file)

    # fzf has no size while it starts: nothing is noted, nothing is done
    assert fit('0') == ('', None)
    assert fit('200', '116') == ('reload(list)', 79)
    # the same width again: the list stays
    assert fit('200', '116') == ('', 79)
    # the preview wider, hidden, and the terminal resized
    assert fit('200', '136') == ('reload(list)', 59)
    assert fit('200') == ('reload(list)', 199)
    assert fit('160') == ('reload(list)', 159)
    assert fit('160') == ('', 159)
    # a list command notes the width it made its list for, so the fit that
    # follows finds nothing to do
    with patch.dict(os.environ, {'FZF_COLUMNS': '150', 'FZF_PREVIEW_COLUMNS': '86'}):
        assert NAMESPACE['list_width'](state_file) == 59
    assert fit('150', '86') == ('', 59)
    # outside of fzf - the watcher - the width is the one noted
    with patch.dict(os.environ, {}, clear=True):
        assert NAMESPACE['list_width'](state_file) == 59


def test_list_made_again_searches_for_the_query_typed_by_now(tmp_path, capsys):
    sessions = {'bug': (WORK, 1),
                'docs': ([session_meta('cli'), user_message('write the docs')], 2)}
    state_file = str(tmp_path / 'state')
    refit = NAMESPACE['list_command'](NAMESPACE['Options'](), state_file, refit=True)
    assert '--fzf-refit-list' in refit and refit.endswith(' --')
    with patch.dict(NAMESPACE, codex_sessions(tmp_path, sessions)), \
            patch.dict(os.environ, {'FZF_COLUMNS': '120'}):
        options = NAMESPACE['Options']()
        options.agents = ['codex']
        options.show = 'all'
        options.view = 'search'
        # the search still waited for the typing to pause when the list got
        # another width: the state has the search before it
        options.igrep = 'bug'
        options.write_state(state_file)
        NAMESPACE['picker_state_action'](options, state_file, 'refit-list', ['docs'])
        found = capsys.readouterr().out
        assert 'write the docs' in found and 'fix the bug' not in found
        latest = NAMESPACE['Options']()
        latest.read_state(state_file)
        assert latest.igrep == 'docs'
        # in the sessions the query only filters what is listed
        options.view = 'sessions'
        options.igrep = ''
        options.write_state(state_file)
        NAMESPACE['picker_state_action'](options, state_file, 'refit-list', ['docs'])
        found = capsys.readouterr().out
        assert 'write the docs' in found and 'fix the bug' in found


def test_picker_highlight_falls_back_when_fzf_rejects_styling():
    ok = subprocess.CompletedProcess([], 0)
    unsupported = subprocess.CompletedProcess([], 2)
    with patch.dict(NAMESPACE, {'require': lambda command: command}), \
            patch.object(subprocess, 'run', side_effect=[ok, unsupported, ok, unsupported, unsupported]):
        style = NAMESPACE['picker_highlight']()
        assert '--highlight-line' in style and 'strip' in style[style.index('--color') + 1]
        assert 'fg+:regular' in style[-1] and 'hl+:regular' in style[-1]
        assert 'bold' not in style[-1]
        fallback = NAMESPACE['picker_highlight']()
        assert '--highlight-line' in fallback
        assert 'strip' not in ' '.join(fallback) and 'underline' in fallback[-1]
        assert NAMESPACE['picker_highlight']() == fallback[1:]


def test_sessions_of_the_current_folder_have_a_background_over_the_whole_row():
    rows = [{'agent': 'claude', 'id': str(number), 'cwd': cwd, 'mtime': time.time() - 120,
             'display_title': title, 'prompt': 'hello'}
            for number, (cwd, title) in enumerate((
                ('/work/here', 'short'), ('/work/somewhere/else', 'a longer title than that')))]
    options = NAMESPACE['Options']()
    options.launch_directory = '/work/here'
    background, reset = NAMESPACE['C_ROW_HERE'], NAMESPACE['C_RESET']
    plain = lambda line: re.sub(r'\x1b\[[0-9;]*m', '', line)
    for width, expected in ((None, None), (70, 70)):
        options.width = width
        header, here, other = NAMESPACE['format_rows'](rows, Live([]), options)[0]
        assert background not in other and background not in header
        # from the first column to the last one of the list, or of the longest row
        assert here.startswith(background) and here.endswith(reset)
        assert len(plain(here)) == (expected or len(plain(other)))
        # no color of the row ends the background before the row does
        assert all(part.startswith(background) for part in here[:-len(reset)].split(reset)[1:])


def test_repo_lists_the_sessions_of_the_repository_and_its_worktrees(tmp_path):
    workspace = tmp_path / 'workspace'
    mirror = tmp_path / 'workspace.worktree'
    projects = tmp_path / 'projects'
    main = workspace / 'team' / 'project'
    (main / '.git' / 'worktrees' / 'geo').mkdir(parents=True)
    (main / '.git' / 'HEAD').write_text('ref: refs/heads/main\n')
    (main / 'src').mkdir()
    # a worktree where git-worktree puts them, its branch with a slash
    linked = mirror / 'team' / 'project' / 'feat' / 'geo'
    linked.mkdir(parents=True)
    (main / '.git' / 'worktrees' / 'geo' / 'HEAD').write_text('ref: refs/heads/feat/geo\n')
    (main / '.git' / 'worktrees' / 'geo' / 'commondir').write_text('../..\n')
    (main / '.git' / 'worktrees' / 'geo' / 'gitdir').write_text(f"{linked / '.git'}\n")
    (linked / '.git').write_text(f"gitdir: {main / '.git' / 'worktrees' / 'geo'}\n")
    # one that was removed since, and one git knows somewhere else
    removed = mirror / 'team' / 'project' / 'fix' / 'gone'
    elsewhere = tmp_path / 'elsewhere' / 'tree'
    elsewhere.mkdir(parents=True)
    (main / '.git' / 'worktrees' / 'tree').mkdir()
    (main / '.git' / 'worktrees' / 'tree' / 'HEAD').write_text('ref: refs/heads/tree\n')
    (main / '.git' / 'worktrees' / 'tree' / 'commondir').write_text('../..\n')
    (main / '.git' / 'worktrees' / 'tree' / 'gitdir').write_text(f"{elsewhere / '.git'}\n")
    (elsewhere / '.git').write_text(f"gitdir: {main / '.git' / 'worktrees' / 'tree'}\n")
    # another repository whose name starts the same, and one of another name
    for other in ('project-two', 'other'):
        (workspace / 'team' / other / '.git').mkdir(parents=True)
        (workspace / 'team' / other / '.git' / 'HEAD').write_text('ref: refs/heads/main\n')
    sessions = {'main': main, 'sub': main / 'src', 'linked': linked, 'removed': removed,
                'removed-sub': removed / 'web', 'elsewhere': elsewhere,
                'two': workspace / 'team' / 'project-two', 'other': workspace / 'team' / 'other'}
    patches = {'WORKSPACE': str(workspace), 'WORKSPACE_WORKTREE': str(mirror), 'HOME': str(tmp_path),
               'CLAUDE_PROJECTS': str(projects), 'CACHE_FOLDER': str(tmp_path / 'cache'),
               'INDEX_FILE': str(tmp_path / 'cache' / 'index.sqlite'), '_git_locations': {}}
    now = time.time()
    with patch.dict(NAMESPACE, patches):
        for age, (name, directory) in enumerate(sessions.items(), start=1):
            folder = Path(NAMESPACE['claude_project_folder'](str(directory)))
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f'{name}.jsonl'
            path.write_text(''.join(json.dumps(record, separators=(',', ':')) + '\n'
                                    for record in claude_session(str(directory))))
            # years ago: there is no limit of age
            os.utime(path, (now - age * 9000 * 3600, now - age * 9000 * 3600))

        def listing(folder, **settings):
            options = NAMESPACE['Options']()
            options.agents = ['claude']
            options.show = 'repo'
            options.launch_directory = str(folder)
            for name, value in settings.items():
                setattr(options, name, value)
            rows = NAMESPACE['collect'](options, OpenSessions(), NAMESPACE['Index']())
            lines, _ = NAMESPACE['format_rows'](rows, Live([]), options)
            return [row['id'] for row in rows], [
                re.sub(r'\x1b\[[0-9;]*m', '', line).split()[-1] for line in lines[1:]]

        location = NAMESPACE['git_location']
        assert (location(str(removed)).root, location(str(removed)).worktree) == (str(main), 'fix/gone')
        assert location(str(removed / 'web')).worktree == 'fix/gone/web'
        assert location(str(linked)).worktree == 'feat/geo'
        assert location(str(elsewhere)).worktree == 'tree'
        expected = ['main', 'sub', 'linked', 'removed', 'removed-sub', 'elsewhere']
        names = ['project', 'project', 'feat/geo*', 'fix/gone*', 'fix/gone/web*', 'tree*']
        # from the main tree, from a folder in it, from a worktree: the same sessions
        for folder in (main, main / 'src', linked, elsewhere):
            assert listing(folder) == (expected, names)
        # a session of a folder entered through a link is found once it was read
        (tmp_path / 'link').symlink_to(main)
        folder = Path(NAMESPACE['claude_project_folder'](str(tmp_path / 'link')))
        folder.mkdir(parents=True)
        (folder / 'linked-in.jsonl').write_text(json.dumps(
            claude_session(str(tmp_path / 'link'))[0], separators=(',', ':')) + '\n')
        os.utime(folder / 'linked-in.jsonl', (now - 99000 * 3600, now - 99000 * 3600))
        assert listing(main)[0] == expected
        NAMESPACE['Index']().ensure(NAMESPACE['file_candidate']('claude', str(folder / 'linked-in.jsonl')))
        assert listing(main)[0] == expected + ['linked-in']
        (folder / 'linked-in.jsonl').unlink()
        # the worktrees of a bare repository are those of one repository
        bare = tmp_path / 'bare.git'
        trees = [tmp_path / 'trees' / name for name in ('one', 'two')]
        for tree in trees:
            git_dir = bare / 'worktrees' / tree.name
            git_dir.mkdir(parents=True)
            tree.mkdir(parents=True)
            (git_dir / 'HEAD').write_text('ref: refs/heads/main\n')
            (git_dir / 'commondir').write_text('../..\n')
            (git_dir / 'gitdir').write_text(f"{tree / '.git'}\n")
            (tree / '.git').write_text(f'gitdir: {git_dir}\n')
            folder = Path(NAMESPACE['claude_project_folder'](str(tree)))
            folder.mkdir(parents=True)
            (folder / f'bare-{tree.name}.jsonl').write_text(json.dumps(
                claude_session(str(tree))[0], separators=(',', ':')) + '\n')
        assert sorted(listing(trees[0])[0]) == ['bare-one', 'bare-two']
        assert NAMESPACE['git_project'](str(trees[1])) == ('two', True)
        # a submodule and a worktree of it share its git dir in the modules
        modules = main / '.git' / 'modules' / 'vendor'
        checkouts = [main / 'vendor', tmp_path / 'vendor-tree']
        for checkout, git_dir, common in ((checkouts[0], modules, None),
                                          (checkouts[1], modules / 'worktrees' / 'tree', '../..')):
            git_dir.mkdir(parents=True)
            checkout.mkdir(parents=True)
            (git_dir / 'HEAD').write_text('ref: refs/heads/main\n')
            if common:
                (git_dir / 'commondir').write_text(common + '\n')
                (git_dir / 'gitdir').write_text(f"{checkout / '.git'}\n")
            (checkout / '.git').write_text(f'gitdir: {git_dir}\n')
            folder = Path(NAMESPACE['claude_project_folder'](str(checkout)))
            folder.mkdir(parents=True)
            (folder / f'module-{checkout.name}.jsonl').write_text(json.dumps(
                claude_session(str(checkout))[0], separators=(',', ':')) + '\n')
        # from its worktree first, nothing read yet: the git dir names the main checkout
        (modules / 'config').write_text('[core]\n\tbare = false\n\tworktree = ../../../vendor\n')
        assert sorted(listing(checkouts[1])[0]) == ['module-vendor', 'module-vendor-tree']
        assert sorted(listing(checkouts[0])[0]) == ['module-vendor', 'module-vendor-tree']
        # and its sessions are none of the repository around it
        assert listing(main)[0] == expected
        # held to a folder of another repository, the sessions are the ones of that
        assert listing(main, current_directory=str(workspace / 'team' / 'other'),
                       current_directory_only=True)[0] == ['other']
        # outside of a repository there are none
        assert listing(tmp_path)[0] == []
        # elsewhere a removed worktree has the name of its repository
        assert NAMESPACE['format_cwd'](str(removed)) == 'project*'
        # the rows of the listing of a repository have no background
        options = NAMESPACE['Options']()
        options.agents = ['claude']
        options.launch_directory = str(main)
        for show, marked in (('repo', False), ('all', True)):
            options.show = show
            options.days = None
            rows = NAMESPACE['collect'](options, OpenSessions(), NAMESPACE['Index']())
            lines, _ = NAMESPACE['format_rows'](rows, Live([]), options)
            assert any(NAMESPACE['C_ROW_HERE'] in line for line in lines) == marked


def test_codex_sessions_without_a_thread_are_found_once_read(tmp_path):
    # no database of codex here: a rollout is only known by its file
    here = [session_meta('cli'), user_message('fix the bug')]
    for record in here:
        if record.get('type') == 'session_meta':
            record['payload']['cwd'] = '/work/here'
    sessions = {'old': (here, 9000)}
    with patch.dict(NAMESPACE, codex_sessions(tmp_path, sessions)):
        options = NAMESPACE['Options']()
        options.agents = ['codex']
        options.show = 'recent'
        options.launch_directory = '/work/here'
        collect = lambda: [row['id'] for row in NAMESPACE['collect'](
            options, OpenSessions(), NAMESPACE['Index']())]
        # not read yet, where it ran is not known
        assert collect() == []
        rollout = tmp_path / 'codex' / 'sessions' / 'rollout-old.jsonl'
        row = NAMESPACE['Index']().ensure(NAMESPACE['file_candidate']('codex', str(rollout)))
        assert row['cwd'] == '/work/here'
        assert len(collect()) == 1


def test_new_session_uses_launch_directory_and_filter_without_history(tmp_path, capsys):
    launched = []
    with patch.dict(NAMESPACE, {
            'CODEX_SESSIONS': str(tmp_path / 'missing'), 'APP_NAME': 'codex-session',
            'which': lambda name: name, 'launch': lambda *args: launched.append(args),
            'tty_run': lambda command: 'claude'}), patch.dict(os.environ, {}, clear=True):
        assert NAMESPACE['main'](['--new']) == 0
        assert launched.pop() == ('codex', ['codex'], os.getcwd(), False)
        assert NAMESPACE['main'](['-N', '-a', 'opencode']) == 0
        assert launched.pop() == ('opencode', ['opencode'], os.getcwd(), False)
        options = NAMESPACE['Options']()
        options.current_directory = str(tmp_path)
        options.current_directory_only = True
        state = str(tmp_path / 'state')
        options.write_state(state)
        NAMESPACE['main'](['--fzf-state', state, '--fzf-new'])
        assert capsys.readouterr().out.endswith('--new --no-tmux --agent claude)')
        with patch.dict(NAMESPACE, {'tty_run': lambda command: None}):
            NAMESPACE['main'](['--fzf-state', state, '--fzf-new'])
            assert not capsys.readouterr().out


def test_ssh_removes_focus_but_keeps_connections():
    for name in ('SSH_CONNECTION', 'SSH_CLIENT', 'SSH_TTY'):
        env = {name: 'set', 'TMUX': 'inside'}
        choices = session_choices(True, True, environment=env)
        assert 'Focus terminal' not in choices
        assert choices[0] == 'Connect'
        calls = []
        with patch.dict(os.environ, env, clear=True), patch.dict(NAMESPACE, {
                'tty_run': lambda cmd: calls.append(cmd), 'which': lambda cmd: None}):
            NAMESPACE['ask_session_action'](True, True, native='codex')
        assert 'native=Connect with codex' in calls[0]
        assert 'connect=Attach existing tmux pane' in calls[0]
        assert 'focus=Focus terminal' not in calls[0]


def test_new_and_native_rows_cycle_tmux_default_first():
    for env, default in [({}, False), ({'SSH_CONNECTION': 'remote'}, True),
                         ({'SSH_TTY': 'remote', 'TMUX': 'inside'}, False)]:
        calls = []

        def choose(command):
            calls.append(command)
            return command[command.index('--cycle') + 1].split('|')[0]

        with patch.dict(os.environ, env, clear=True), patch.dict(NAMESPACE, {
                'which': lambda name: name, 'tty_run': choose}):
            assert NAMESPACE['new_agent'](['codex'], picker=True) == ('codex', default)
            assert ('codex-tmux|codex' if default else 'codex|codex-tmux') in calls.pop()
            for agent in ('codex', 'claude'):
                choice = NAMESPACE['ask_session_action'](True, True, native=agent)
                assert choice == ('native-tmux' if default else 'native')
                command = calls.pop()
                assert ('native-tmux|native' if default else 'native|native-tmux') in command
                assert f'native-tmux=Connect with {agent} in tmux' in command
                assert 'connect=Attach existing tmux pane' in command


def test_native_picker_passes_explicit_tmux_choice_to_launch(tmp_path):
    live = Live([])
    session = ('codex', 'one')
    live.state[session] = 'open'
    live.pid[session] = 123
    live.servers[123] = '/test'
    view = {'id': 'one', 'cwd': str(tmp_path)}
    launches = []
    answer = str(tmp_path / 'answer')
    with patch.dict(os.environ, {'SSH_CLIENT': 'remote'}, clear=True), patch.dict(NAMESPACE, {
            'Live': lambda agents: live, 'which': lambda name: name, 'tmux_pane': lambda pid: None,
            'ensured_session': lambda *args: (None, None, view),
            'codex_endpoint': lambda *args: 'unix:///test',
            'launch': lambda *args: launches.append(args)}):
        for choice in ('native-tmux', 'native'):
            with patch.dict(NAMESPACE, {'tty_run': lambda command: choice}):
                NAMESPACE['session_ask']('codex', 'key', answer, os.getcwd())
            NAMESPACE['session_run']('codex', 'key', answer)
            assert launches.pop() == ('codex', ['codex', 'resume', '--remote', 'unix:///test',
                                                '-C', str(tmp_path), 'one'],
                                      str(tmp_path), choice == 'native-tmux')


def test_codex_send_targets_only_the_live_server_and_never_retries(tmp_path, capsys):
    import pytest
    settings = codex_sessions(tmp_path, {'one': (WORK, 1)})
    live = Live([])
    session = ('codex', 'one')
    live.state[session] = 'working'
    live.pid[session] = 123
    key = str(tmp_path / 'codex/sessions/rollout-one.jsonl')
    answer = str(tmp_path / 'answers')
    choices = []
    args = ['-a', 'codex', '--send', 'one', '-m', '-first\nsecond']
    with patch.dict(NAMESPACE, settings), patch.dict(NAMESPACE, {
            'Live': lambda agents: live, 'which': lambda name: name,
            'tty_run': lambda command: choices.append(command), 'tmux_pane': lambda pid: None}), \
            patch.object(subprocess, 'run') as run:
        NAMESPACE['session_ask']('codex', key, answer, os.getcwd())
        assert 'send=Send message' not in choices.pop()
        with pytest.raises(SystemExit):
            NAMESPACE['main'](args)
        run.assert_not_called()
        live.servers[123] = '/test'
        NAMESPACE['session_ask']('codex', key, answer, os.getcwd())
        assert 'send=Send message' in choices.pop()
        with patch.dict(NAMESPACE, {'codex_endpoint': lambda state, pid: 'unix://' + state.servers[pid]}):
            run.return_value = subprocess.CompletedProcess([], 0)
            assert NAMESPACE['main'](args) == 0
            assert run.call_args.args[0] == [
                'codex', 'queue', '--remote', 'unix:///test', '--thread', 'one', '--message=-first\nsecond']
            run.reset_mock()
            for text in ('  ', 'a\0b', 'x' * NAMESPACE['ARGUMENT_MAX_BYTES']):
                with pytest.raises(SystemExit):
                    NAMESPACE['main'](args[:-1] + [text])
            run.assert_not_called()
            run.side_effect = subprocess.TimeoutExpired(['codex'], 20)
            with pytest.raises(SystemExit):
                NAMESPACE['main'](args)
            assert 'may already be queued' in capsys.readouterr().err
            run.assert_called_once()


def test_direct_launches_honor_ssh_and_tmux_overrides(tmp_path):
    import pytest
    settings = codex_sessions(tmp_path, {'one': (WORK, 1)})
    launches = []

    def record(*args):
        launches.append(args[-1])

    settings.update({'which': lambda name: name, 'launch': record, 'resume_session': record,
                     'connect_native': record, 'ask_fork': record})
    with patch.dict(NAMESPACE, settings), patch.dict(os.environ, {'SSH_CLIENT': 'remote'}, clear=True):
        for action in ('--new', '--resume', '--connect', '--fork'):
            args = ['-a', 'codex', action] + ([] if action == '--new' else ['one'])
            for flags, expected in [([], True), (['--no-tmux'], False), (['--tmux'], True)]:
                NAMESPACE['main'](args + flags)
                assert launches.pop() is expected
        with pytest.raises(SystemExit):
            NAMESPACE['main'](['--new', '--tmux', '--no-tmux'])


def test_archive_is_local_persistent_and_only_filters_recent(tmp_path):
    settings = codex_sessions(tmp_path, {'one': (WORK, 1), 'two': (WORK, 2)})
    settings['ARCHIVE_FILE'] = str(tmp_path / 'state' / 'archive.sqlite')
    with patch.dict(NAMESPACE, settings):
        path = tmp_path / 'codex' / 'sessions' / 'rollout-one.jsonl'
        original = path.read_bytes()
        options = NAMESPACE['Options']()
        options.agents = ['codex']
        options.show = 'recent'
        state = str(tmp_path / 'picker')
        options.write_state(state)
        live = OpenSessions(path)
        index = NAMESPACE['Index']()

        def ids(show, limit=None):
            options.show = show
            return [r['id'] for r in NAMESPACE['collect'](options, live, index, limit)]

        main = NAMESPACE['main']
        main(['--fzf-state', state, '--fzf-archive', 'folder', str(tmp_path)])
        assert ids('recent') == ['one', 'two']
        main(['--fzf-state', state, '--fzf-archive', 'codex', str(path)])
        assert ids('recent', 1) == ['two']
        assert ids('all') == ['one', 'two']
        assert ids('open') == ['one']
        main(['--agent', 'codex', '--unarchive', 'one'])
        assert ids('recent') == ['one', 'two']
        main(['--agent', 'codex', '--archive', 'one'])
        main(['--fzf-state', state, '--fzf-unarchive', 'codex', str(path)])
        NAMESPACE['set_archived']('claude', 'one', True)
        assert ids('recent') == ['one', 'two']
        assert path.read_bytes() == original


def append_events(path, *events):
    with path.open('a') as log:
        for record in events:
            log.write(json.dumps(record, separators=(',', ':')) + '\n')


def test_delete_expires_on_new_codex_input_even_after_indexing(tmp_path):
    settings = codex_sessions(tmp_path, {'one': (WORK, 1)})
    settings['ARCHIVE_FILE'] = str(tmp_path / 'archive.sqlite')
    with patch.dict(NAMESPACE, settings):
        path = tmp_path / 'codex/sessions/rollout-one.jsonl'
        options = NAMESPACE['Options']()
        options.agents = ['codex']
        options.show = 'recent'
        state = str(tmp_path / 'picker')
        options.write_state(state)
        index = NAMESPACE['Index']()
        live = OpenSessions(path)

        def recent():
            return [r['id'] for r in NAMESPACE['collect'](options, live, index)]

        assert recent() == ['one']
        NAMESPACE['main'](['--fzf-state', state, '--fzf-archive', 'codex', str(path)])
        append_events(path, event('agent_message', message='still working'), event('task_complete'),
                      response('message', role='user', content='replayed history'))
        assert recent() == []
        # A repeated prompt still continues the conversation. Another picker
        # can read the entire turn before Recent refreshes.
        append_events(path, user_message('fix the bug'), event('agent_message', message='done'))
        index.ensure(NAMESPACE['file_candidate']('codex', str(path)))
        assert recent() == ['one']
        assert not NAMESPACE['archived_sessions']()
        NAMESPACE['main'](['--agent', 'codex', '--archive', 'one'])
        assert recent() == []
        append_events(path, event('user_message', message='new task'))
        assert recent() == ['one']


@pytest.mark.parametrize("record", [
    event('user_message', message='', images=['image']),
    message('UserMessage', content=[{'type': 'local_image', 'path': 'picture.png'}]),
])
def test_archived_codex_continues_with_an_image_only(tmp_path, record):
    settings = codex_sessions(tmp_path, {'one': (WORK, 1)})
    settings['ARCHIVE_FILE'] = str(tmp_path / 'archive.sqlite')
    with patch.dict(NAMESPACE, settings):
        options = NAMESPACE['Options']()
        options.agents = ['codex']
        options.show = 'recent'
        NAMESPACE['main'](['--agent', 'codex', '--archive', 'one'])
        append_events(tmp_path / 'codex/sessions/rollout-one.jsonl', record)
        rows = NAMESPACE['collect'](options, OpenSessions(), NAMESPACE['Index']())
        assert [row['id'] for row in rows] == ['one']


def test_archived_transcript_shrinks_then_grows_past_the_old_end(tmp_path):
    settings = codex_sessions(tmp_path, {'one': (WORK + [event('agent_message', message='x' * 2000)], 1)})
    settings['ARCHIVE_FILE'] = str(tmp_path / 'archive.sqlite')
    with patch.dict(NAMESPACE, settings):
        options = NAMESPACE['Options']()
        options.agents = ['codex']
        path = tmp_path / 'codex/sessions/rollout-one.jsonl'
        index = NAMESPACE['Index']()
        options.show = 'all'
        NAMESPACE['collect'](options, OpenSessions(), index)
        NAMESPACE['main'](['--agent', 'codex', '--archive', 'one'])
        old_size = path.stat().st_size
        path.write_text('')
        append_events(path, *WORK)
        NAMESPACE['collect'](options, OpenSessions(), index)
        options.show = 'recent'
        assert not NAMESPACE['collect'](options, OpenSessions(), index)
        append_events(path, user_message('next'))
        assert path.stat().st_size < old_size
        append_events(path, event('agent_message', message='y' * 3000))
        assert path.stat().st_size > old_size
        rows = NAMESPACE['collect'](options, OpenSessions(), index)
        assert [row['id'] for row in rows] == ['one']


def test_legacy_archive_keeps_its_cutoff_across_another_delete(tmp_path):
    settings = codex_sessions(tmp_path, {'one': (WORK, 1), 'two': (WORK, 2), 'three': (WORK, 3)})
    archive = tmp_path / 'archive.sqlite'
    settings['ARCHIVE_FILE'] = str(archive)
    with sqlite3.connect(archive) as db:
        db.execute('CREATE TABLE archived (agent TEXT, id TEXT, PRIMARY KEY (agent, id))')
        db.executemany('INSERT INTO archived VALUES (?, ?)', [('codex', 'one'), ('codex', 'two')])
    cutoff = 1704067200  # 2024-01-01 00:00 UTC
    os.utime(archive, (cutoff, cutoff))
    with patch.dict(NAMESPACE, settings):
        options = NAMESPACE['Options']()
        options.agents = ['codex']
        options.show = 'recent'
        index = NAMESPACE['Index']()
        for name in ('one', 'two'):
            path = tmp_path / f'codex/sessions/rollout-{name}.jsonl'
            append_events(path, dict(user_message('old'), timestamp='2023-12-31T23:59:00Z'))
            if name == 'one':
                append_events(path, dict(user_message('continued'), timestamp='2024-01-01T00:02:00Z'))
            append_events(path, dict(event('task_complete'), timestamp='2024-01-01T00:03:00Z'))
            index.ensure(NAMESPACE['file_candidate']('codex', str(path)))
        # Already present in the old cache before upgrade.
        index.db.execute("UPDATE sessions SET state = json_remove(state, '$.input_offset')")
        NAMESPACE['main'](['--agent', 'codex', '--archive', 'three'])
        rows = NAMESPACE['collect'](options, OpenSessions(), index)
        assert [row['id'] for row in rows] == ['one']
        assert set(NAMESPACE['archived_sessions']()) == {('codex', 'two'), ('codex', 'three')}


def test_claude_folder_archive_ignores_titles_and_compaction(tmp_path):
    settings = claude_home(tmp_path, {OLD: ('-work', [said('user', 'hello')])})
    settings['ARCHIVE_FILE'] = str(tmp_path / 'archive.sqlite')
    with patch.dict(NAMESPACE, settings):
        path = tmp_path / 'projects/-work' / f'{OLD}.jsonl'
        options = NAMESPACE['Options']()
        options.agents = ['claude']
        options.show = 'recent'
        options.launch_directory = '/work'
        NAMESPACE['main'](['--agent', 'claude', '--archive', OLD])
        append_events(path, said('user', 'context', isCompactSummary=True),
                      {'type': 'custom-title', 'customTitle': 'renamed'})
        assert not NAMESPACE['collect'](options, OpenSessions(), NAMESPACE['Index']())
        append_events(path, said('user', 'next'))
        # Reopened later, when the session is only in the folder supplement.
        past = time.time() - 3 * 86400
        os.utime(path, (past, past))
        rows = NAMESPACE['collect'](options, OpenSessions(), NAMESPACE['Index']())
        assert [row['id'] for row in rows] == [OLD]


def test_moved_claude_archive_ignores_inherited_input_and_tool_results(tmp_path):
    settings = claude_home(tmp_path, {
        OLD: ('work', [said('user', 'a long prompt ' * 100)]),
        NEW: ('work', [{'type': 'ai-title', 'aiTitle': 'moved'}])})
    settings['ARCHIVE_FILE'] = str(tmp_path / 'archive.sqlite')
    job = tmp_path / 'jobs' / NEW[:8]
    job.mkdir()
    (job / 'state.json').write_text(json.dumps({'sessionId': NEW, 'movedFromSessionId': OLD}))
    with patch.dict(NAMESPACE, settings):
        options = NAMESPACE['Options']()
        options.agents = ['claude']
        options.show = 'recent'
        path = tmp_path / 'projects/work' / f'{NEW}.jsonl'
        index = NAMESPACE['Index']()
        NAMESPACE['main'](['--agent', 'claude', '--archive', NEW])
        image = {'type': 'image', 'source': {}}
        append_events(path, {'type': 'custom-title', 'customTitle': 'renamed'},
                      said('user', [{'type': 'tool_result', 'content': [image]}]))
        rows = NAMESPACE['collect'](options, OpenSessions(), index)
        assert [row['id'] for row in rows] == [OLD]
        append_events(path, said('user', [image]))
        rows = NAMESPACE['collect'](options, OpenSessions(), index)
        assert {row['id'] for row in rows} == {OLD, NEW}


def test_opencode_archive_needs_a_new_user_message(tmp_path):
    path = tmp_path / 'opencode.sqlite'
    settings = {'OPENCODE_DB': str(path), 'CACHE_FOLDER': str(tmp_path),
                'INDEX_FILE': str(tmp_path / 'index.sqlite'), 'ARCHIVE_FILE': str(tmp_path / 'archive.sqlite')}
    with patch.dict(NAMESPACE, settings), sqlite3.connect(path, isolation_level=None) as db:
        db.execute('CREATE TABLE session (id, directory, title, time_updated, parent_id, time_archived)')
        db.execute('CREATE TABLE message (id, session_id, time_created, data)')
        db.execute('CREATE TABLE part (id, message_id, data)')
        now = int(time.time() * 1000)
        db.execute("INSERT INTO session VALUES ('one', '/work', '', ?, NULL, NULL)", (now,))
        options = NAMESPACE['Options']()
        options.agents = ['opencode']
        options.show = 'recent'
        index = NAMESPACE['Index']()
        NAMESPACE['main'](['--agent', 'opencode', '--archive', 'one'])
        db.execute('UPDATE session SET time_updated = time_updated + 1')
        assert not NAMESPACE['collect'](options, OpenSessions(), index)
        db.execute("INSERT INTO message VALUES (1, 'one', ?, ?)", (now + 2, '{"role":"user"}'))
        db.execute('INSERT INTO part VALUES (1, 1, ?)', ('{"type":"text","text":"internal","synthetic":true}',))
        db.execute('INSERT INTO part VALUES (2, 1, ?)', ('{"type":"text","text":"hidden","ignored":true}',))
        db.execute('INSERT INTO part VALUES (3, 1, ?)', ('{"type":"compaction"}',))
        db.execute('UPDATE session SET time_updated = time_updated + 1')
        assert not NAMESPACE['collect'](options, OpenSessions(), index)
        db.execute("INSERT INTO message VALUES (2, 'one', ?, ?)", (now + 3, '{"role":"user"}'))
        db.execute('INSERT INTO part VALUES (4, 2, ?)', ('{"type":"text","text":"hello"}',))
        db.execute('UPDATE session SET time_updated = time_updated + 1')
        rows = NAMESPACE['collect'](options, OpenSessions(), index)
        assert [row['id'] for row in rows] == ['one']


def test_claude_native_connection_uses_background_job_id(tmp_path):
    jobs = [{'kind': 'interactive', 'id': 'bad', 'sessionId': 'foreground', 'state': 'working'},
            {'kind': 'background', 'id': 'short', 'sessionId': 'uuid', 'state': 'blocked'},
            {'kind': 'background', 'id': 'old', 'sessionId': 'old', 'state': 'stopped'}]
    (tmp_path / 'jobs').mkdir()
    commands = []
    with patch.dict(NAMESPACE, {
            'CLAUDE_JOBS': str(tmp_path / 'jobs'), 'CLAUDE_PEERS': str(tmp_path / 'sessions'),
            'which': lambda cmd: cmd, 'launch': lambda *args: commands.append(args),
            'ensured_session': lambda *args: (None, None, {'id': 'uuid'})}), \
            patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess(
                [], 0, stdout=json.dumps(jobs))) as run:
        live = Live(['claude'])
        assert live.state == {('claude', 'uuid'): 'waiting'}
        assert run.call_args.args[0] == ['claude', 'agents', '--json']
        NAMESPACE['connect_native']('claude', 'key')
        assert commands.pop() == ('claude', ['claude', 'attach', 'short'], os.getcwd(), False)
        NAMESPACE['connect_native']('claude', 'key', True)
        assert commands.pop() == ('claude', ['claude', 'attach', 'short'], os.getcwd(), True)
        assert NAMESPACE['terminate_session']('claude', 'key')
        assert run.call_args.args[0] == ['claude', 'stop', 'short']


def test_shared_codex_connect_and_takeover_never_signal_server(tmp_path):
    import socket
    settings = codex_sessions(tmp_path, {'one': (WORK, 1), 'other': (WORK, 2)})
    base = tmp_path / 'codex'
    control = base / 'app-server-control'
    control.mkdir()
    sock = str(control / 'app-server-control.sock')
    # Linux Unix socket paths have a 108-byte limit, independent of the test root.
    import tempfile
    with tempfile.TemporaryDirectory(dir='/tmp') as folder, socket.socket(socket.AF_UNIX) as server:
        server.bind(folder + '/control')
        server.listen()
        os.symlink(folder + '/control', sock)
        pid = os.getpid()
        paths = {name: base / 'sessions' / f'rollout-{name}.jsonl'
                 for name in ('one', 'child', 'other')}
        paths['child'].touch()
        with sqlite3.connect(base / 'state_5.sqlite') as db:
            db.execute('CREATE TABLE threads (id, rollout_path, archived)')
            db.execute('CREATE TABLE thread_spawn_edges (parent_thread_id, child_thread_id)')
            db.execute("INSERT INTO thread_spawn_edges VALUES ('one', 'child'), ('one', 'old')")
            db.execute("INSERT INTO threads VALUES ('child', ?, 0), ('old', 'old', 1)",
                       (str(paths['child']),))
        live = Live([])
        live.pid = {('codex', name): pid for name in paths}
        live.path = {('codex', name): str(path) for name, path in paths.items()}
        commands = []

        def codex(command, **kwargs):
            commands.append(command)
            if command[1] == 'archive':
                for name in ('one', 'child'):
                    paths[name].rename(base / name)
            else:
                name = command[-1]
                (base / name).rename(paths[name])
            return subprocess.CompletedProcess(command, 0)

        settings.update({'Live': lambda agents: live, 'require': lambda command: command,
                         'read_text': lambda path: 'codex\0app-server\0--listen\0unix://\0',
                         'exec_on_tty': lambda cmd, cwd: commands.append(cmd),
                         'ensured_session': lambda *args: (None, None, {'id': 'one', 'cwd': folder})})
        with patch.dict(NAMESPACE, settings), patch.object(os, 'kill') as kill, \
                patch.object(subprocess, 'run', side_effect=codex):
            live.servers = NAMESPACE['codex_servers']([pid])
            NAMESPACE['connect_native']('codex', 'key')
            assert commands == [['codex', 'resume', '--remote', 'unix://' + folder + '/control',
                                 '-C', folder, 'one']]
            assert NAMESPACE['take_over']('codex', 'key')
            assert [(cmd[1], cmd[-1]) for cmd in commands[1:]] == [
                ('archive', 'one'), ('unarchive', 'one'), ('unarchive', 'child')]
            assert all(path.exists() for path in paths.values())
            kill.assert_not_called()


def test_codex_refuses_unverified_server_and_reports_failed_restore(tmp_path, capsys):
    import pytest
    live = Live([])
    live.pid = {('codex', 'one'): 123}
    live.path = {('codex', 'one'): str(tmp_path / 'rollout-one.jsonl')}
    live.servers = {123: None}
    with patch.dict(NAMESPACE, {'Live': lambda agents: live, 'require': lambda name: name,
                                'ensured_session': lambda *args: (None, None, {'id': 'one'}),
                                'codex_spawned_threads': lambda session_id: []}), \
            patch.object(os, 'kill') as kill, patch.object(subprocess, 'run') as run:
        with pytest.raises(SystemExit):
            NAMESPACE['terminate_session']('codex', 'key')
        run.assert_not_called()
        run.side_effect = [subprocess.CompletedProcess([], 0),
                           subprocess.CompletedProcess([], 1, stderr='failed')]
        with patch.dict(NAMESPACE, {'codex_endpoint': lambda *args: 'unix://'}), \
                pytest.raises(SystemExit):
            NAMESPACE['terminate_session']('codex', 'key')
        assert 'codex unarchive --remote unix:// one' in capsys.readouterr().err
        kill.assert_not_called()


def claude_home(tmp_path, sessions):
    """Writes claude sessions, each an ID with its project and its records,
    and returns what agent-session is to be patched with to see them."""
    projects = tmp_path / 'projects'
    for session_id, (project, records) in sessions.items():
        (projects / project).mkdir(parents=True, exist_ok=True)
        (projects / project / f'{session_id}.jsonl').write_text(''.join(
            json.dumps(record, separators=(',', ':')) + '\n' for record in records))
    for name in ('sessions', 'jobs'):
        (tmp_path / name).mkdir(exist_ok=True)
    cache = tmp_path / 'cache'
    return {'CLAUDE_PROJECTS': str(projects), 'CLAUDE_PEERS': str(tmp_path / 'sessions'),
            'CLAUDE_JOBS': str(tmp_path / 'jobs'), 'CACHE_FOLDER': str(cache),
            'INDEX_FILE': str(cache / 'index.sqlite')}


def said(role, text, **fields):
    return {'type': role, 'message': {'role': role, 'content': text}, 'cwd': '/work', **fields}


def peer_message(text, tag='cross-session-message', **origin):
    return said('user', f'Another Claude session sent a message:\n<{tag} from-name="x">\n{text}\n</{tag}>'
                        '\n\nThis came from another Claude session', isMeta=True,
                origin={'kind': 'peer', **origin})


def claude_messages(settings, path):
    with patch.dict(NAMESPACE, settings):
        index, _, view = NAMESPACE['ensured_session']('claude', str(path))
        return [(role, text) for _, role, text in index.messages(view['key'])], view


OLD = '11111111-1111-4111-8111-111111111111'
NEW = '22222222-2222-4222-8222-222222222222'


def test_messages_of_other_sessions_are_part_of_the_conversation(tmp_path):
    settings = claude_home(tmp_path, {OLD: ('work', [
        peer_message('sent before anything', name='agent-session', body='sent before anything'),
        said('user', 'the first prompt'),
        said('user', 'a caveat claude adds', isMeta=True),
        peer_message('no body noted', name='other'),
        # a subagent reporting back is no message of a session
        peer_message('a report', tag='agent-message', name='explorer', body='a report'),
        said('assistant', [{'type': 'text', 'text': 'done'}])])})
    messages, view = claude_messages(settings, tmp_path / 'projects' / 'work' / f'{OLD}.jsonl')
    assert messages == [
        ('user', '*Message from @agent-session:*\n\nsent before anything'),
        ('user', 'the first prompt'),
        ('user', '*Message from @other:*\n\nno body noted'),
        ('assistant', 'done')]
    assert view['prompt'] == 'the first prompt'


def test_session_moved_to_the_background_shows_the_conversation_it_came_from(tmp_path):
    settings = claude_home(tmp_path, {
        OLD: ('work', [said('user', 'before'), said('assistant', [{'type': 'text', 'text': 'yes'}])]),
        NEW: ('work', [{'type': 'ai-title', 'aiTitle': 'moved', 'sessionId': NEW}])})
    path = tmp_path / 'projects' / 'work' / f'{NEW}.jsonl'
    assert claude_messages(settings, path)[0] == []
    job = tmp_path / 'jobs' / NEW[:8]
    job.mkdir()
    (job / 'state.json').write_text(json.dumps({'sessionId': NEW, 'movedFromSessionId': OLD}))
    settings['INDEX_FILE'] += '.new'
    messages, view = claude_messages(settings, path)
    assert messages == [('user', 'before'), ('assistant', 'yes')]
    assert (view['id'], view['title'], view['cwd']) == (NEW, 'moved', '/work')
    # with its next message claude writes the whole conversation into its file
    with path.open('a') as handle:
        for record in (said('user', 'before'), said('user', 'after')):
            handle.write(json.dumps(record, separators=(',', ':')) + '\n')
    messages, later = claude_messages(settings, path)
    assert messages == [('user', 'before'), ('user', 'after')]
    assert later['generation'] > view['generation'] and later['title'] == 'moved'


def live_claude(tmp_path, peers, jobs=()):
    settings = claude_home(tmp_path, {})
    for pid, peer in peers.items():
        (tmp_path / 'sessions' / f'{pid}.json').write_text(json.dumps(
            {'pid': pid, 'procStart': '7', 'kind': 'interactive', **peer}))
    settings.update({'process_start': lambda pid: '7',
                     'claude_background_sessions': lambda finished=False: list(jobs)})
    return settings


def test_session_open_twice_is_known_with_all_of_its_processes(tmp_path):
    settings = live_claude(tmp_path, {
        101: {'sessionId': OLD, 'startedAt': 1, 'promptedAt': 9, 'status': 'idle'},
        102: {'sessionId': OLD, 'startedAt': 5, 'status': 'waiting', 'waitingFor': 'dialog open'}})
    killed = []
    with patch.dict(NAMESPACE, settings), patch.dict(NAMESPACE, {
            'ensured_session': lambda *args: (None, None, {'id': OLD}),
            'wait_exit': lambda pid, start, seconds: True}), \
            patch.object(os, 'kill', lambda pid, number: killed.append(pid)):
        live = Live(['claude'])
        key = ('claude', OLD)
        assert live.pid[key] == 101
        assert (live.state[key], live.detail[key]) == ('waiting', 'dialog open')
        assert NAMESPACE['terminate_session']('claude', 'key', wait=True)
    assert sorted(killed) == [101, 102]


def test_background_session_waits_only_when_it_was_given_a_prompt(tmp_path):
    def state(peer, job='blocked'):
        settings = live_claude(tmp_path, {
            101: {'sessionId': NEW, 'kind': 'bg', 'startedAt': 1, **peer}},
            [{'id': NEW[:8], 'sessionId': NEW, 'state': job}])
        with patch.dict(NAMESPACE, settings):
            return Live(['claude']).state[('claude', NEW)]

    assert state({'status': 'idle'}) == 'open'
    assert state({'status': 'idle', 'promptedAt': 2}) == 'waiting'
    assert state({'status': 'waiting'}) == 'waiting'
    assert state({'status': 'busy'}, 'done') == 'working'
    assert state({'status': 'idle', 'promptedAt': 2}, 'done') == 'open'


def test_claude_starts_as_a_background_session_and_attaches(tmp_path, capsys):
    launched = []
    results = []
    commands = []

    def run(command, **options):
        commands.append((command, options.get('cwd')))
        return subprocess.CompletedProcess(command, *results.pop(0))

    started = (0, 'Starting background service\nbackgrounded \u00b7 abcd1234 (idle)\n', '')
    prefix = ['claude', '--bg', '--settings', NAMESPACE['CLAUDE_IN_PLACE']]
    assert json.loads(prefix[-1]) == {'worktree': {'bgIsolation': 'none'}}
    folder = str(tmp_path)
    with patch.dict(NAMESPACE, {'launch': lambda *args: launched.append(args)}), \
            patch.object(subprocess, 'run', run):
        results.append(started)
        NAMESPACE['start_agent']('claude', folder, True)
        assert commands.pop() == (prefix, folder)
        assert launched.pop() == ('claude', ['claude', 'attach', 'abcd1234'], folder, True)
        # a claude that cannot is started as it always was
        results.append((1, '', "error: unknown option '--bg'"))
        NAMESPACE['launch_claude'](['--resume', OLD], folder)
        assert launched.pop() == ('claude', ['claude', '--resume', OLD], folder, False)
        assert "unknown option '--bg'" in capsys.readouterr().err
        del commands[:]
        with patch.dict(NAMESPACE, {'claude_background': False}):
            NAMESPACE['start_agent']('claude', folder)
        assert launched.pop() == ('claude', ['claude'], folder, False) and not commands


def test_resume_attaches_known_jobs_and_never_copies_an_open_session(tmp_path):
    launched = []
    view = {'id': NEW, 'state': '{}'}
    job = {'id': NEW[:8], 'sessionId': NEW, 'state': 'stopped'}

    def resume(peers, jobs, view=view):
        for name in (tmp_path / 'sessions').glob('*.json') if (tmp_path / 'sessions').exists() else ():
            name.unlink()
        settings = live_claude(tmp_path, peers)
        settings['claude_background_sessions'] = lambda finished=False: list(jobs) if finished else []
        with patch.dict(NAMESPACE, settings), patch.dict(NAMESPACE, {
                'launch': lambda *args: launched.append(args[1]),
                'start_claude_job': lambda arguments, cwd: launched.append(arguments) or 'started'}):
            NAMESPACE['resume_claude'](view, '/work')
        result = launched[:]
        del launched[:]
        return result

    assert resume({}, [job]) == [['claude', 'attach', NEW[:8]]]
    assert resume({}, []) == [['--resume', NEW], ['claude', 'attach', 'started']]
    assert resume({101: {'sessionId': NEW}}, []) == [['claude', '--resume', NEW]]
    # a background session once, now open in a terminal, cannot be attached to
    assert resume({101: {'sessionId': NEW}}, [job]) == [['claude', '--resume', NEW]]
    # moved to the background and gone before anything was said there
    moved = tmp_path / f'{OLD}.jsonl'
    moved.touch()
    assert resume({}, [job], {'id': NEW, 'state': json.dumps({'moved': str(moved)})}) == [
        ['--resume', OLD], ['claude', 'attach', 'started']]


def test_codex_fork_uses_the_recorded_path_even_through_a_symlink(tmp_path):
    original = tmp_path / 'original'
    meta = session_meta('cli')
    meta['payload']['cwd'] = str(original)
    settings = codex_sessions(tmp_path, {'one': ([meta, user_message('hi')], 1)})
    key = str(tmp_path / 'codex/sessions/rollout-one.jsonl')
    calls = []
    settings.update({'require': lambda name: name,
                     'launch': lambda *args: calls.append(args),
                     'continue_with_context': lambda *args: calls.append(args)})
    with patch.dict(NAMESPACE, settings), patch.object(subprocess, 'run') as run:
        original.mkdir()
        alias = tmp_path / 'alias'
        alias.symlink_to(original)
        for folder in (original, alias):
            NAMESPACE['fork_session']('codex', key, 'codex', str(folder))
            assert calls == [('codex', ['codex', 'fork', '-C', str(original), 'one'],
                              str(folder), False)]
            calls.clear()
        run.assert_not_called()


def test_codex_fork_into_another_folder_resumes_only_the_child(tmp_path):
    original = tmp_path / 'removed'
    meta = session_meta('cli')
    meta['payload']['cwd'] = str(original)
    settings = codex_sessions(tmp_path, {OLD: ([meta, user_message('hi')], 1)})
    key = str(tmp_path / f'codex/sessions/rollout-{OLD}.jsonl')
    calls = []
    settings.update({'require': lambda name: name,
                     'launch': lambda *args: calls.append(args),
                     'continue_with_context': lambda *args: calls.append('context')})
    workspace = tmp_path / 'workspace'
    mirror = tmp_path / 'workspace.worktree'
    settings.update(WORKSPACE=str(workspace), WORKSPACE_WORKTREE=str(mirror))
    project = workspace / 'my project'
    (project / '.git').mkdir(parents=True)
    (project / '.git' / 'HEAD').touch()
    recreated = mirror / 'my project' / 'old'
    recreated.mkdir(parents=True)
    started = json.dumps({'type': 'thread.started', 'thread_id': NEW})
    with patch.dict(NAMESPACE, settings), patch.object(subprocess, 'run') as run:
        run.return_value = subprocess.CompletedProcess([], 0, '{"type":"notice"}\n' + started + '\n')
        # The picker still groups a removed worktree with its project, but
        # recreating the folder does not make it a Git checkout.
        assert NAMESPACE['git_location'](str(recreated)).repository == str(project / '.git')
        for folder, tmux, options in [(str(project), False, []),
                                      (str(recreated), True, ['--skip-git-repo-check'])]:
            NAMESPACE['fork_session']('codex', key, 'codex', folder, tmux)
            run.assert_called_once()
            assert run.call_args.args[0] == [
                'codex', 'exec', '--json', '-C', folder, *options, 'fork', OLD]
            assert run.call_args.kwargs['stdin'] == subprocess.DEVNULL
            assert run.call_args.kwargs['cwd'] == folder
            assert calls == [('codex', ['codex', 'resume', '--no-daemon', '-C', folder, NEW],
                              folder, tmux)]
            assert not original.exists()
            calls.clear()
            run.reset_mock()


def test_codex_fork_does_not_retry_or_guess_the_child(tmp_path, capsys):
    import pytest
    view = {'id': OLD, 'cwd': '/old'}
    calls = []
    settings = {'require': lambda name: name, 'ensured_session': lambda *args: (None, None, view),
                'launch': lambda *args: calls.append(args),
                'continue_with_context': lambda *args: calls.append('context')}
    started = json.dumps({'type': 'thread.started', 'thread_id': NEW}) + '\n'
    with patch.dict(NAMESPACE, settings), patch.object(subprocess, 'run') as run:
        for output in ('', 'invalid', '{}', started.replace(NEW, OLD),
                       started.replace(NEW, '--last'), started + started):
            run.return_value = subprocess.CompletedProcess([], 0, output)
            with pytest.raises(SystemExit):
                NAMESPACE['fork_session']('codex', 'key', 'codex', str(tmp_path))
            run.assert_called_once()
            run.reset_mock()
        run.return_value = subprocess.CompletedProcess([], 1, started, 'fork failed')
        with pytest.raises(SystemExit):
            NAMESPACE['fork_session']('codex', 'key', 'codex', str(tmp_path))
        assert 'fork failed' in capsys.readouterr().err
        run.assert_called_once()
        run.reset_mock()
        run.side_effect = subprocess.TimeoutExpired(['codex'], 60)
        with pytest.raises(SystemExit):
            NAMESPACE['fork_session']('codex', 'key', 'codex', str(tmp_path))
        run.assert_called_once()
        assert not calls


def test_claude_forks_into_another_folder_unless_the_session_is_ambiguous(tmp_path):
    settings = claude_home(tmp_path, {OLD: ('work', [said('user', 'hi')])})
    calls = []
    settings.update({'require': lambda name: name,
                     'launch_claude': lambda *args: calls.append(args),
                     'continue_with_context': lambda *args: calls.append('context')})
    path = str(tmp_path / 'projects' / 'work' / f'{OLD}.jsonl')
    with patch.dict(NAMESPACE, settings):
        NAMESPACE['fork_session']('claude', path, 'claude', str(tmp_path))
        assert calls.pop() == (['--resume', OLD, '--fork-session'], str(tmp_path), False)
        claude_home(tmp_path, {OLD: ('copy', [said('user', 'hi')])})
        NAMESPACE['fork_session']('claude', path, 'claude', str(tmp_path))
        assert calls.pop() == 'context' and not calls
        # moved to the background: claude has the conversation under the old ID
        moved = tmp_path / f'{NEW}.jsonl'
        moved.touch()
        view = {'id': OLD, 'cwd': str(tmp_path), 'state': json.dumps({'moved': str(moved)})}
        with patch.dict(NAMESPACE, {'ensured_session': lambda *args: (None, None, view)}):
            NAMESPACE['fork_session']('claude', path, 'claude', str(tmp_path))
            assert calls.pop()[0] == ['--resume', NEW, '--fork-session']
            moved.unlink()
            NAMESPACE['fork_session']('claude', path, 'claude', str(tmp_path))
            assert calls.pop() == 'context' and not calls


def test_prompt_is_sent_on_a_terminal_of_its_own(tmp_path):
    import pytest
    arguments = tmp_path / 'arguments'
    session = tmp_path / 'session.jsonl'
    session.write_text('')
    view = {'id': NEW, 'cwd': str(tmp_path), 'path': str(session)}
    claude = tmp_path / 'claude'

    def send(script, text='- run it', timeout=10):
        claude.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {arguments}\n{script}\n')
        claude.chmod(0o755)
        with patch.dict(NAMESPACE, {'require': lambda name: str(claude),
                                    'SEND_PROMPT_TIMEOUT_SECONDS': timeout}):
            NAMESPACE['send_as_prompt'](view, text)

    # it stays attached after it sent the prompt, and is ended
    start = time.monotonic()
    send("test -t 0 && printf '\\033[2mSent \\033[0myour prompt to the session' ; exec sleep 30")
    assert time.monotonic() - start < 8
    assert arguments.read_text() == f'--resume\n{NEW}\n--\n- run it\n'
    with pytest.raises(ValueError, match='^it is waiting on your answer$'):
        send("echo 'Your prompt was not sent to it: it is waiting on your answer. Run `claude attach`'; exit 1")
    with pytest.raises(TimeoutError):
        send('exec sleep 30', timeout=0.5)
    # other words, but the session has the prompt
    line = json.dumps({'type': 'queue-operation', 'operation': 'enqueue', 'content': '- run it'},
                      separators=(',', ':'))
    send(f"echo '{line}' >> {session}; exec sleep 30", timeout=1)
    with pytest.raises(ValueError, match='command line'):
        send('exit 0', 'x' * NAMESPACE['ARGUMENT_MAX_BYTES'])


def test_send_falls_back_to_the_inbox_only_when_the_prompt_was_refused(tmp_path):
    import pytest
    settings = live_claude(tmp_path, {
        101: {'sessionId': NEW, 'kind': 'interactive', 'promptedAt': 9},
        102: {'sessionId': NEW, 'kind': 'bg', 'promptedAt': 1}},
        [{'id': NEW[:8], 'sessionId': NEW, 'state': 'done'}])
    inbox = []
    errors = []

    def prompt(view, text):
        if errors:
            raise errors.pop()

    settings.update({'ensured_session': lambda *args: (None, None, {'id': NEW}),
                     'send_as_prompt': prompt,
                     'send_over_socket': lambda pid, peer, text: inbox.append((pid, text))})
    with patch.dict(NAMESPACE, settings):
        NAMESPACE['send_message']('claude', 'key', 'hello')
        assert not inbox
        errors.append(ValueError('refused'))
        NAMESPACE['send_message']('claude', 'key', '/hello')
        assert inbox == [(102, '/hello')]
        errors.append(TimeoutError('silent'))
        with pytest.raises(SystemExit):
            NAMESPACE['send_message']('claude', 'key', 'hello')
        assert len(inbox) == 1


def test_background_fork_keeps_a_transcript_claude_has_to_read(tmp_path):
    import pytest
    folder = tmp_path / 'fork'
    folder.mkdir()
    (folder / 'old.md').write_text('old')
    os.utime(folder / 'old.md', (1, 1))
    launched = []
    prompts = []
    settings = {'FORK_FOLDER': str(folder), 'launch': lambda *args: launched.append(args[1]),
                'start_claude_job': lambda arguments, cwd: prompts.extend(arguments) or 'job'}
    for text, kept in [('short', False), ('x' * NAMESPACE['FORK_PROMPT_MAX_BYTES'], True)]:
        with patch.dict(NAMESPACE, settings), patch.dict(NAMESPACE, {
                'session_markdown': lambda *args: text}):
            NAMESPACE['continue_with_context']('codex', 'claude', 'key', str(tmp_path))
        assert launched.pop() == ['claude', 'attach', 'job']
        files = list(folder.iterdir())
        assert len(files) == kept
        prompt = prompts.pop()
        assert (str(files[0]) in prompt and text in files[0].read_text()) if kept else text in prompt
        # a start nobody confirmed may still have made a session that reads it
        for path in files:
            path.unlink()

        def uncertain(arguments, cwd):
            raise SystemExit(1)

        with patch.dict(NAMESPACE, settings), patch.dict(NAMESPACE, {
                'session_markdown': lambda *args: text, 'start_claude_job': uncertain}):
            with pytest.raises(SystemExit):
                NAMESPACE['continue_with_context']('codex', 'claude', 'key', str(tmp_path))
        files = list(folder.iterdir())
        assert len(files) == kept
        for path in files:
            path.unlink()
        # no background session after all: gone with the claude of the terminal
        with patch.dict(NAMESPACE, settings), patch.dict(NAMESPACE, {
                'session_markdown': lambda *args: text, 'exec_in_tmux': lambda *args: None,
                'start_claude_job': lambda arguments, cwd: None}), \
                patch.object(subprocess, 'run'), patch.object(os, 'chdir'), \
                patch.dict(NAMESPACE, {'open': lambda path, *args, **options: open(
                    os.devnull if path == '/dev/tty' else path, *args, **options)}):
            NAMESPACE['continue_with_context']('codex', 'claude', 'key', str(tmp_path))
        assert not list(folder.iterdir())

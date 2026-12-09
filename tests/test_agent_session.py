import json
import os
from pathlib import Path
import runpy
import subprocess
import time
from unittest.mock import patch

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


def session_choices(running, in_tmux, can_send=False):
    namespace = Live.load_codex.__globals__
    asked = []
    with patch.dict(namespace, {'tty_run': lambda command: asked.append(command)}):
        namespace['ask_session_action'](running, in_tmux, can_send)
    return [entry.split('=', 1)[1] for entry in asked[0] if '=' in entry]


def test_session_actions_order():
    tail = ['Copy', 'Copy last message', 'Copy session ID', 'Print', 'Print last message']
    assert session_choices(False, False) == ['Resume', 'Fork'] + tail
    assert session_choices(True, False) == ['Focus terminal', 'Fork', 'Take over',
                                            'Terminate'] + tail
    assert session_choices(True, True) == ['Focus terminal', 'Connect', 'Fork', 'Take over',
                                           'Terminate'] + tail
    assert session_choices(True, True, True) == ['Focus terminal', 'Connect', 'Send message',
                                                 'Fork', 'Take over', 'Terminate'] + tail
    assert session_choices(False, False, True) == ['Resume', 'Fork'] + tail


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
    sessions = {'new': (WORK, 1), 'open': (WORK, 100), 'old': (WORK, 9), 'review': (REVIEW, 2),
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


def test_tab_walks_what_is_listed_and_the_age_window_is_the_one_of_all(tmp_path):
    options = NAMESPACE['Options']()
    options.settle('recent')
    state_file = str(tmp_path / 'state')
    seen = []
    for action in ('cycle-show', 'cycle-show', 'cycle-show', 'cycle-days'):
        NAMESPACE['picker_state_action'](options, state_file, action, [])
        options = NAMESPACE['Options']()
        options.read_state(state_file)
        seen.append((options.show, options.days))
    assert seen == [('all', 7), ('open', 7), ('recent', 7), ('all', 30)]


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


def preview_checks(tmp_path, *events):
    """Runs the check of the preview the way fzf does, an event after the
    other: the row under the cursor (None: nothing is listed, and fzf runs no
    command that names a field), the width of the preview window and whether
    the event is the key that toggles the preview. Returns whether each of
    them started a preview."""
    state_file = str(tmp_path / 'state')
    started = []
    for row, columns, kind in events:
        environment = {'PATH': os.environ['PATH'], 'FZF_PREVIEW_COLUMNS': columns}
        output = ''
        if kind in ('toggle', 'width', 'resize'):
            # the keys of the preview and a resize run the toggle first; a
            # resize that follows the toggle still names its action, but no key
            action = {'toggle': 'toggle-preview', 'width': 'change-preview-window',
                      'resize': 'toggle-preview'}[kind]
            subprocess.run(
                ['sh', '-c', NAMESPACE['preview_toggle_command'](state_file)], check=True,
                env={**environment, 'FZF_ACTION': action, 'FZF_KEY': '' if kind == 'resize' else 'k'})
        if row:
            # fzf puts the fields in, quoted, and leaves the escaped ones alone
            script = NAMESPACE['preview_check_command'](state_file).replace('\\{', '\0') \
                .replace('{2}', f"'{row[0]}'").replace('{3}', f"'{row[1]}'").replace('\0', '{')
            output = subprocess.run(
                ['sh', '-c', script], capture_output=True, text=True, check=True,
                env={**environment, 'FZF_ACTION': 'transform', 'FZF_KEY': 'k'}).stdout
            if output and columns:
                # the preview that was started notes the width of its window
                with patch.dict(os.environ, {'FZF_PREVIEW_COLUMNS': columns}):
                    NAMESPACE['note_preview_width'](state_file, row[1])
        started.append(output.startswith('preview(') and '{2} {3}' in output)
        assert output == '' or started[-1]
    return started


A = ('claude', '/a b')
C = ('codex', '/c')


def test_preview_is_started_for_another_session_or_width_only(tmp_path):
    assert preview_checks(
        tmp_path,
        (A, '56', 'focus'),       # the first row
        (A, '56', 'result'),      # the list was loaded again
        (C, '56', 'focus'),       # the cursor moved
        (A, '56', 'focus'),
        (A, '70', 'width'),       # the window got another width
        (A, '70', 'result'),
        (A, '60', 'resize'),
    ) == [True, False, True, True, True, False, True]


def test_preview_put_away_stays_away_until_its_key_brings_it_back(tmp_path):
    assert preview_checks(
        tmp_path,
        (A, '56', 'focus'),
        (A, '', 'toggle'),        # put away
        (C, '', 'focus'),         # the cursor moved
        (C, '', 'resize'),
        (C, '', 'toggle'),        # asked for again: started before its window is there
        (C, '56', 'result'),      # the window it got is no other width
        (C, '70', 'width'),       # but this is
    ) == [True, False, False, False, True, False, True]


def test_preview_brought_back_notes_its_width_for_the_next_change(tmp_path):
    state_file = str(tmp_path / 'state')
    assert preview_checks(tmp_path, (A, '56', 'focus'), (A, '', 'toggle'),
                          (A, '', 'toggle')) == [True, False, True]
    with patch.dict(os.environ, {'FZF_PREVIEW_COLUMNS': '56'}):
        NAMESPACE['note_preview_width'](state_file, A[1])
    # the width changes before anything else happens
    assert preview_checks(tmp_path, (A, '70', 'width')) == [True]


def test_preview_put_away_with_nothing_listed_stays_away(tmp_path):
    assert preview_checks(
        tmp_path,
        (A, '56', 'focus'),
        (None, '56', 'toggle'),   # nothing matches the query: put away
        (A, '', 'result'),        # the query was cleared
        (None, '', 'toggle'),     # asked for again with nothing listed
        (A, '', 'result'),
    ) == [True, False, False, False, True]


def test_preview_is_not_shown_for_a_row_that_is_no_session(tmp_path):
    assert preview_checks(
        tmp_path,
        (A, '56', 'focus'),
        (('folder', '/home'), '', 'result'),   # the folders view, its preview hidden
        (A, '', 'result'),                     # back: started again, the window with it
    ) == [True, False, True]

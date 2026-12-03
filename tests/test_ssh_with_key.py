import json
import os
from pathlib import Path
import socket
import shlex
import shutil
import subprocess
import sys
import time
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'bin/ssh-with-key'


def process_running(pid):
    result = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)],
                            capture_output=True, text=True, timeout=5)
    if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
        return False
    result.check_returncode()
    if not result.stdout.strip():
        raise RuntimeError('ps returned no process state')
    return not result.stdout.strip().startswith('Z')


class SSHWithKeyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.env = dict(os.environ, HOME=str(self.home), ZDOTDIR=str(self.home),
                        GIT_KEY_PATH='', SSH_AUTH_SOCK='', SSH_AGENT_PID='',
                        TMUX='', TMUX_PANE='')

    def require_socket(self, directory):
        path = directory / 'probe.sock'
        with socket.socket(socket.AF_UNIX) as sock:
            try:
                sock.bind(str(path))
            except PermissionError as exc:
                self.skipTest(f'Unix socket creation is not permitted: {exc.strerror}')
        path.unlink()

    def install_agent(self, directory, real=False):
        body = 'export SSH_AUTH_SOCK="$HOME/mock-agent.sock"\nexec "$@"\n'
        if real:
            self.require_socket(directory)
            try:
                self.assertTrue(process_running(os.getpid()))
            except PermissionError as exc:
                self.skipTest(f'Process inspection is not permitted: {exc.strerror}')
            executable = shutil.which('ssh-agent')
            self.assertIsNotNone(executable, 'ssh-agent is required for integration tests')
            pid_log = self.home / 'agent-pids'

            def cleanup_agents():
                if pid_log.exists():
                    for pid in map(int, pid_log.read_text().splitlines()):
                        if process_running(pid):
                            try:
                                os.kill(pid, 15)
                            except ProcessLookupError:
                                pass

            self.addCleanup(cleanup_agents)
            body = (f'exec {shlex.quote(executable)} -a "$HOME/agent-$$.sock" sh -c '
                    + shlex.quote(f'printf "%s\\n" "$SSH_AGENT_PID" >> {shlex.quote(str(pid_log))}; exec "$@"')
                    + ' test-agent "$@"\n')
        wrapper = directory / 'ssh-agent'
        wrapper.write_text('#!/bin/sh\n' + body)
        wrapper.chmod(0o755)

    def test_process_inspection_errors_are_not_reported_as_exit(self):
        with patch('subprocess.run', return_value=subprocess.CompletedProcess(
                ['ps'], 127, '', 'Operation not permitted')):
            with self.assertRaises(subprocess.CalledProcessError):
                process_running(12345)

    def test_hc_transport_and_reconnect(self):
        # Execute the remote bootstrap locally through a mock SSH transport.
        # Real temporary agents provide sockets; no keys or network are used.
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            self.install_agent(tmp, real=True)
            key = tmp / 'key'
            key.touch()
            remote = tmp / "remote home with 'quotes'"
            remote.mkdir()
            (tmp / 'ssh-add').write_text(
                '#!/bin/sh\n[ "$1" = -l ] && exit 0\n'
                '[ "$SSH_ASKPASS_REQUIRE" = force ] || exit 1\n'
                '[ "$SSH_ASKPASS" = /usr/bin/false ] || exit 1\n'
                'test -z "$(cat)"\n')
            (tmp / 'ssh').write_text(
                f'#!{sys.executable}\nimport os, subprocess, sys\n'
                'assert "-T" in sys.argv and "BatchMode=yes" in sys.argv\n'
                'os.environ["HOME"] = os.environ["TEST_REMOTE"]\n'
                'if os.environ.get("NO_FORWARD"): os.environ.pop("SSH_AUTH_SOCK", None)\n'
                'result = subprocess.run(["sh", "-c", sys.argv[-1]])\n'
                'sock = os.environ.get("SSH_AUTH_SOCK")\n'
                'if sock and os.path.exists(sock): os.unlink(sock)\n'
                'sys.exit(result.returncode)\n')
            for name in ('ssh', 'ssh-add'):
                (tmp / name).chmod(0o755)
            env = dict(self.env, PATH=f'{tmp}:{os.environ["PATH"]}',
                       HOME=str(tmp), TEST_REMOTE=str(remote), TMUX_PANE='')
            command = 'printf "%s\\n" "it\'s intact"; cat; exit 17'
            args = [str(SCRIPT), '--hc', '--key', str(key), 'host', command]
            link = remote / '.ssh/hc-forwarded-agent.sock'
            targets = []
            for _ in range(2):
                result = subprocess.run(args, env=env, input='protocol bytes\n',
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 17, result.stderr)
                self.assertEqual(result.stdout, "it's intact\nprotocol bytes\n")
                self.assertTrue(link.is_symlink())
                targets.append(os.readlink(link))
            self.assertNotEqual(*targets)
            result = subprocess.run(args, env=dict(env, NO_FORWARD='1'),
                                    capture_output=True, text=True, timeout=20)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('no forwarded SSH agent', result.stderr)
            self.assertEqual(os.readlink(link), targets[-1])
            link.unlink()
            link.write_text('keep this file')
            result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=20)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(link.read_text(), 'keep this file')

    def test_hc_keeps_healthy_agent_and_replaces_only_with_healthy_agent(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            self.require_socket(tmp)
            self.install_agent(tmp)
            remote = tmp / 'remote'
            (remote / '.ssh').mkdir(parents=True)
            key = tmp / 'key'
            key.touch()
            # Fake queries model healthy, empty, failed and unresponsive agents.
            (tmp / 'ssh-add').write_text(
                f'#!{sys.executable}\nimport os, pathlib, sys, time\n'
                'if sys.argv[1:] != ["-l"]: sys.exit(0)\n'
                'assert not sys.stdin.read(), "probe consumed protocol input"\n'
                'p = pathlib.Path(os.environ["SSH_AUTH_SOCK"]).resolve()\n'
                'mode = p.with_suffix(".mode").read_text()\n'
                'with open(os.environ["TEST_PROBES"], "a") as log:\n'
                ' log.write(str(p) + "\\n")\n'
                'print("probe output must stay off the protocol")\n'
                'if mode == "hang":\n'
                ' p.with_suffix(".pid").write_text(str(os.getpid()))\n'
                ' time.sleep(60)\n'
                'sys.exit({"healthy": 0, "empty": 1, "error": 2}.get(mode, 3))\n')
            (tmp / 'ssh').write_text(
                f'#!{sys.executable}\nimport os, subprocess, sys\n'
                'os.environ["HOME"] = os.environ["TEST_REMOTE"]\n'
                'os.environ["SSH_AUTH_SOCK"] = os.environ["TEST_SOCKET"]\n'
                'sys.exit(subprocess.call(["sh", "-c", sys.argv[-1]]))\n')
            for name in ('ssh', 'ssh-add'):
                (tmp / name).chmod(0o755)
            env = dict(self.env, PATH=f'{tmp}:{os.environ["PATH"]}',
                       HOME=str(tmp), TEST_REMOTE=str(remote),
                       TEST_PROBES=str(tmp / 'probes'), TMUX_PANE='')
            args = [str(SCRIPT), '--hc', '--key', str(key), 'host', 'cat; exit 17']
            link = remote / '.ssh/hc-forwarded-agent.sock'
            lock = remote / '.ssh/.hc-agent.lock'
            sockets = []

            def agent(name, mode):
                path = tmp / name
                sock = socket.socket(socket.AF_UNIX)
                sockets.append(sock)
                sock.bind(str(path))
                path.with_suffix('.mode').write_text(mode)
                return path

            def connect(path):
                started = time.monotonic()
                result = subprocess.run(args, env=dict(env, TEST_SOCKET=str(path)),
                                        input='protocol bytes\n', capture_output=True,
                                        text=True, timeout=7)
                self.assertEqual(result.returncode, 17, result.stderr)
                self.assertEqual(result.stdout, 'protocol bytes\n')
                self.assertLess(time.monotonic() - started, 6)
                self.assertFalse(lock.exists())
                return result

            try:
                first = agent('first', 'healthy')
                second = agent('second', 'healthy')
                empty = agent('empty', 'empty')
                failed = agent('failed', 'error')
                stalled = agent('stalled', 'hang')
                connect(first)
                self.assertEqual(link.readlink(), first)
                connect(second)
                self.assertEqual(link.readlink(), first)
                self.assertNotIn(str(second), (tmp / 'probes').read_text())
                connect(stalled)
                self.assertEqual(link.readlink(), first)
                self.assertFalse(stalled.with_suffix('.pid').exists())

                # An unusable arrival cannot replace an unusable selected agent.
                first.with_suffix('.mode').write_text('empty')
                for candidate in (empty, failed, stalled):
                    result = connect(candidate)
                    self.assertEqual(link.readlink(), first)
                    self.assertIn('new agent unavailable or empty', result.stderr)
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(stalled.with_suffix('.pid').read_text()), 0)

                # A socket may still exist while its forwarded agent never responds.
                first.with_suffix('.mode').write_text('hang')
                connect(second)
                self.assertEqual(link.readlink(), second)
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(first.with_suffix('.pid').read_text()), 0)
                second.unlink()
                self.assertFalse(link.exists(), 'no automatic fallback after selection')
                first.with_suffix('.mode').write_text('healthy')
                connect(first)
                self.assertEqual(link.readlink(), first)

                # Concurrent reconnects serialize publication; both protocols start.
                link.unlink()
                second = agent('replacement', 'healthy')
                processes = [subprocess.Popen(args, env=dict(env, TEST_SOCKET=str(p)),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True) for p in (first, second)]
                try:
                    for proc in processes:
                        stdout, stderr = proc.communicate('protocol bytes\n', timeout=7)
                        self.assertEqual(proc.returncode, 17, stderr)
                        self.assertEqual(stdout, 'protocol bytes\n')
                    selected = link.readlink()
                    self.assertIn(selected, (first, second))
                    connect(second if selected == first else first)
                    self.assertEqual(link.readlink(), selected)
                finally:
                    for proc in processes:
                        if proc.poll() is None:
                            proc.kill()
                        proc.communicate()

                # A busy/stale lock never blocks hc or gets removed by a non-owner.
                lock.mkdir()
                result = subprocess.run(args, env=dict(env, TEST_SOCKET=str(first)),
                                        input='protocol bytes\n', capture_output=True,
                                        text=True, timeout=3)
                self.assertEqual(result.returncode, 17, result.stderr)
                self.assertEqual(result.stdout, 'protocol bytes\n')
                self.assertIn('agent selection locked', result.stderr)
                self.assertTrue(lock.is_dir())
                self.assertEqual(link.readlink(), selected)
                lock.rmdir()
            finally:
                for sock in sockets:
                    sock.close()

    def test_arguments_and_exit_status(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            self.install_agent(tmp)
            key = tmp / 'key with spaces'
            key.touch()
            for name, body in {
                'ssh-add': 'printf "%s\\n" "$1" > "$TEST_KEY"\nexit "$ADD_STATUS"',
                'tmux': 'printf "%s\\n" "$*" >> "$TEST_TMUX"',
                'ssh': f'#!{sys.executable}\nimport json, os, sys\n'
                       'with open(os.environ["TEST_ARGS"], "w") as f:\n'
                       '    args = sys.argv[1:]\n'
                       '    assert args[1:9] == ["-o", "IdentityAgent=" + os.environ["SSH_AUTH_SOCK"], "-o", "ForwardAgent=" + os.environ["SSH_AUTH_SOCK"], "-o", "AddKeysToAgent=no", "-S", "none"]\n'
                       '    json.dump([args[0], *args[9:]], f)\n'
                       'print(json.dumps({"ok": True}, separators=(",", ":")))\n'
                       'sys.exit(int(os.environ["SSH_STATUS"]))',
            }.items():
                executable = tmp / name
                executable.write_text(body if body.startswith('#!') else '#!/bin/sh\n' + body)
                executable.chmod(0o755)
            env = dict(self.env, PATH=f'{tmp}:{os.environ["PATH"]}',
                       HOME=str(tmp), GIT_KEY_PATH=str(key), TMUX_PANE='%1',
                       TEST_KEY=str(tmp / 'key-log'), TEST_TMUX=str(tmp / 'tmux-log'),
                       TEST_ARGS=str(tmp / 'args'))
            cases = [
                (['host'], 0, 0, ['-A', 'host']),
                (['host', '--key', str(key), 'printf', 'a b'],
                 0, 17, ['-A', 'host', 'printf', 'a b']),
                (['host'], 1, 0, None),
                (['--key', str(key), 'host', 'printf', 'a b'],
                 0, 0, ['-A', 'host', 'printf', 'a b']),
            ]
            for options in (
                ['-p', '2222', '--key', str(key), 'host'],
                ['--key', str(key), '-p2222', 'host'],
                ['host', '-p', '2222', '--key', str(key)],
                ['-vp2222', 'host', '--key', str(key)],
                ['-vp', '2222', 'host', '--key', str(key)],
                ['-o', 'ProxyCommand=ssh jump -W %h:%p', 'host', '--key', str(key)],
            ):
                forwarded = options.copy()
                index = forwarded.index('--key')
                del forwarded[index:index + 2]
                cases.append((options + ['printf', '--key', 'remote value'], 0, 0,
                              ['-A', *forwarded, 'printf', '--key', 'remote value']))
            cases.append((['--key', str(key), '--', 'host', 'printf', '--key'],
                          0, 0, ['-A', '--', 'host', 'printf', '--key']))
            for args, add_status, ssh_status, expected in cases:
                with self.subTest(args=args, add_status=add_status):
                    (tmp / 'args').unlink(missing_ok=True)
                    (tmp / 'tmux-log').unlink(missing_ok=True)
                    result = subprocess.run([str(SCRIPT), *args],
                                            env=dict(env, GIT_KEY_PATH="/nonexistent/default" if "--key" in args else str(key),
                                                     ADD_STATUS=str(add_status),
                                                     SSH_STATUS=str(ssh_status)),
                                            capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, add_status or ssh_status, result.stderr)
                    self.assertEqual((tmp / 'key-log').read_text().strip(), str(key))
                    tmux_calls = (tmp / 'tmux-log').read_text().splitlines()
                    expected_tmux = ['set-option -pu -t %1 @ssh_alias']
                    if expected is not None:
                        expected_tmux.insert(0, 'set-option -p -t %1 @ssh_alias host')
                    self.assertEqual(tmux_calls, expected_tmux)
                    self.assertIn('Starting temporary SSH agent', result.stderr)
                    self.assertEqual(result.stdout, '' if expected is None else '{"ok":true}\n')
                    if expected is None:
                        self.assertFalse((tmp / 'args').exists())
                    else:
                        self.assertEqual(json.loads((tmp / 'args').read_text()), expected)

    def test_agent_lifecycle(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            self.install_agent(tmp, real=True)
            key = tmp / 'key'
            key.touch()
            for name, body in (('ssh-add', 'exit "$ADD_STATUS"'), ('ssh', 'exit 17')):
                executable = tmp / name
                executable.write_text('#!/bin/sh\n' + body + '\n')
                executable.chmod(0o755)
            env = dict(self.env, HOME=str(tmp), PATH=f'{tmp}:{os.environ["PATH"]}')
            for add_status in (0, 1):
                with self.subTest(add_status=add_status):
                    result = subprocess.run([str(SCRIPT), '--key', str(key), 'host'],
                                            env=dict(env, ADD_STATUS=str(add_status)),
                                            capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, add_status or 17, result.stderr)
            pids = list(map(int, (self.home / 'agent-pids').read_text().splitlines()))
            self.assertEqual(len(pids), 2)
            # OpenSSH polls command exit on a roughly 10-second timer.
            deadline = time.monotonic() + 15
            while any(process_running(pid) for pid in pids) and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertFalse(any(process_running(pid) for pid in pids),
                             'OpenSSH did not automatically stop its agents')

    def test_forward_agent_config_cannot_override_selected_agent(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            self.install_agent(tmp)
            key = tmp / 'key'
            key.touch()
            add = tmp / 'ssh-add'
            add.write_text('#!/bin/sh\nexit 0\n')
            add.chmod(0o755)
            config = tmp / 'config'
            config.write_text('Host *\n ForwardAgent /tmp/other-agent\n'
                              ' IdentityAgent /tmp/other-agent\n AddKeysToAgent yes\n')
            result = subprocess.run(
                [str(SCRIPT), '-F', str(config), '--key', str(key), 'example.invalid', '-G'],
                env=dict(self.env, HOME=str(tmp), PATH=f'{tmp}:{os.environ["PATH"]}'),
                capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            settings = dict(line.split(' ', 1) for line in result.stdout.splitlines())
            self.assertEqual(settings['forwardagent'], settings['identityagent'])
            self.assertNotEqual(settings['forwardagent'], '/tmp/other-agent')
            self.assertEqual(settings['addkeystoagent'], 'false')

    def test_default_key_selection(self):
        cases = [
            (['id_rsa', 'id_ed25519'], '', None, 'id_ed25519'),
            (['id_rsa', 'id_ed25519.pub'], '', None, 'id_rsa'),
            (['custom_key'], '', None, None),
            (['id_ed25519', 'custom_key'], 'custom_key', None, 'custom_key'),
            (['id_ed25519', 'custom_key'], 'missing', 'custom_key', 'custom_key'),
            (['id_ed25519'], 'missing', None, None),
            (['id_ed25519'], '', 'missing', None),
        ]
        for files, configured, explicit, expected in cases:
            with self.subTest(files=files, configured=configured, explicit=explicit):
                with tempfile.TemporaryDirectory() as directory:
                    home = Path(directory)
                    self.install_agent(home)
                    keys = home / '.ssh'
                    keys.mkdir()
                    for name in files:
                        (keys / name).touch()
                    # Fail key loading deliberately, recording selection without using a key.
                    add = home / 'ssh-add'
                    add.write_text('#!/bin/sh\nprintf "%s\\n" "$1" > "$HOME/selected"\nexit 1\n')
                    add.chmod(0o755)
                    args = [str(SCRIPT), 'dev-server']
                    if explicit:
                        args += ['--key', str(keys / explicit)]
                    result = subprocess.run(args, capture_output=True, text=True, timeout=20,
                        env=dict(self.env, HOME=directory, TMUX_PANE='',
                                 PATH=f'{directory}:{os.environ["PATH"]}',
                                 GIT_KEY_PATH=str(keys / configured) if configured else ''))
                    self.assertEqual(result.returncode, 1)
                    if expected:
                        self.assertEqual((home / 'selected').read_text().strip(), str(keys / expected))
                    else:
                        self.assertFalse((home / 'selected').exists())
                        self.assertNotIn('Starting temporary SSH agent', result.stdout)
                        self.assertIn('Error:', result.stderr)

    def test_zsh_command_with_spaces_in_repo_path(self):
        with tempfile.TemporaryDirectory() as directory:
            repo_link = Path(directory) / 'repo with spaces'
            repo_link.symlink_to(ROOT, target_is_directory=True)
            result = subprocess.run(
                ['zsh', '-f', '-c', 'source "$ZSH_CUSTOM/custom.zsh"; eval "sshk --help"'],
                cwd=directory,
                env=dict(self.env, HOME=directory, TMUX='', TMUX_PANE='',
                         ZSH_CUSTOM=str(repo_link / 'config/omz_custom')),
                capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('Usage: sshk [--key path] [ssh options] <host|user@ip>', result.stdout)
            self.assertIn('--key', result.stdout)

    def test_completion_routing_and_alias_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(['zsh', '-f', '-c', r'''
                alias sshk='old-command'
                compdef() { print -r -- "registered:$*"; }
                source "$ZSH_CUSTOM/custom.zsh"
                (( $+functions[sshk] && ! $+aliases[sshk] )) || exit 1
                _ssh() { print -r -- "$service:$CURRENT:${(j:,:)words}"; }
                _ssh_hosts() { print hosts; }
                compset() { :; }
                _sshk_keys() { print keys; }
                _describe() { print -rl -- "${options[@]}"; }
                words=(sshk dev); CURRENT=2; _sshk
                words=(sshk host --key ''); CURRENT=4; _sshk
                words=(sshk host --key '/key with spaces' -p ''); CURRENT=6; _sshk
                words=(sshk host --); CURRENT=3; PREFIX=--; _sshk
                PREFIX=''
                words=(sshk -o --key host --key ''); CURRENT=6; _sshk
                words=(sshk host printf --key ''); CURRENT=5; _sshk
            '''], cwd=directory,
                env=dict(self.env, HOME=directory, TMUX='', TMUX_PANE='',
                         ZSH_CUSTOM=str(ROOT / 'config/omz_custom')),
                capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = result.stdout.splitlines()
            self.assertEqual(lines[:4], ['registered:_sshk sshk', 'hosts',
                                         'keys', 'ssh:4:ssh,host,-p,'])
            self.assertIn('--key', lines[4])
            self.assertIn('--help', lines[5])
            self.assertIn('--hc', lines[6])
            self.assertEqual(lines[7:], ['keys', 'ssh:5:ssh,host,printf,--key,'])

    def test_private_key_candidates(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            keys = home / '.ssh'
            keys.mkdir()
            (keys / 'work key').write_text('-----BEGIN OPENSSH PRIVATE KEY-----\n')
            (keys / 'rsa_key').write_text('-----BEGIN RSA PRIVATE KEY-----\n')
            (keys / 'public.pub').write_text('ssh-ed25519 public-key-placeholder\n')
            (keys / 'config').write_text('Host dev-server\n')
            (keys / 'known_hosts').touch()
            (keys / 'subdirectory').mkdir()
            result = subprocess.run(['zsh', '-f', '-c', r'''
                source "$ZSH_CUSTOM/custom.zsh"
                _wanted() { print -rl -- "$@"; }
                _files() { print browse-path; }
                PREFIX=''; _sshk_keys
                PREFIX='./'; _sshk_keys
            '''], cwd=directory,
                env=dict(self.env, HOME=directory, TMUX='', TMUX_PANE='',
                         ZSH_CUSTOM=str(ROOT / 'config/omz_custom')),
                capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = result.stdout.splitlines()
            self.assertIn('work key', lines)
            self.assertIn('rsa_key', lines)
            for excluded in ('public.pub', 'config', 'known_hosts', 'subdirectory'):
                self.assertNotIn(excluded, lines)
            self.assertEqual(lines[-1], 'browse-path')

    def test_usage_errors(self):
        for args in ([], ['host', '--key'], ['host', '--key', '/nonexistent/key'], ['-A'], ['-p'], ['--'], ['host', '-p']):
            with self.subTest(args=args):
                result = subprocess.run([str(SCRIPT), *args], capture_output=True, env=self.env, timeout=20)
                self.assertEqual(result.returncode, 1)
        result = subprocess.run([str(SCRIPT), '--help'], capture_output=True, env=self.env, timeout=20)
        self.assertEqual(result.returncode, 0)


if __name__ == '__main__':
    unittest.main()

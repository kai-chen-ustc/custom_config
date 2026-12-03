"""Exercise real Zsh completion; never execute the completed SSH command."""
import os
from contextlib import contextmanager
from pathlib import Path
import pty
import re
import select
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


def read_until(master, marker):
    output = b''
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if select.select([master], [], [], 0.05)[0]:
            chunk = os.read(master, 65536)
            if not chunk:
                break
            output += chunk
            if marker in output:
                return re.sub(rb'\x1b\[[0-?]*[ -/]*[@-~]', b'', output)
    raise AssertionError(f'Terminal did not reach {marker!r}: {output!r}')


@contextmanager
def completion_shell(home, setup):
    master, slave = pty.openpty()
    try:
        process = subprocess.Popen(['zsh', '-f'], stdin=slave, stdout=slave, stderr=slave,
            cwd=home, env=dict(os.environ, HOME=str(home), ZDOTDIR=str(home), TERM='xterm',
                              ZSH_CUSTOM=str(ROOT / 'config/omz_custom'), TMUX='', TMUX_PANE=''))
    except BaseException:
        os.close(master)
        raise
    finally:
        os.close(slave)
    try:
        os.write(master, b'autoload -Uz compinit; compinit -D; ' + setup +
                 b'capture-buffer() { print -r -- "BUFFER=$BUFFER"; printf "\\036DONE\\037"; }; '
                 b'zle -N capture-buffer; bindkey "^X" capture-buffer; '
                 b"PS1=$'\\036READY\\037'\n")
        read_until(master, b'\x1eREADY\x1f')
        yield master
    finally:
        try:
            process.kill()
            process.wait(timeout=5)
        finally:
            os.close(master)


def complete(master, command):
    try:
        os.write(master, command + b'\x18')
        return read_until(master, b'\x1eDONE\x1f')
    finally:
        os.write(master, b'\x03\x15\x18')
        output = read_until(master, b'\x1eDONE\x1f')
        if b'BUFFER=\r\n' not in output:
            raise AssertionError(f'Terminal input was not cleared: {output!r}')


class InteractiveCompletionTest(unittest.TestCase):
    def test_generated_shared_entry_completes_hosts_with_space_paths(self):
        for home_name in ('home', 'home with spaces'):
            for mode in ('link', 'copy'):
                with self.subTest(home=home_name, mode=mode), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    home = root / home_name
                    keys = home / '.ssh'
                    keys.mkdir(parents=True)
                    source = root / 'shared source.conf'
                    source.write_text('Host shared-alpha shared-beta\n'
                                      '    HostName example.invalid\n    User fixture-user\n')
                    (keys / 'config.local').write_text('Host shared-local\n')
                    override = root / 'override.conf'
                    override.write_text('Host override-alpha override-beta\n')
                    env = dict(os.environ, HOME=str(home), TERM='xterm',
                               ZSH_CUSTOM=str(ROOT / 'config/omz_custom'), TMUX='', TMUX_PANE='')
                    result = subprocess.run(['/bin/bash', str(ROOT / 'bin/setup-ssh'), 'install',
                                             '--source', str(source), '--mode', mode],
                                            env=env, capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    result = subprocess.run(['ssh', '-T', '-G', '-F', str(keys / 'config'),
                                             'shared-alpha'], capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('hostname example.invalid\n', result.stdout)
                    self.assertIn('user fixture-user\n', result.stdout)
                    with completion_shell(home, b'source "$ZSH_CUSTOM/custom.zsh"; '
                                          b'source "$ZSH_CUSTOM/custom.zsh"; ') as master:
                        for command in ('ssh', 'scp', 'sshk'):
                            with self.subTest(command=command):
                                output = complete(master, (command + ' shared-\t').encode())
                                for host in (b'shared-alpha', b'shared-beta', b'shared-local'):
                                    self.assertIn(host, output)
                                output = complete(master, (command + ' -F ' + str(override) + ' override-\t').encode())
                                self.assertIn(b'override-alpha', output)
                                self.assertIn(b'override-beta', output)
                                self.assertNotIn(b'shared-alpha', output)

    def test_hosts_and_private_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            keys = Path(directory, '.ssh')
            keys.mkdir()
            (keys / 'config').write_text(
                'Host alpha-server beta-server\n  HostName example.invalid\nInclude extra.conf\n')
            (keys / 'extra.conf').write_text('Host gamma-server\n  HostName example.invalid\n')
            for name in ('work_key', 'personal_key'):
                (keys / name).write_text('-----BEGIN OPENSSH PRIVATE KEY-----\n')
            (keys / 'public.pub').write_text('ssh-ed25519 placeholder\n')
            Path(directory, 'unrelated-file').touch()
            with completion_shell(directory,
                    b'zstyle ":completion:*:*:*:*:*" menu select; unsetopt menu_complete; setopt auto_menu; '
                    b'zstyle ":completion:*" matcher-list "m:{a-z}={A-Z}" "r:|=*" "l:|=* r:|=*"; '
                    b'source "$ZSH_CUSTOM/custom.zsh"; ') as master:
                output = complete(master, b'sshk \t')
                for host in (b'alpha-server', b'beta-server', b'gamma-server'):
                    self.assertIn(host, output)
                self.assertNotIn(b'unrelated-file', output)
                output = complete(master, b'sshk alpha-server --key \t')
                for key in (b'work_key', b'personal_key', b'private keys in ~/.ssh'):
                    self.assertIn(key, output)
                self.assertNotIn(b'public.pub', output)
                self.assertNotIn(b'unrelated-file', output)
                self.assertIn(str(keys / 'work_key').encode(),
                              complete(master, b'sshk alpha-server --key work\t'))
                for command, expected in (
                    (b'sshk --\t', b'--key'),
                    (b'sshk --k\t', b'--key'),
                    (b'sshk alpha-server --\t', b'--key'),
                    (b'sshk --key \t', b'private keys in ~/.ssh'),
                    (b'sshk --key work\t', str(keys / 'work_key').encode()),
                    (b'sshk --key /tmp/example-key \t', b'alpha-server'),
                    (b'sshk -p 2222 \t', b'alpha-server'),
                    (b'sshk -vp2222 --key /tmp/example-key \t', b'alpha-server'),
                    (b'sshk -p 2222 --key \t', b'private keys in ~/.ssh'),
                    (b'sshk alpha-server -p 2222 --key work\t', str(keys / 'work_key').encode()),
                    (b'sshk alpha-server -p 2222 --\t', b'--key'),
                ):
                    with self.subTest(command=command):
                        output = complete(master, command)
                        self.assertIn(expected, output)
                        self.assertNotIn(b'unrelated-file', output)
                        self.assertNotIn(b'public.pub', output)
                        self.assertNotIn(b'possibilities', output)

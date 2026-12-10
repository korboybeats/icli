#!/usr/bin/env python3
"""Device acceptance tests. Set ICLI_SSH_PASSWORD or use an SSH key.

The TestHost is a separate, test-only app and is not shipped in icli packages.
Results describe observed behavior; a command returning success is not an oracle.
"""
import argparse
import base64
import json
import math
import os
import plistlib
import hashlib
import re
from pathlib import Path
import shlex
import signal
import struct
import subprocess
import sys
import tempfile
import time
import uuid
import zlib
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = 'dev.owngoal.icli.TestHost'
STATE = '/var/mobile/Library/Caches/icli-testhost/state.json'
CASES = []


def case(name, group, tools):
    def register(fn):
        CASES.append((name, group, tools, fn))
        return fn
    return register


# Where each layout's package puts icli, as the SSH shell names it: a RootHide
# shell sees the jbroot as /.
BINARIES = {'rootless': '/var/jb/usr/bin/icli', 'roothide': '/usr/bin/icli', 'rootful': '/usr/bin/icli'}


class Device:
    def __init__(self, layout='rootless'):
        self.env = os.environ.copy()
        self.password = self.env.get('ICLI_SSH_PASSWORD', '')
        self.prefix = ['sshpass', '-e'] if self.password else []
        if self.password:
            self.env['SSHPASS'] = self.password
        self.host = self.env.get('ICLI_SSH_HOST', '127.0.0.1')
        self.port = self.env.get('ICLI_SSH_PORT', '2333')
        self.user = self.env.get('ICLI_SSH_USER', 'mobile')
        self.root_only = self.env.get('ICLI_TEST_ROOT_ONLY') == '1'
        self.binary = self.env.get('ICLI_BINARY') or BINARIES[layout]
        self.options = ['-o', 'ConnectTimeout=10', '-o', 'StrictHostKeyChecking=accept-new',
                        '-o', 'UserKnownHostsFile=' + str(ROOT / '.build/acceptance-known-hosts')]
        # One shared connection: a fresh SSH login costs about 0.4 s per
        # command, a multiplexed one under 0.1 s. The socket lives in the
        # temporary directory because a socket path is limited to 104 bytes.
        # Logins that must authenticate for themselves skip the shared one.
        self.direct_options = list(self.options)
        if self.env.get('ICLI_SSH_MULTIPLEX', '1') != '0':
            control = Path(tempfile.gettempdir()) / f'icli-acceptance-{os.getuid()}-%C'
            # A reboot can kill sshd without closing the connection; keepalives
            # end a dead shared connection in seconds instead of hanging every
            # command multiplexed through it.
            self.options += ['-o', 'ControlMaster=auto', '-o', 'ControlPath=' + str(control),
                             '-o', 'ControlPersist=60', '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=3']
        # An icli lease this run holds; every command passes its token.
        self.lease = None
        self.trace = []
        self.observations = []
        self.layout = layout
        self.jbroot = '/var/jb'
        self.demote = None

    def configure(self):
        # icli works on physical paths; a RootHide shell sees the jbroot as /
        # and the physical root under /rootfs, so shell checks translate paths.
        self.jbroot = self.cli('env')['jbroot'].rstrip('/') or '/'
        # Cases that check a command fails without privileges run it as mobile;
        # a root login drops to mobile through the bootstrap's sudo or su.
        if self.user == 'root' and not self.root_only:
            for demote in ['sudo -n -H -u mobile', 'su mobile -c']:
                self.demote = demote
                if self.run('id -u', unprivileged=True).stdout.strip() == '501':
                    break
                self.demote = None

    @property
    def can_drop_privileges(self):
        return not self.root_only and (self.user != 'root' or self.demote is not None)

    def jb(self, path):
        """Physical path of a path inside the bootstrap."""
        return path if self.jbroot == '/' else self.jbroot + path

    @property
    def install_prefix(self):
        """Where dpkg places a package's absolute paths."""
        return self.jbroot if self.layout == 'roothide' else ''

    def sh(self, path):
        """The shell's name for a physical path."""
        if self.layout != 'roothide':
            return path
        if path == self.jbroot or path.startswith(self.jbroot + '/'):
            return path[len(self.jbroot):] or '/'
        for alias in ['/private/var/containers/', '/var/containers/']:
            if self.jbroot.startswith('/var/containers/') and path.startswith(alias):
                stripped = '/var/containers/' + path[len(alias):]
                if stripped.startswith(self.jbroot + '/'):
                    return stripped[len(self.jbroot):]
        return '/rootfs' + path

    def run(self, command, timeout=35, sudo=False, unprivileged=False, input=None):
        command = shlex.join(command) if isinstance(command, list) else command
        # sudo and su clear the environment, so the token goes on icli's own
        # command line. A command that starts some other way runs without it.
        if self.lease and (command == self.binary or command.startswith(self.binary + ' ')):
            command = shlex.join(['env', 'ICLI_LEASE=' + self.lease]) + ' ' + command
        # A root login is already privileged, for a device without sudo.
        sudo = sudo and self.user != 'root'
        if sudo:
            command = 'sudo -S -p "" ' + command
            input = self.password + '\n' + (input or '')
        if unprivileged and self.user == 'root':
            assert self.demote, 'a root login found no sudo or su to run a command as mobile'
            command = self.demote + ' ' + (shlex.quote(command) if self.demote.startswith('su ') else command)
        start = time.monotonic()
        # Exit 255 is ssh's own failure (a dropped or refused login), not the
        # command's; some guests refuse a password login now and then.
        for attempt in range(4):
            result = subprocess.run(self.prefix + ['ssh', '-p', self.port] + self.options +
                                    [self.user + '@' + self.host, command],
                                    env=self.env, input=input or '',
                                    capture_output=True, text=True, timeout=timeout)
            ssh_failed = result.returncode == 255 and ('Permission denied' in result.stderr or 'Connection' in result.stderr)
            if not ssh_failed:
                break
            time.sleep(1 + attempt)
        trace = {'command': command, 'exit': result.returncode,
                           'seconds': round(time.monotonic()-start, 3),
                           'stdout': result.stdout[:12000], 'stderr': result.stderr[:2000]}
        # Direct env/CLI calls (for example lease operations) bypass cli().
        # Record their actual argv too, without treating shell scripts as an
        # executed command just because their text contains the binary name.
        try:
            words = shlex.split(command)
            if words[:1] == ['env']:
                words = words[1:]
                while words and re.match(r'^[A-Za-z_][A-Za-z_0-9]*=', words[0]):
                    words = words[1:]
            if words[:1] == [self.binary] and not any(
                    w in {';', '&&', '||', '|', '&'} or w.startswith(('>', '<')) for w in words[1:]):
                trace['cli_arguments'] = words[1:]
        except ValueError:
            pass
        self.trace.append(trace)
        result.icli_trace = trace
        return result

    def cli(self, *arguments, expected=0, timeout=35, sudo=False, unprivileged=False, input=None):
        result = self.run([self.binary] + list(arguments), timeout=timeout, sudo=sudo, unprivileged=unprivileged, input=input)
        result.icli_trace['cli_arguments'] = list(arguments)
        assert expected is None or result.returncode == expected, f'exit {result.returncode}, expected {expected}: {result.stdout[:1000]} {result.stderr[:500]}'
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise AssertionError(f'not JSON: {result.stdout[:1000]}') from error

    def cli_env(self, env, *arguments, expected=0, lease=True, input=None, timeout=35):
        """Runs icli with extra environment variables. lease=False leaves out
        the run's lease token, as another agent's command would."""
        variables = dict(env)
        if lease and self.lease and 'ICLI_LEASE' not in variables:
            variables['ICLI_LEASE'] = self.lease
        command = ['env'] + [f'{key}={value}' for key, value in variables.items()] + [self.binary] + list(arguments)
        result = self.run(command, timeout=timeout, input=input)
        result.icli_trace['cli_arguments'] = list(arguments)
        assert expected is None or result.returncode == expected, f'exit {result.returncode}, expected {expected}: {result.stdout[:1000]} {result.stderr[:500]}'
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise AssertionError(f'not JSON: {result.stdout[:1000]}') from error

    def upload(self, local, remote):
        for attempt in range(4):
            copied = subprocess.run(self.prefix + ['scp', '-q', '-r', '-P', self.port] + self.options +
                                    [str(local), self.user + '@' + self.host + ':' + self.sh(remote)], env=self.env)
            if copied.returncode == 0:
                return
            time.sleep(1 + attempt)
        copied.check_returncode()

    def state(self):
        result = self.run(['cat', self.sh(STATE)])
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def wait_state(self, key, value, timeout=4):
        deadline = time.monotonic() + timeout
        while True:
            state = self.state()
            if state.get(key) == value or time.monotonic() > deadline:
                assert state.get(key) == value, f'{key}: {state.get(key)!r}, wanted {value!r}'
                return state
            time.sleep(0.1)

    def last_url(self):
        """The last URL TestHost handled, without the fixture's nonce."""
        return self.state().get('last_url', '').split('?')[0]

    def fixture(self, action='reset', timeout=5):
        # TestHost records each URL after handling it, so a fresh nonce in the
        # URL shows when this one is done, with no fixed sleep.
        self.cli('app', 'launch', BUNDLE)
        url = f'icli-test://{action}?nonce={uuid.uuid4().hex}'
        self.cli('url', 'open', url)
        deadline = time.monotonic() + timeout
        while True:
            try:
                if self.state().get('last_url') == url:
                    return
            except (AssertionError, json.JSONDecodeError):
                pass  # TestHost has not written its state yet
            assert time.monotonic() < deadline, f'TestHost did not handle {action} within {timeout} s'
            time.sleep(0.05)

    def springboard_pid(self):
        """SpringBoard's pid outside any case's trace, or None."""
        trace, self.trace = self.trace, []
        try:
            result = self.run([self.binary, 'status'], timeout=20)
            return json.loads(result.stdout).get('springboard_pid') if result.returncode == 0 else None
        except (json.JSONDecodeError, subprocess.TimeoutExpired):
            return None
        finally:
            self.trace = trace

    def passcode_enabled(self):
        return self.cli('device', 'info')['lock']['passcode_enabled']

    def unlock_wait(self):
        """Seconds an operator has to enter the passcode, from ICLI_UNLOCK_WAIT (0: no operator)."""
        return float(self.env.get('ICLI_UNLOCK_WAIT', '0'))

    def can_unlock_after_lock(self):
        if self.env.get('ICLI_TEST_SAVED_UNLOCK') == '1':
            checked = self.cli('unlock', '--check', timeout=60)
            assert checked['result'] == 'check_passed' and not checked['attempted'], checked
            return True
        return self.unlock_wait() > 0

    def wait_unlocked(self, reason):
        if self.env.get('ICLI_TEST_SAVED_UNLOCK') == '1':
            self.cli('unlock', timeout=60)
            info = self.cli('screen', 'info')
            assert not info['locked'] and not info['screen_off'], info
            return info
        deadline = time.monotonic() + max(self.unlock_wait(), 30)
        print(f'[{reason}] waiting up to {int(deadline - time.monotonic())} s for the device to be unlocked', flush=True)
        while time.monotonic() < deadline:
            self.cli('button', 'wake', expected=None)
            info = self.cli('screen', 'info', expected=None)
            if info.get('locked') is False and info.get('screen_off') is False:
                return info
            time.sleep(2)
        raise AssertionError(f'device still locked after {reason}')

    def install(self):
        version = plistlib.loads((ROOT / 'Resources/Info.plist').read_bytes())['CFBundleShortVersionString']
        arch = {'rootless': 'iphoneos-arm64', 'roothide': 'iphoneos-arm64e', 'rootful': 'iphoneos-arm'}[self.layout]
        package = ROOT / f'.build/com.korboy.icli_{version}_{arch}.deb'
        subprocess.run([str(ROOT / 'packaging/build-deb.sh'), self.layout], cwd=ROOT, check=True)
        subprocess.run(self.prefix + ['scp', '-P', self.port] + self.options +
                       [str(package), self.user + '@' + self.host + ':/tmp/icli-acceptance.deb'], env=self.env, check=True)
        result = self.run(['dpkg', '-i', '/tmp/icli-acceptance.deb'], sudo=True)
        assert result.returncode == 0, result.stdout + result.stderr


def refused_unprivileged(d, *arguments, input=None):
    """Checks that mobile cannot run a privileged command. A root login runs it
    as mobile, and skips the check when it has no way to drop privileges."""
    if not d.can_drop_privileges:
        reason = 'the root-only test profile was requested.' if d.root_only else (
            'the root login has neither sudo nor su to run it as mobile.')
        d.observations.append(f'icli {" ".join(arguments[:3])} was not checked unprivileged: '
                              + reason)
        return None
    return d.cli(*arguments, expected=1, unprivileged=True, input=input)


@case('device_snapshot', 'runtime', ['device info', 'screen info'])
def device_snapshot(d):
    info = d.cli('device', 'info')
    assert info['jailbreak']['layout'] == d.layout
    assert info['memory_bytes'] > 0 and info['processor_count'] > 0
    screen = d.cli('screen', 'info')
    assert screen['width'] > 0 and screen['height'] > 0 and screen['scale'] >= 1


@case('file_roundtrip', 'runtime', ['fs write', 'fs read', 'fs ls'])
def files(d):
    path = '/tmp/icli-acceptance'
    d.cli('fs', 'write', path+'/text.txt', 'icli 中文 🌱\nsecond line')
    assert d.cli('fs', 'read', path+'/text.txt')['content'] == 'icli 中文 🌱\nsecond line'
    data = bytes(range(256))
    encoded = base64.b64encode(data).decode()
    d.cli('fs', 'write', path+'/binary.bin', encoded, '--encoding', 'base64')
    assert base64.b64decode(d.cli('fs', 'read', path+'/binary.bin', '--binary')['content']) == data
    assert d.cli('fs', 'read', path+'/binary.bin', '--limit', '8')['truncated']
    tail = d.cli('fs', 'read', path+'/binary.bin', '--binary', '--offset', '250')
    assert base64.b64decode(tail['content']) == data[250:] and not tail['truncated']
    window = d.cli('fs', 'read', path+'/binary.bin', '--binary', '--offset', '10', '--limit', '4')
    assert base64.b64decode(window['content']) == data[10:14] and window['truncated']
    past = d.cli('fs', 'read', path+'/binary.bin', '--binary', '--offset', '999')
    assert past['content'] == '' and not past['truncated'] and past['size'] == 256
    assert {entry['name'] for entry in d.cli('fs', 'ls', path)['entries']} >= {'text.txt', 'binary.bin'}
    d.cli('fs', 'read', path+'/missing', expected=1)
    d.cli('fs', 'read', path+'/binary.bin', '--offset=-1', expected=1)
    d.cli('fs', 'write', path+'/bad.bin', '%%%invalid', '--encoding', 'base64', expected=1)
    d.cli('fs', 'read', path+'/text.txt', '--limit=-1', expected=1)
    d.cli('fs', 'write', path+'/bad.txt', 'text', '--encoding', 'unknown', expected=1)


@case('probe_script', 'runtime', ['probe'])
def probe_script(d):
    # The result comes back on stdout as one JSON line {ok, result|error, output};
    # the script's own console output stays inside `output`.
    arithmetic = d.cli('probe', '-e', '1 + 2')
    assert arithmetic['ok'] and arithmetic['result'] == '3' and arithmetic['output'] == '', arithmetic
    # The ObjC reflection bridge reaches a framework class and its methods.
    name = d.cli('probe', '-e', "ObjC.use('NSProcessInfo').processInfo().processName()")
    assert name['ok'] and name['result'], name
    methods = d.cli('probe', '-e', "ObjC.use('NSString').$isClass + ',' + ObjC.classes.NSFileManager.$isClass")
    assert methods['ok'] and methods['result'] == 'true,true', methods
    # console output is collected, not printed to stdout beside the JSON line.
    printed = d.cli('probe', '-e', "console.log('hi from probe'); 42")
    assert printed['ok'] and printed['result'] == '42' and printed['output'] == 'hi from probe\n', printed
    # api() reaches icli's own capabilities in process.
    env = d.cli('probe', '-e', "api('env.info').spawns_processes")
    assert env['ok'] and env['result'] == 'false', env
    services = d.cli('probe', '-e', "api('svc.list').count > 0")
    assert services['ok'] and services['result'] == 'true', services
    # The source may also come from stdin.
    stdin = d.cli('probe', '-', input="'from ' + 'stdin'")
    assert stdin['ok'] and stdin['result'] == 'from stdin', stdin
    # fs is reachable with icli's own file access.
    probe_file = '/tmp/icli-probe-acceptance.txt'
    try:
        wrote = d.cli('probe', '-e', f"fs.write({probe_file!r}, 'probed'); fs.read({probe_file!r})")
        assert wrote['ok'] and wrote['result'] == 'probed', wrote
    finally:
        d.run(['rm', '-f', d.sh(probe_file)])
    # A thrown script is an answer with ok:false, and the command exits nonzero.
    threw = d.cli('probe', '-e', "throw new Error('boom')", expected=1)
    assert not threw['ok'] and 'boom' in threw['error'], threw
    # A selector the object does not answer is reported, not crashed through.
    refused = d.cli('probe', '-e', "ObjC.use('NSProcessInfo').processInfo().noSuchSelector()", expected=1)
    assert not refused['ok'] and 'does not respond to' in refused['error'], refused
    # Params JSON cannot hold, a path with no file-system form and half an
    # emoji are answers too, never a crash that loses the line.
    encoded = d.cli('probe', '-e', "api('env.info', {n: NaN, d: new Date(0)}).spawns_processes")
    assert encoded['ok'] and encoded['result'] == 'false', encoded
    empty = d.cli('probe', '-e', "fs.stat('')", expected=1)
    assert not empty['ok'] and 'Invalid argument' in empty['error'], empty
    half = d.cli('probe', '-e', "console.log('kept'); console.log('\\ud83d'); 1")
    assert half['ok'] and half['result'] == '1' and half['output'] == 'kept\n\ufffd\n', half
    # alloc().init() on a real allocation, collected many times over, must not
    # over-release; a JS function passed for a block is refused, not called.
    owned = d.cli('probe', '-e', "for (var i = 0; i < 20000; i++) ObjC.use('NSObject').alloc().init();"
                  "var junk = []; for (var j = 0; j < 300000; j++) junk.push({j: j}); 'owned'")
    assert owned['ok'] and owned['result'] == 'owned', owned
    block = d.cli('probe', '-e', "ObjC.use('NSMutableArray').arrayWithObject_('x').enumerateObjectsUsingBlock_(function () {})", expected=1)
    assert not block['ok'] and 'block argument' in block['error'], block
    # A leading underscore stays part of a private method's name.
    private = d.cli('probe', '-e', "ObjC.use('NSObject').new()._isDeallocating()")
    assert private['ok'] and private['result'] == 'false', private
    # A script that cannot be read is answered on the same JSON line.
    missing = d.cli('probe', '/no/such/icli-probe-script.js', expected=1)
    assert not missing['ok'] and 'cannot read script' in missing['error'] and missing['output'] == '', missing
    d.observations.append('icli probe evaluates JavaScript inline in the icli process: the ObjC bridge, fs and api() into icli all work, console output is captured into the result, and a thrown script is a nonzero answer rather than a crash.')


@case('ax_tree_and_tap', 'ax', ['ui tree', 'ui tap'])
def ax_tree(d):
    d.fixture()
    # Cold launching TestHost after installation can precede AX registration.
    deadline = time.monotonic() + 5
    while True:
        ready = d.cli('ui', 'tree', expected=None)
        if any(e.get('identifier') == 'counter.increment' for e in ready.get('elements', [])):
            break
        assert time.monotonic() < deadline, 'TestHost accessibility did not become ready: ' + str(ready)
        time.sleep(0.3)
    tree = d.cli('ui', 'tree')
    assert tree['source'] == 'ax' and tree['count'] > 3
    assert any(e.get('label') == 'Increment' for e in tree['elements'])
    d.cli('ui', 'tap', 'Increment', '--match', 'exact')
    time.sleep(0.2)
    assert d.state()['counter'] == 1
    d.cli('ui', 'tap', 'no-such-element', expected=1)


@case('parallel_sessions', 'parallel', ['parallel info', 'parallel list', 'parallel create', 'parallel restart',
                                         'parallel release', 'ui tree', 'ui tap', 'screen tap', 'screen shot', 'screen ocr',
                                         'app frontmost'])
def parallel_sessions(d):
    """A hidden Calculator session, driven without the lease while Settings stays in front."""
    info = d.cli('parallel', 'info', expected=None)
    if info.get('error') == 'parallel_unavailable':
        assert d.run([d.binary, 'parallel', 'list']).returncode == 69
        d.observations.append('Parallel is not installed: only the parallel_unavailable answer (exit 69) was checked.')
        return
    assert info['protocol'] == info['client_protocol'], info
    calculator = 'com.apple.calculator'
    if not any(app.get('bundle_id') == calculator for app in d.cli('app', 'list')['apps']):
        d.observations.append('Parallel was not exercised: this device has no Calculator.')
        return
    d.cli('app', 'launch', 'com.apple.Preferences', '--wait-foreground')
    # Another runner's commands: the session's token authorizes them, not the lease.
    created = d.cli_env({}, 'parallel', 'create', calculator, '--launch', '--ttl', '120', lease=False)
    env = {'ICLI_PARALLEL_TOKEN': created['token'], 'ICLI_PARALLEL_GENERATION': str(created['generation'])}
    target = ['--parallel', created['session']]
    try:
        front = d.cli('app', 'frontmost')
        assert front['bundle_id'] == 'com.apple.Preferences' and front['verified'], front
        assert d.cli('ui', 'tree')['pid'] == front['pid']
        # A freshly launched app answers with placeholder elements until its
        # accessibility support has loaded, as on the physical screen.
        deadline = time.monotonic() + 5
        while not any(e.get('label') == 'equals' for e in d.cli_env(env, 'ui', 'tree', *target, lease=False)['elements']):
            assert time.monotonic() < deadline, 'Calculator accessibility did not become ready'
            time.sleep(0.3)
        for key in ['7', 'add', '8', 'equals']:
            d.cli_env(env, 'ui', 'tap', key, '--match', 'exact', *target, lease=False)
        tree = d.cli_env(env, 'ui', 'tree', *target, lease=False)
        assert any(e.get('label') == 'Result' and e.get('value') == '15' for e in tree['elements']), tree
        shot = d.cli_env(env, 'screen', 'shot', '--output', '/tmp/icli-parallel.png', *target, lease=False)
        assert shot['width'] == created['width'] and shot['coordinate_scale'] == 1, shot
        assert shot['parallel']['generation'] == created['generation'], shot
        d.run(['rm', '-f', '/tmp/icli-parallel.png'])
        ocr = d.cli_env(env, 'screen', 'ocr', *target, lease=False)
        assert any(b['text'].strip() == '15' for b in ocr['blocks']), ocr
        assert d.cli('app', 'frontmost')['bundle_id'] == 'com.apple.Preferences'
        restarted = d.cli_env(env, 'parallel', 'restart', *target, lease=False)
        assert restarted['generation'] == created['generation'] + 1, restarted
        stale = d.cli_env(env, 'screen', 'tap', '10', '10', *target, lease=False, expected=1)
        assert stale['error'] == 'stale_generation', stale
        tokenless = d.cli_env({}, 'screen', 'tap', '10', '10', *target, lease=False, expected=1)
        assert 'token' in tokenless['message'], tokenless
        wrong = d.cli_env({**env, 'ICLI_PARALLEL_TOKEN': 'not-the-token'}, 'parallel', 'status', *target, lease=False, expected=1)
        assert wrong['error'] == 'unauthorized', wrong
    finally:
        d.cli_env(env, 'parallel', 'release', *target, lease=False, expected=None)
    assert all(s['session'] != created['session'] for s in d.cli('parallel', 'list')['sessions'])
    d.observations.append('A hidden Calculator session computed 7+8=15 through ui tap, read back by ui tree and OCR, '
                          'without the lease, while Settings stayed the verified frontmost app.')


@case('ax_tap_ambiguous', 'ax', ['ui tap'])
def ax_tap_ambiguous(d):
    d.fixture()
    d.cli('url', 'open', 'icli-test://verified-duplicate')
    time.sleep(0.3)
    refused = d.cli('ui', 'tap', 'Increment', '--match', 'exact', expected=1)
    assert refused['error'] == 'ambiguous' and len(refused['matches']) == 2, refused
    assert d.state()['counter'] == 0
    d.cli('ui', 'tap', 'Increment', '--match', 'exact', '--index', '0')
    d.wait_state('counter', 1)
    # An exact match outranks partial ones; two partial matches stay ambiguous.
    d.fixture()
    d.fixture('partial-match')
    assert d.cli('ui', 'tap', 'Incr', expected=1)['error'] == 'ambiguous'
    d.cli('ui', 'tap', 'Increment')
    d.wait_state('counter', 1)


@case('ui_fill', 'ax', ['ui fill', 'input paste', 'input type'])
def ui_fill(d):
    d.fixture()
    d.cli('ui', 'fill', '--identifier', 'input.text', '--value', 'first')
    d.wait_state('text', 'first')
    d.cli('ui', 'fill', '--identifier', 'input.text', '--value', '中文 second')
    d.wait_state('text', '中文 second')
    d.cli('input', 'paste', 'third', '--clear')
    d.wait_state('text', 'third')
    d.cli('input', 'type', 'x', '--clear', '--submit')
    d.wait_state('text', 'x\n')
    d.cli('ui', 'fill', '--identifier', 'input.text')
    d.wait_state('text', '')


@case('ui_scroll_to', 'ax', ['ui scroll-to'])
def ui_scroll_to(d):
    d.fixture()
    point = ['--x', '180', '--y', '600']
    found = d.cli('ui', 'scroll-to', 'Row 19', '--match', 'exact', '--max-scrolls', '20', *point)
    assert found['found'] and found['scrolls'] > 0 and found['method'] == 'accessibility', found
    time.sleep(0.2)
    assert d.state()['scroll_y'] > 400
    # The list shows 100 points of 900: none may be skipped, wherever the point is,
    # and each must come back with a tap point inside the list.
    for row, args in [(row, args) for row in (2, 3, 7, 9, 13, 17) for args in (point, [])]:
        d.fixture()
        found = d.cli('ui', 'scroll-to', f'Row {row}', '--match', 'exact', '--max-scrolls', '20', *args)
        assert 550 <= found['element']['y'] <= 650, (row, found)
    d.fixture()
    d.cli('ui', 'scroll-to', 'Row 19', '--match', 'exact', '--max-scrolls', '20', *point)
    back = d.cli('ui', 'scroll-to', 'Row 0', '--match', 'exact', '--direction', 'up', '--max-scrolls', '20', *point)
    assert back['found'] and back['method'] == 'accessibility', back
    missing = d.cli('ui', 'scroll-to', 'no-such-row', '--match', 'exact', '--max-scrolls', '20', *point, expected=1)
    assert missing['error'] == 'not_found' and missing['reason'] == 'end_of_content', missing
    capped = d.cli('ui', 'scroll-to', 'no-such-row', '--direction', 'up', '--max-scrolls', '1', *point, expected=1)
    assert capped['reason'] == 'max_scrolls', capped


@case('ui_alert', 'ax', ['ui alert'])
def ui_alert(d):
    d.fixture()
    assert d.cli('ui', 'alert', 'accept', expected=1)['error'] == 'no_alert'
    d.cli('url', 'open', 'icli-test://alert')
    time.sleep(0.5)
    assert d.cli('ui', 'alert', 'accept')['tapped']
    d.wait_state('alert_result', 'Allow')
    d.fixture()
    d.cli('url', 'open', 'icli-test://alert')
    time.sleep(0.5)
    d.cli('ui', 'alert', 'dismiss')
    d.wait_state('alert_result', 'Don\u2019t Allow')
    d.fixture()
    d.cli('url', 'open', 'icli-test://alert-passcode')
    time.sleep(0.5)
    refused = d.cli('ui', 'alert', 'accept', expected=1)
    assert refused['error'] == 'human_required' and refused['kind'] == 'passcode', refused
    assert 'alert_result' not in d.state()
    d.cli('url', 'open', 'icli-test://reset')


@case('ui_prompt', 'ax', ['ui prompt', 'screen shot', 'screen describe'])
def ui_prompt(d):
    d.fixture()
    assert d.cli('ui', 'prompt')['human_required'] is False
    assert 'prompt' not in d.cli('screen', 'shot', '--output', '/tmp/icli-prompt.jpg')
    d.cli('url', 'open', 'icli-test://alert-passcode')
    time.sleep(0.5)
    for source in ('ax', 'any'):
        found = d.cli('ui', 'prompt', '--source', source)
        assert found['human_required'] and found['kind'] == 'passcode' and found['source'] == 'ax', found
    assert d.cli('screen', 'shot', '--output', '/tmp/icli-prompt.jpg', '--check-prompt')['prompt']['kind'] == 'passcode'
    assert d.cli('screen', 'describe')['prompt'] == 'passcode'
    d.cli('url', 'open', 'icli-test://reset')
    time.sleep(0.3)
    assert d.cli('screen', 'describe')['prompt'] is None
    d.cli('ui', 'prompt', '--source', 'nowhere', expected=1)
    d.run(['rm', '-f', '/tmp/icli-prompt.jpg'])


@case('ui_tree_sources', 'ax', ['ui tree'])
def ui_tree_sources(d):
    d.fixture()
    ax = d.cli('ui', 'tree')
    assert ax['source'] == 'ax' and ax['system_overlay'] is False, ax
    assert any(e['identifier'] == 'counter.increment' for e in ax['elements'])
    ocr = d.cli('ui', 'tree', '--source', 'ocr')
    assert ocr['source'] == 'ocr' and any('TestHost' in e['label'] for e in ocr['elements']), ocr
    assert d.cli('ui', 'tree', '--source', 'any')['source'] == 'ax'
    assert len(d.cli('ui', 'tree', '--source', 'ocr', '--limit', '2')['elements']) == 2
    d.cli('ui', 'tree', '--source', 'ocr', '--clickable-only', expected=1)
    d.cli('ui', 'tree', '--scope', 'elsewhere', expected=1)


COMPACT_TOKEN = re.compile(r'[^\s"]*"(?:[^"\\]|\\.)*"|\S+')


def parse_compact(text):
    """Reads --compact output back: the header's key=value fields, then each
    line's role, label, centre, size, key=value fields and flags."""
    def value(raw):
        return json.loads(raw) if raw[:1] == '"' or raw in ('true', 'false', 'null') or \
            re.fullmatch(r'-?\d+(\.\d+)?', raw) else raw
    lines = text.rstrip('\n').split('\n')
    header = {k: value(v) for k, v in (t.split('=', 1) for t in COMPACT_TOKEN.findall(lines[0]))}
    rows = []
    for line in lines[1:]:
        row, tokens = {'flags': set()}, COMPACT_TOKEN.findall(line)
        while not re.fullmatch(r'-?\d+,-?\d+', tokens[0]):
            token = tokens.pop(0)
            row['label' if token[0] == '"' else 'role'] = value(token)
        row['center'] = tuple(int(n) for n in tokens.pop(0).split(','))
        row['size'] = tuple(int(n) for n in tokens.pop(0).split('x'))
        for token in tokens:
            if '=' in token:
                key, raw = token.split('=', 1)
                row[key] = value(raw)
            else:
                row['flags'].add(token)
        rows.append(row)
    return header, rows


def round_half_up(number):
    # Swift's rounded() rounds halves away from zero; Python's round() to even.
    return int(math.floor(abs(number) + 0.5)) * (1 if number >= 0 else -1)


@case('compact_output', 'ax', ['ui tree', 'ui at', 'screen ocr'])
def compact_output(d):
    d.fixture()
    tree = d.cli('ui', 'tree')
    assert any(e['identifier'] == 'counter.increment' for e in tree['elements']), tree
    compact = d.run([d.binary, 'ui', 'tree', '--compact'])
    assert compact.returncode == 0, compact.stderr
    header, rows = parse_compact(compact.stdout)
    for key in ('count', 'truncated', 'system_overlay', 'source'):
        assert header[key] == tree[key], (key, header, tree[key])
    assert len(rows) == tree['count'] == len(tree['elements']), (len(rows), tree['count'])
    for element, row in zip(tree['elements'], rows):
        assert row['role'] == element['role'], (row, element)
        assert row.get('label', '') == element['label'], (row, element)
        assert row.get('id', '') == element['identifier'], (row, element)
        assert row.get('value', '') == element['value'], (row, element)
        assert row['center'] == (round_half_up(element['x']), round_half_up(element['y'])), (row, element)
        assert row['size'] == (round_half_up(element['frame']['width']), round_half_up(element['frame']['height'])), (row, element)
        assert ('clickable' in row['flags']) == element['clickable'], (row, element)
        assert ('disabled' in row['flags']) == (not element['enabled']), (row, element)
        named = {3: 'selected', 16: 'header', 53: 'toggle', 12: 'adjustable', 1: 'link', 2: 'image', 5: 'keyboard-key'}
        for bit, word in named.items():
            assert (word in row['flags']) == bool(element['traits'] >> bit & 1), (word, row, element)
    # --compact wins over --human, and is a fraction of the JSON's size.
    assert d.run([d.binary, 'ui', 'tree', '--compact', '--human']).stdout == compact.stdout
    pretty = d.run([d.binary, 'ui', 'tree']).stdout
    assert len(compact.stdout) * 3 < len(pretty), (len(compact.stdout), len(pretty))

    increment = next(e for e in tree['elements'] if e['identifier'] == 'counter.increment')
    point = [str(round_half_up(increment['x'])), str(round_half_up(increment['y']))]
    hit = d.cli('ui', 'at', *point)['element']
    header, rows = parse_compact(d.run([d.binary, 'ui', 'at', *point, '--compact']).stdout)
    assert header['source'] == 'ax' and len(rows) == 1 and rows[0]['id'] == hit['identifier'], (header, rows, hit)

    ocr = d.cli('screen', 'ocr', '--fast', '--lang', 'en-US', expected=None)
    if 'error' not in ocr:
        header, rows = parse_compact(d.run([d.binary, 'screen', 'ocr', '--fast', '--lang', 'en-US', '--compact']).stdout)
        assert header['count'] == ocr['count'] and header['engine'] == ocr['engine'], (header, ocr['count'])
        assert [r.get('label') for r in rows] == [b['text'] for b in ocr['blocks']], (rows, ocr['blocks'])
        assert [r['center'] for r in rows] == [(round_half_up(b['x']), round_half_up(b['y'])) for b in ocr['blocks']]
    # In a batch or session a --compact step answers with its lines in text; expect still reads the result.
    steps = [{'argv': ['ui', 'tree', '--compact'], 'expect': {'source': 'ax'}}]
    batch = d.cli('batch', input=json.dumps(steps))
    step = batch['steps'][0]
    assert batch['ok'] and 'result' not in step, batch
    header, rows = parse_compact(step['text'])
    assert header['count'] == tree['count'] and len(rows) == tree['count'], step['text']
    steps[0]['expect'] = {'source': 'ocr'}
    assert d.cli('batch', input=json.dumps(steps), expected=1)['steps'][0]['expect_failed'] == ['source']
    session = d.run([d.binary, 'session'], input='{"id":7,"argv":["ui","tree","--compact"]}\n["ui","tree"]\n')
    replies = [json.loads(line) for line in session.stdout.splitlines()]
    assert replies[0]['ready'] and replies[1]['id'] == 7 and 'result' not in replies[1], replies[:2]
    assert parse_compact(replies[1]['text'])[0]['count'] == tree['count'], replies[1]
    assert 'text' not in replies[2] and replies[2]['result']['count'] == tree['count'], replies[2]
    d.observations.append(f'ui tree in a session: {len(json.dumps(replies[2]))} bytes as JSON, '
                          f'{len(json.dumps(replies[1]))} with --compact.')
    d.observations.append(f'ui tree on TestHost: {len(pretty)} bytes of JSON, {len(compact.stdout)} with --compact '
                          f'({tree["count"]} elements).')


@case('ui_system_scope', 'ax', ['ui tree', 'screen gesture', 'button home'])
def ui_system_scope(d):
    d.fixture()
    status = d.cli('ui', 'tree', '--scope', 'system')['elements']
    assert status and all(e['y'] < 60 for e in status), status
    assert 'counter.increment' not in [e['identifier'] for e in d.cli('ui', 'tree', '--scope', 'system')['elements']]
    both = d.cli('ui', 'tree', '--scope', 'all')['elements']
    assert any(e['identifier'] == 'counter.increment' for e in both) and any(e.get('scope') == 'system' for e in both)
    try:
        d.cli('screen', 'gesture', 'control-center')
        time.sleep(0.8)
        over = d.cli('ui', 'tree')
        assert over['system_overlay'] is True, over
        airplane = next(e for e in over['elements'] if e['identifier'] == 'airplane-mode-button')
        assert airplane['scope'] == 'system' and over['elements'][0].get('scope') == 'system', airplane
        assert any(e['identifier'] == 'counter.increment' for e in over['elements'])
        assert not any(e['identifier'] == 'airplane-mode-button' for e in d.cli('ui', 'tree', '--scope', 'app')['elements'])
        assert d.cli('ui', 'wait', '--identifier', 'airplane-mode-button', '--timeout', '1')['found']
    finally:
        d.cli('screen', 'gesture', 'home')
    time.sleep(0.8)
    assert d.cli('ui', 'tree')['system_overlay'] is False
    d.cli('screen', 'gesture', 'app-switcher')
    time.sleep(0.8)
    assert any(e['identifier'].startswith('card:') for e in d.cli('ui', 'tree', '--scope', 'system')['elements'])
    d.cli('screen', 'gesture', 'home')
    time.sleep(0.8)
    d.cli('screen', 'gesture', 'nowhere', expected=1)


@case('ui_home_screen', 'ax', ['ui tree', 'ui tap', 'screen gesture'])
def ui_home_screen(d):
    d.fixture()
    d.cli('screen', 'gesture', 'home')
    time.sleep(1)
    assert d.cli('app', 'frontmost')['verified'] is False
    home = d.cli('ui', 'tree')
    assert home['count'] > 0 and home['system_overlay'] is False, home
    # Spotlight is its own process, and only it knows what it shows.
    d.cli('screen', 'gesture', 'spotlight')
    time.sleep(1)
    spotlight = d.cli('ui', 'tree')['elements']
    assert spotlight and [e['label'] for e in spotlight] != [e['label'] for e in home['elements']], spotlight
    d.cli('screen', 'gesture', 'home')
    time.sleep(0.8)
    d.cli('screen', 'gesture', 'home')
    time.sleep(0.8)
    # The Cover Sheet reads as locked, so most commands stop, and home closes it.
    d.cli('screen', 'gesture', 'notification-center')
    time.sleep(0.8)
    try:
        assert d.cli('screen', 'info')['locked'] is True
        assert d.cli('ui', 'tree', expected=2)['error'] == 'device_locked'
        assert d.cli('ui', 'tree', '--scope', 'system')['count'] > 0
    finally:
        d.cli('screen', 'gesture', 'home')
    time.sleep(1)
    assert d.cli('screen', 'info')['locked'] is False
    d.fixture()


@case('ui_back', 'ax', ['ui back'])
def ui_back(d):
    # A navigation bar's back button is labelled with the previous screen's title.
    d.fixture()
    d.fixture('nav')
    d.wait_state('nav_depth', 2)
    assert d.cli('ui', 'back')['method'] == 'button'
    d.wait_state('nav_depth', 1)
    d.cli('url', 'open', 'icli-test://reset')
    time.sleep(0.3)
    # Nothing to tap: the swipe comes in from the edge, which UIKit's recognizer accepts.
    assert d.cli('ui', 'back')['method'] == 'edge_swipe'
    d.wait_state('edge_pans', 1)


@case('input_hide_keyboard', 'ax', ['input hide-keyboard'])
def input_hide_keyboard(d):
    d.fixture()
    assert d.cli('input', 'hide-keyboard')['was_shown'] is False
    assert d.state()['keyboard_visible'] is False
    d.cli('url', 'open', 'icli-test://focus')
    d.wait_state('keyboard_visible', True)
    assert d.cli('input', 'hide-keyboard') == {'hidden': True, 'was_shown': True}
    d.wait_state('keyboard_visible', False)


@case('screen_record', 'screen', ['screen record'])
def screen_record(d):
    d.fixture()
    movie, result = '/tmp/icli-record.mov', '/tmp/icli-record.json'
    made = d.cli('screen', 'record', '--seconds', '2', '--output', movie, '--fps', '10', '--codec', 'h264')
    assert made['path'] == movie and made['codec'] == 'h264' and made['stopped_by'] == 'seconds', made
    assert 15 <= made['frames'] <= 21 and made['width'] > 0 and made['height'] > 0, made
    header = base64.b64decode(d.run(f'head -c 32 {movie} | base64').stdout)
    assert b'ftyp' in header or b'moov' in header or b'wide' in header, header
    assert d.run(f'test -e {movie}.partial').returncode != 0
    size = d.cli('screen', 'record', '--seconds', '1', '--output', movie)
    assert size['codec'] == 'hevc' and size['bytes'] > 0, size
    # A stop signal finishes the movie rather than abandoning it.
    stopped = d.run(f'{d.binary} screen record --output {movie} > {result} & p=$!; sleep 2; kill -TERM $p; wait $p; echo status $?; cat {result}')
    assert 'status 0' in stopped.stdout, stopped.stdout
    made = json.loads(stopped.stdout.split('status 0', 1)[1])
    assert made['stopped_by'] == 'signal' and made['frames'] > 0, made
    d.cli('screen', 'record', '--seconds', '0', expected=1)
    d.cli('screen', 'record', '--seconds', '1', '--fps', '61', expected=1)
    d.cli('screen', 'record', '--seconds', '1', '--codec', 'vp9', expected=1)
    missing = '/nonexistent-icli-directory/x.mov'
    d.cli('screen', 'record', '--seconds', '1', '--output', missing, expected=1)
    d.run(f'rm -f {movie} {result}')


@case('device_appearance', 'controls', ['device appearance get', 'device appearance set'])
def device_appearance(d):
    d.fixture()
    original = d.cli('device', 'appearance', 'get')['appearance']
    styles = {'light': 1, 'dark': 2}
    try:
        for value in ('light', 'dark'):
            assert d.cli('device', 'appearance', 'set', value)['appearance'] == value
            assert d.cli('device', 'appearance', 'get')['appearance'] == value
            d.wait_state('interface_style', styles[value])
        d.cli('device', 'appearance', 'set', 'sepia', expected=1)
    finally:
        d.cli('device', 'appearance', 'set', original)
    d.wait_state('interface_style', styles[original])


@case('device_accessibility', 'controls', ['device accessibility get', 'device accessibility set'])
def device_accessibility(d):
    d.fixture()
    original = d.cli('device', 'accessibility', 'get')
    assert original['text_size'] == 'l', original
    restore = ['--text-size', original['text_size']]
    for name in ('reduce_motion', 'increase_contrast', 'reduce_transparency'):
        restore += ['--' + name.replace('_', '-'), 'on' if original[name] else 'off']
    try:
        changed = d.cli('device', 'accessibility', 'set', '--text-size', 'xxl', '--reduce-motion', 'on',
                        '--increase-contrast', 'on', '--reduce-transparency', 'on')
        assert changed == {'text_size': 'xxl', 'reduce_motion': True, 'increase_contrast': True, 'reduce_transparency': True}, changed
        d.wait_state('content_size', 'UICTContentSizeCategoryXXL')
        d.wait_state('reduce_motion', True)
        d.wait_state('darker_colors', True)
        d.wait_state('reduce_transparency', True)
        d.cli('device', 'accessibility', 'set', expected=1)
        d.cli('device', 'accessibility', 'set', '--text-size', 'huge', expected=1)
        d.cli('device', 'accessibility', 'set', '--reduce-motion', 'maybe', expected=1)
    finally:
        d.cli('device', 'accessibility', 'set', *restore)
    d.wait_state('content_size', 'UICTContentSizeCategoryL')
    d.wait_state('reduce_motion', original['reduce_motion'])
    d.wait_state('darker_colors', original['increase_contrast'])
    d.wait_state('reduce_transparency', original['reduce_transparency'])


@case('log_crash_summary', 'logs', ['log crash'])
def log_crash_summary(d):
    path = '/tmp/icli-crash.ips'
    header = {'app_name': 'Sample', 'bundleID': 'com.example.sample', 'app_version': '1.2', 'build_version': '7',
              'os_version': 'iPhone OS 17.1.1 (21B91)', 'timestamp': '2026-11-04 09:00:00.00 -0700',
              'incident_id': 'ABC', 'bug_type': '309'}
    body = {'procName': 'Sample', 'pid': 42, 'captureTime': '2026-11-04 09:00:01.0 -0700',
            'bundleInfo': {'CFBundleIdentifier': 'com.example.sample'},
            'exception': {'type': 'EXC_BAD_ACCESS', 'signal': 'SIGSEGV'},
            'termination': {'namespace': 'SIGNAL', 'code': 11, 'indicator': 'Segmentation fault: 11'},
            'faultingThread': 1, 'usedImages': [{'name': 'Sample'}, {'path': '/usr/lib/libfoo.dylib'}],
            'threads': [{'frames': [{'imageIndex': 0, 'imageOffset': 1}]},
                        {'name': 'worker', 'queue': 'q', 'frames': [
                            {'imageIndex': 0, 'imageOffset': 16, 'symbol': 'crash', 'symbolLocation': 4},
                            {'imageIndex': 1, 'imageOffset': 32}] + [{'imageIndex': 0, 'imageOffset': 64}] * 50}]}
    d.cli('fs', 'write', path, json.dumps(header) + '\n' + json.dumps(body))
    summary = d.cli('log', 'crash', path, '--summary')
    assert summary['process'] == 'Sample' and summary['bundle_id'] == 'com.example.sample' and summary['pid'] == 42, summary
    assert summary['exception']['type'] == 'EXC_BAD_ACCESS' and summary['termination']['code'] == 11, summary
    thread = summary['crashed_thread']
    assert thread['index'] == 1 and thread['name'] == 'worker' and thread['frame_count'] == 52 and len(thread['frames']) == 40, thread
    assert thread['frames'][0] == {'image': 'Sample', 'offset': 16, 'symbol': 'crash', 'symbol_offset': 4}, thread['frames'][0]
    assert thread['frames'][1]['image'] == 'libfoo.dylib', thread['frames'][1]
    assert 'content' not in summary and 'threads' not in summary
    d.cli('log', 'crash', path, '--summary', '--max-bytes', '10', expected=1)
    d.cli('fs', 'write', path, json.dumps(header) + '\nDate/Time: now\nEvent: disk writes\n')
    text = d.cli('log', 'crash', path, '--summary')
    assert text['body'] == 'text' and 'disk writes' in text['excerpt'], text
    d.cli('fs', 'write', path, 'not a report')
    d.cli('log', 'crash', path, '--summary', expected=1)
    d.run(['rm', '-f', path])


@case('ax_identifier', 'ax', ['ui tap'])
def ax_identifier(d):
    d.fixture()
    d.cli('ui', 'tap', '--identifier', 'counter.increment')
    time.sleep(0.2)
    assert d.state()['counter'] == 1


@case('ax_hit_test', 'ax', ['ui at'])
def ax_hit(d):
    d.fixture()
    hit = d.cli('ui', 'at', '100', '245')
    assert hit['element']['label'] == 'Increment'
    d.cli('ui', 'at', '--', '-1', '245', expected=1)


@case('verified_ui_transition', 'ax', ['ui perform'])
def verified_ui_transition(d):
    d.fixture()
    d.cli('app', 'launch', BUNDLE, '--wait-foreground')
    result = d.cli('ui', 'perform', '--app', BUNDLE,
                   '--tap-identifier', 'counter.increment',
                   '--expect-value-changed', 'counter.status', '--timeout', '6')
    state = d.state()
    assert result['outcome'] == 'verified' and result['verified'], result
    assert state['counter'] == 1 and not state.get('other_taps'), state


@case('ax_waits', 'ax', ['ui wait', 'ui wait-gone'])
def ax_waits(d):
    d.fixture()
    d.cli('url', 'open', 'icli-test://toggle')
    result = d.cli('ui', 'wait', 'Ready element', '--timeout', '4')
    assert result['found'] and d.state()['delayed_visible']
    # Checks after the first wait for a displayed frame instead of a fixed sleep.
    assert result['trigger'] == 'frames', result
    d.cli('url', 'open', 'icli-test://toggle')
    result = d.cli('ui', 'wait-gone', 'Ready element', '--timeout', '4')
    assert result['disappeared'] and not d.state()['delayed_visible']
    d.cli('ui', 'wait', 'Never appears', '--timeout', '0.2', expected=1)
    # A wait that runs while one app replaces another (RunningBoard briefly sees
    # both focal, so the front app is unverified) waits the switch out.
    d.cli('app', 'launch', 'com.apple.Preferences')
    # Both icli commands start inside the shell, where run() cannot add the lease token.
    lease = f'export ICLI_LEASE={shlex.quote(d.lease)}; ' if d.lease else ''
    switched = d.run(f'{lease}(sleep 0.15; {d.binary} url open icli-test://reset >/dev/null) & '
                     f'{d.binary} ui wait --identifier counter.increment --timeout 5; status=$?; wait; exit $status')
    assert switched.returncode == 0 and json.loads(switched.stdout)['found'], switched.stdout + switched.stderr
    assert d.cli('app', 'frontmost')['bundle_id'] == BUNDLE
    d.fixture()


@case('touch_tap', 'gestures', ['screen tap'])
def touch_tap(d):
    d.fixture()
    d.cli('screen', 'tap', '100', '245')
    time.sleep(0.2)
    assert d.state()['counter'] == 1


@case('touch_double_and_long', 'gestures', ['screen double-tap', 'screen long-press'])
def touch_double(d):
    d.fixture()
    d.cli('screen', 'double-tap', '150', '390')
    time.sleep(0.2)
    assert d.state().get('double_taps') == 1
    d.cli('screen', 'long-press', '150', '390', '--seconds', '0.6')
    time.sleep(0.2)
    assert d.state().get('long_presses') == 1


@case('touch_swipe', 'gestures', ['screen swipe'])
def touch_swipe(d):
    d.fixture()
    # TestHost's scroll view spans y 550-650 and x 24-384; a 320x568 screen shows
    # only its top-left, so the swipe starts in the part on screen. The pan keeps
    # tracking once the finger leaves the view.
    screen = d.cli('screen', 'info')
    x, y = min(180, screen['width'] / 2), (550 + min(650, screen['height'])) / 2
    d.cli('screen', 'swipe', '--from-x', str(x), '--from-y', str(y), '--to-x', str(x), '--to-y', str(y - 65), '--seconds', '0.4')
    time.sleep(0.3)
    assert d.state().get('scroll_y', 0) > 20


@case('touch_scroll_exact', 'gestures', ['screen scroll-by', 'screen swipe'])
def touch_scroll_exact(d):
    d.fixture()
    point = ['--x', '180', '--y', '600']
    d.cli('screen', 'scroll-by', 'down', '200', *point)
    time.sleep(0.5)
    first = d.state()['scroll_y']
    assert abs(first - 200) <= 2, first
    d.cli('screen', 'scroll-by', 'up', '100', *point)
    time.sleep(0.5)
    second = d.state()['scroll_y']
    assert abs(second - (first - 100)) <= 2, second
    # Short and quick strokes are the ones that fling or fall short.
    for points in (5, 30, 500):
        d.fixture()
        d.cli('screen', 'scroll-by', 'down', str(points), *point)
        time.sleep(0.5)
        assert abs(d.state().get('scroll_y', 0) - points) <= 2, (points, d.state().get('scroll_y'))
    d.fixture()
    d.cli('screen', 'swipe', '--from-x', '180', '--from-y', '640', '--to-x', '180', '--to-y', '440', '--no-momentum')
    time.sleep(0.5)
    assert abs(d.state()['scroll_y'] - 189) <= 2, d.state()['scroll_y']
    # Longer than one stroke can reach from here: the strokes must add up.
    d.fixture()
    long = d.cli('screen', 'scroll-by', 'down', '700', *point)
    assert long['strokes'] > 1, long
    time.sleep(0.3)
    assert abs(d.state()['scroll_y'] - 700) <= 4, d.state()['scroll_y']
    # Sideways, and over several strokes: each must stop before the next starts.
    for points in (167, 1000):
        d.fixture()
        d.cli('screen', 'scroll-by', 'right', str(points), '--x', '200', '--y', '800')
        time.sleep(0.5)
        assert abs(d.state().get('scroll_x', 0) - points) <= 2, (points, d.state().get('scroll_x'))
    d.cli('screen', 'scroll-by', 'left', '500', '--x', '200', '--y', '800')
    time.sleep(0.5)
    assert abs(d.state()['scroll_x'] - 500) <= 2, d.state()['scroll_x']
    d.cli('screen', 'scroll-by', 'sideways', '10', expected=1)
    d.cli('screen', 'scroll-by', 'down', '0', expected=1)


@case('touch_drag_path', 'gestures', ['screen drag'])
def touch_drag(d):
    d.fixture()
    d.cli('screen', 'drag', '--points', '[{"x":54,"y":500},{"x":140,"y":480},{"x":240,"y":500}]', '--hold', '0.5', '--seconds', '0.6', '--steps', '30')
    time.sleep(0.3)
    state = d.state()
    assert state.get('drag_events', 0) > 3 and state['drag_x'] > 180


@case('touch_pinch', 'gestures', ['screen pinch'])
def touch_pinch(d):
    d.fixture()
    # TestHost's gesture area spans y 350-450; the fingers stay inside it on any screen.
    x = min(180, d.cli('screen', 'info')['width'] / 2)
    d.cli('screen', 'pinch', str(x), '400', '--from', '40', '--to', '160')
    time.sleep(0.3)
    state = d.state()
    assert state.get('pinch_events', 0) > 3 and state['pinch_scale'] > 2, state
    d.cli('screen', 'pinch', str(x), '400', '--from', '160', '--to', '40')
    time.sleep(0.3)
    assert d.state()['pinch_scale'] < 0.5, d.state()
    d.cli('screen', 'pinch', str(x), '400', '--from', '20', '--to', '80', '--angle', '90')
    time.sleep(0.3)
    assert d.state()['pinch_scale'] > 2, d.state()


def pointer_answers(d):
    """iPadOS answers the virtual pointer; iOS on an iPhone only through AssistiveTouch."""
    if d.cli('device', 'info').get('model', '').startswith('iPad'):
        return True
    d.observations.append('The pointer cases checked only that the virtual pointer is created: this is not an iPad.')
    return False


@case('pointer_click', 'gestures', ['screen click'])
def pointer_click(d):
    d.fixture()
    result = d.cli('screen', 'click', '100', '245')
    assert result['button'] == 1 and result['count'] == 1, result
    time.sleep(0.2)
    if pointer_answers(d):
        assert d.state()['counter'] == 1


@case('pointer_scroll', 'gestures', ['screen scroll'])
def pointer_scroll(d):
    d.fixture()
    # The same part of TestHost's scroll view that touch_swipe uses.
    screen = d.cli('screen', 'info')
    x, y = min(180, screen['width'] / 2), (550 + min(650, screen['height'])) / 2
    result = d.cli('screen', 'scroll', str(x), str(y), '--dy', '120')
    assert result['dy'] == 120, result
    time.sleep(0.3)
    if pointer_answers(d):
        assert d.state().get('scroll_y', 0) > 20


def in_testhost(d, body):
    """Runs body with a reset TestHost in front. On a shared device another client can
    take the foreground or reset TestHost mid-run, so a failure is retried once."""
    for attempt in range(2):
        d.fixture()
        try:
            assert d.cli('app', 'frontmost')['bundle_id'] == BUNDLE, 'TestHost is not frontmost'
            return body()
        except AssertionError:
            if attempt == 1:
                raise


def digitizer_point(screen, x, y):
    """Independent oracle: an upright UI point as 0-1 coordinates of the portrait digitizer."""
    width, height = screen['width'], screen['height']
    fixed_width, fixed_height = min(width, height), max(width, height)
    fx, fy = {0: (x, y), 90: (y, fixed_height - x), 180: (fixed_width - x, fixed_height - y),
              270: (fixed_width - y, x)}[screen['orientation']]
    return fx / fixed_width, fy / fixed_height


@case('raw_touch_events', 'gestures', ['screen touch', 'screen touch-sequence'])
def raw_touch_events(d):
    def body():
        try:
            # Touch state lives in backboardd, so a gesture can span several icli processes.
            down = d.cli('screen', 'touch', 'down', '100', '245')
            time.sleep(0.4)
            d.cli('screen', 'touch', 'up', '100', '245')
            time.sleep(0.2)
            assert d.state()['counter'] == 1
            expected = digitizer_point(d.cli('screen', 'info'), 100, 245)
            assert abs(down['digitizer_x'] - expected[0]) < 1e-6 and abs(down['digitizer_y'] - expected[1]) < 1e-6, down
            d.cli('screen', 'touch', 'down', str(expected[0]), str(expected[1]), '--normalized')
            d.cli('screen', 'touch', 'up', str(expected[0]), str(expected[1]), '--normalized')
            time.sleep(0.2)
            assert d.state()['counter'] == 2
            d.cli('screen', 'touch', 'down', '150', '390')
            time.sleep(0.8)
            assert d.state().get('long_presses') == 1, 'long press did not begin while the finger was held'
            d.cli('screen', 'touch', 'up', '150', '390')
            d.cli('screen', 'touch', 'down', '54', '500')
            time.sleep(0.3)
            for x in range(70, 250, 20):
                d.cli('screen', 'touch', 'move', str(x), '500')
            d.cli('screen', 'touch', 'up', '240', '500')
            time.sleep(0.3)
            state = d.state()
            assert state.get('drag_events', 0) > 3 and state['drag_x'] > 180, state
            back = [{'phase': 'down', 'x': state['drag_x'], 'y': 500, 'delay_ms': 300}]
            back += [{'phase': 'move', 'x': x, 'y': 500, 'delay_ms': 16} for x in range(int(state['drag_x']) - 10, 50, -10)]
            back += [{'phase': 'up', 'x': 60, 'y': 500}]
            result = d.cli('screen', 'touch-sequence', '--events', json.dumps(back))
            assert result['events'] == len(back) and result['finger_down'] is False, result
            time.sleep(0.3)
            assert d.state()['drag_x'] < 100, d.state()
        finally:
            d.cli('screen', 'touch', 'up', '0.5', '0.5', '--normalized', expected=None)
    in_testhost(d, body)
    d.cli('screen', 'touch', 'hover', '10', '10', expected=1)
    d.cli('screen', 'touch', 'down', '1.5', '0.5', '--normalized', expected=1)
    d.cli('screen', 'touch', 'down', '99999', '10', expected=1)
    d.cli('screen', 'touch-sequence', '--events', '[]', expected=1)
    d.cli('screen', 'touch-sequence', '--events', '[{"phase":"down","x":10}]', expected=1)
    d.cli('screen', 'touch-sequence', '--events', '[{"phase":"up","x":10,"y":10,"delay_ms":-1}]', expected=1)


@case('unicode_input', 'input', ['input paste', 'input type', 'input key'])
def unicode_input(d):
    d.fixture('reset')
    d.cli('url', 'open', 'icli-test://focus')
    time.sleep(0.4)
    text = 'AbC 123 !@# 中文 🌱'
    d.cli('input', 'paste', text)
    time.sleep(0.3)
    assert d.state()['text'] == text, d.state()
    d.cli('input', 'key', 'cmd+a')
    d.cli('input', 'key', 'backspace')
    time.sleep(0.2)
    assert d.state()['text'] == ''
    d.cli('input', 'type', 'XyZ!? 中文', '--delay-ms', '20')
    time.sleep(0.3)
    assert d.state()['text'] == 'XyZ!? 中文', d.state()
    d.cli('input', 'key', 'enter')
    time.sleep(0.2)
    assert d.state()['text'].endswith('\n')
    d.cli('input', 'key', 'cmd+a')
    d.cli('input', 'key', 'backspace')
    d.cli('input', 'paste', 'abc')
    d.cli('input', 'key', 'left')
    d.cli('input', 'key', 'left')
    d.cli('input', 'key', 'forward-delete')
    time.sleep(0.3)
    assert d.state()['text'] == 'ac', d.state()
    for key in ['1', '2', '3', '4', '5', '6', '7', '8', '9', '0', 'shift+1']:
        d.cli('input', 'key', key)
    time.sleep(0.3)
    assert d.state()['text'] == 'a1234567890!c', d.state()
    d.cli('url', 'open', 'icli-test://blur')


@case('key_count_and_fill_point', 'input', ['input key', 'ui fill', 'app frontmost'])
def key_count_and_fill_point(d):
    d.fixture('reset')
    d.cli('app', 'launch', BUNDLE, '--wait-foreground')
    front = d.cli('app', 'frontmost')
    assert front['bundle_id'] == BUNDLE and front['name'] == 'icli TestHost', front
    field = next(e for e in d.cli('ui', 'tree')['elements'] if e['identifier'] == 'input.text')
    filled = d.cli('ui', 'fill', '--x', str(round(field['x'])), '--y', str(round(field['y'])), '--value', 'abcdefgh')
    assert filled['filled'] and filled['element'] == {'x': round(field['x']), 'y': round(field['y'])}, filled
    d.wait_state('text', 'abcdefgh')
    assert d.cli('input', 'key', 'delete', '--count', '3')['count'] == 3
    d.wait_state('text', 'abcde')
    # Modifiers stay held across the presses: shift+a three times types AAA.
    d.cli('input', 'key', 'shift+a', '--count', '3')
    d.wait_state('text', 'abcdeAAA')
    d.cli('input', 'key', 'delete', '--count=0', expected=1)
    d.cli('ui', 'fill', 'Test input', '--x', '10', '--y', '10', expected=1)
    d.cli('ui', 'fill', '--x', '10', expected=1)
    d.cli('url', 'open', 'icli-test://blur')


@case('url_open_check_changed', 'apps', ['url open'])
def url_open_check_changed(d):
    d.cli('button', 'home')
    d.cli('app', 'kill', BUNDLE, '--force', expected=None)
    opened = d.cli('url', 'open', 'icli-test://reset', '--check-changed')
    assert opened['screen_changed'] is True and opened['changed_ms'] >= 0, opened
    d.wait_state('last_url', 'icli-test://reset')
    d.cli('screen', 'wait', '--stable')
    # TestHost handles an unknown path without drawing anything new.
    still = d.cli('url', 'open', 'icli-test://noop', '--check-changed', '--timeout', '1')
    assert still['screen_changed'] is False and 'did not change' in still['message'], still
    assert 'screen_changed' not in d.cli('url', 'open', 'icli-test://noop')


@case('app_settings_page', 'apps', ['app settings'])
def app_settings_page(d):
    refused = d.cli('app', 'settings', BUNDLE, '--timeout', '2', expected=1)
    assert refused['error'] == 'no_settings_page' and refused['name'] == 'icli TestHost', refused
    users = [a['bundle_id'] for a in d.cli('app', 'list', '--user')['apps'] if a.get('name')]
    for bundle in users[:8]:
        result = d.cli('app', 'settings', bundle, '--timeout', '3', expected=None)
        if result.get('opened'):
            assert d.cli('app', 'frontmost')['bundle_id'] == 'com.apple.Preferences'
            assert result['url'] == 'prefs:root=' + bundle, result
            d.observations.append(f'app settings opened {result["name"]}\'s page in {result["waited_ms"]} ms.')
            break
        assert result['error'] == 'no_settings_page', result
    else:
        d.observations.append('None of the first user apps has a Settings page, so only the refusal was checked.')
    d.cli('button', 'home')


@case('screenshot_png_and_width', 'screen', ['screen shot'])
def screenshot_png_and_width(d):
    png = d.cli('screen', 'shot', '--format', 'png', '--width', '200', '--base64')
    data = base64.b64decode(png['data'])
    assert data.startswith(b'\x89PNG\r\n\x1a\n') and png['mime_type'] == 'image/png', png['mime_type']
    assert struct.unpack('>I', data[16:20])[0] == 200 == png['width'], png['width']
    screen = d.cli('screen', 'info')
    assert abs(png['height'] - 200 * screen['height'] / screen['width']) <= 1, png
    jpeg = d.cli('screen', 'shot', '--width', '100', '--base64')
    assert base64.b64decode(jpeg['data']).startswith(b'\xff\xd8') and jpeg['width'] == 100, jpeg['width']
    path = d.cli('screen', 'shot', '--output', '/tmp/icli-acceptance.png')
    assert path['mime_type'] == 'image/png', path
    d.run(['rm', '-f', '/tmp/icli-acceptance.png'])
    d.cli('screen', 'shot', '--width', '200', '--native-resolution', expected=1)
    d.cli('screen', 'shot', '--format', 'gif', expected=1)


@case('crash_report_kinds', 'logs', ['log crashes', 'log crash', 'app list'])
def crash_report_kinds(d):
    every = d.cli('log', 'crashes')
    kinds = {k: d.cli('log', 'crashes', '--kind', k) for k in ('crash', 'spin', 'diagnostic', 'log')}
    named = set(every['crashes'])
    # The .ips and .crash reports the default lists are the crashes, spins and diagnostics among them.
    assert named == {p for k in ('crash', 'spin', 'diagnostic') for p in kinds[k]['crashes']
                     if p.endswith(('.ips', '.crash'))}, 'kinds do not cover the default list'
    for path in kinds['diagnostic']['crashes'][:20]:
        assert any(w in path.lower().rsplit('/', 1)[-1] for w in ('_resource', 'jetsamevent', 'excresource', 'panic',
                   'watchdog', 'lowbattery', 'analytics', 'sfa-', 'xp_amp_', 'sirisearchfeedback',
                   'applicationnotresponding', 'proactive_event_tracker')), path
    d.cli('log', 'crashes', '--kind', 'other', expected=1)
    d.cli('log', 'crashes', '--limit=0', expected=1)
    if every['count'] > 2:
        short = d.cli('log', 'crashes', '--limit', '2')
        assert short['crashes'] == every['crashes'][:2] and short['count'] == every['count'] and short['truncated'], short
    assert 'truncated' not in every, 'the default list is never cut'
    if kinds['crash']['crashes']:
        newest = kinds['crash']['crashes'][0]
        process = newest.rsplit('/', 1)[-1].split('-')[0]
        summary = d.cli('log', 'crash', '--bundle-id', process, '--summary')
        names = {'109': 'crash', '309': 'crash', '308': 'user fault (the process kept running)',
                 '298': 'jetsam (memory pressure)', '288': 'stackshot', '202': 'resource (CPU)', '145': 'resource (disk writes)'}
        assert summary['report_type'] == names.get(summary['bug_type'], 'bug_type ' + str(summary['bug_type'])), summary['report_type']
        assert summary['path'] == d.cli('log', 'crashes', '--kind', 'crash', '--bundle-id', process)['crashes'][0], summary.get('path')
    d.cli('log', 'crash', '/x.ips', '--bundle-id', 'x', expected=1)
    apps = d.cli('app', 'list')
    user = d.cli('app', 'list', '--user')
    assert user['count'] == sum(a.get('type') == 'User' for a in apps['apps']) == len(user['apps']), user['count']
    d.observations.append('Crash reports by kind: ' + ', '.join(f'{k} {v["count"]}' for k, v in kinds.items())
                          + f'; {every["count"]} in the default list.')


@case('ui_tree_hierarchy', 'ax', ['ui tree'])
def ui_tree_hierarchy(d):
    d.fixture()
    plain = d.cli('ui', 'tree')
    nested = d.cli('ui', 'tree', '--hierarchy')
    assert [e['identifier'] for e in nested['elements']] == [e['identifier'] for e in plain['elements']]
    assert all(isinstance(e['depth'], int) and e['depth'] >= 1 for e in nested['elements']), nested['elements'][:3]
    assert all('depth' not in e for e in plain['elements'])
    header, rows = parse_compact(d.run([d.binary, 'ui', 'tree', '--hierarchy', '--compact']).stdout)
    shallowest = min(e['depth'] for e in nested['elements'])
    lines = d.run([d.binary, 'ui', 'tree', '--hierarchy', '--compact']).stdout.splitlines()[1:]
    assert [len(l) - len(l.lstrip(' ')) for l in lines] == [e['depth'] - shallowest for e in nested['elements']], lines[:5]


@case('raw_hid_events', 'input', ['input hid'])
def raw_hid_events(d):
    def body():
        d.cli('url', 'open', 'icli-test://focus')
        time.sleep(0.4)
        try:
            d.cli('input', 'hid', '7', '4')
            d.cli('input', 'hid', '0x07', '0xE1', '--down')
            d.cli('input', 'hid', '7', '5')
            d.cli('input', 'hid', '7', '0xe1', '--up')
            d.cli('input', 'hid', '7', '6', '--down')
            d.cli('input', 'hid', '7', '6', '--up')
            time.sleep(0.3)
            assert d.state()['text'] == 'aBc', d.state()
        finally:
            d.cli('input', 'hid', '7', '0xE1', '--up', expected=None)
            d.cli('url', 'open', 'icli-test://blur', expected=None)
    in_testhost(d, body)
    before = d.cli('device', 'volume', 'get')['volume']
    first, second = ('0xEA', '0xE9') if before >= 1 else ('0xE9', '0xEA')
    try:
        d.cli('input', 'hid', '0x0C', first)
        time.sleep(0.4)
        assert d.cli('device', 'volume', 'get')['volume'] != before, f'volume stayed at {before}'
        d.cli('input', 'hid', '12', second)
        time.sleep(0.4)
        assert abs(d.cli('device', 'volume', 'get')['volume'] - before) < 0.01
    finally:
        d.cli('device', 'volume', 'set', str(before), expected=None)
    for arguments in [['0', '4'], ['7', '0x10000'], ['7', 'zz'], ['7', '4', '--down', '--up']]:
        d.cli('input', 'hid', *arguments, expected=1)


@case('clipboard_roundtrip', 'input', ['clipboard get', 'clipboard set'])
def clipboard(d):
    # The clipboard may be shared with the owner's other devices; put their text back.
    original = d.cli('clipboard', 'get')['text']
    try:
        d.fixture('clipboard-set')
        assert d.cli('clipboard', 'get')['text'] == 'TestHost clipboard 中文 🌱'
        assert d.cli('app', 'frontmost')['bundle_id'] == BUNDLE
        for text in ['clipboard 中文 🌱', '']:
            d.cli('clipboard', 'set', text)
            assert d.cli('clipboard', 'get')['text'] == text
            assert d.cli('app', 'frontmost')['bundle_id'] == BUNDLE
            time.sleep(0.3)
            d.fixture()
            d.cli('url', 'open', 'icli-test://focus')
            time.sleep(0.4)
            d.cli('input', 'key', 'cmd+v')
            time.sleep(0.3)
            assert d.state()['text'] == text
            d.cli('url', 'open', 'icli-test://blur')
    finally:
        d.cli('clipboard', 'set', original)


def make_png(width, height):
    rows = b''.join(b'\x00' + b''.join(bytes((x * 255 // width, y * 255 // height, 128, 255)) for x in range(width)) for y in range(height))
    def chunk(kind, body):
        return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body))
    header = struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b'')


def decode_png(data):
    """Pixel size of a non-interlaced PNG after checking every CRC and inflating the pixel data."""
    assert data.startswith(b'\x89PNG\r\n\x1a\n'), 'not a PNG signature'
    offset, chunks, pixels = 8, {}, b''
    while offset < len(data):
        length, kind = struct.unpack('>I4s', data[offset:offset + 8])
        body = data[offset + 8:offset + 8 + length]
        assert struct.unpack('>I', data[offset + 8 + length:offset + 12 + length])[0] == zlib.crc32(kind + body), f'bad CRC in {kind}'
        chunks.setdefault(kind, body)
        if kind == b'IDAT':
            pixels += body
        offset += 12 + length
    width, height, depth, color, _, _, interlace = struct.unpack('>IIBBBBB', chunks[b'IHDR'])
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    if interlace == 0:
        assert len(zlib.decompress(pixels)) == height * (1 + (width * channels * depth + 7) // 8), 'pixel data size mismatch'
    return width, height


@case('clipboard_image_and_metadata', 'input', ['clipboard get', 'clipboard set'])
def clipboard_image(d):
    original = d.cli('clipboard', 'get')
    token = uuid.uuid4().hex[:8]
    source, output = f'/tmp/icli-clip-{token}.png', f'/tmp/icli-clip-{token}-out.png'
    local = ROOT / f'.build/icli-clip-{token}.png'
    local.write_bytes(make_png(37, 23))
    try:
        d.upload(local, source)
        before = d.cli('clipboard', 'get')
        assert isinstance(before['change_count'], int) and isinstance(before['types'], list) and 'image_path' not in before, before
        copied = d.cli('clipboard', 'set', '--image', source)
        assert copied['change_count'] > before['change_count'] and copied['has_image'] and not copied['has_text'], copied
        assert copied['image']['width'] == 37 and copied['image']['height'] == 23 and 'public.png' in copied['types'], copied
        # Another process as mobile and as root sees the same image.
        for sudo in [False, True]:
            seen = d.cli('clipboard', 'get', sudo=sudo, unprivileged=not sudo and d.can_drop_privileges)
            assert seen['has_image'] and seen['image'] == copied['image'] and seen['text'] == '' and seen['items'] == 1, seen
        written = d.cli('clipboard', 'get', '--image-output', output)
        png = base64.b64decode(d.cli('fs', 'read', output, '--binary')['content'])
        assert written['image_path'] == output and written['image_bytes'] == len(png), written
        assert decode_png(png) == (37, 23)
        text = 'clipboard metadata 中文 ' + token
        replaced = d.cli('clipboard', 'set', text)
        assert replaced['text'] == text and replaced['has_text'] and not replaced['has_image'] and 'image' not in replaced, replaced
        assert replaced['change_count'] > copied['change_count'] and 'public.utf8-plain-text' in replaced['types'], replaced
        assert d.cli('clipboard', 'get', sudo=True)['text'] == text
        d.cli('clipboard', 'get', '--image-output', output + '.none', expected=1)
        assert d.run(['test', '-e', d.sh(output + '.none')]).returncode == 1
        d.cli('clipboard', 'set', expected=1)
        d.cli('clipboard', 'set', 'text', '--image', source, expected=1)
        d.cli('fs', 'write', source, 'not an image')
        d.cli('clipboard', 'set', '--image', source, expected=1)
        assert d.cli('clipboard', 'get')['text'] == text, 'a rejected image replaced the clipboard'
    finally:
        local.unlink(missing_ok=True)
        d.run(['rm', '-f', d.sh(source), d.sh(output)])
        d.cli('clipboard', 'set', original['text'])
    assert d.cli('clipboard', 'get')['text'] == original['text']


@case('app_launch_options', 'apps', ['app launch'])
def app_launch_options(d):
    launched = d.cli('app', 'launch', BUNDLE, '--wait-foreground', '--arg=-IcliFlag', '--arg=YES', '--env', 'ICLI_TEST=1',
                     '--language', 'fr', '--locale', 'fr_FR')
    assert launched['verified'], launched
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = d.state()
        if '-IcliFlag' in state.get('launch_arguments', []):
            break
        time.sleep(0.2)
    assert '-IcliFlag' in state['launch_arguments'] and state['launch_env'] == '1', state
    assert state['language'].startswith('fr') and state['locale'].startswith('fr'), state
    assert launched['arguments'][-4:] == ['-AppleLanguages', '(fr)', '-AppleLocale', 'fr_FR'], launched
    d.cli('app', 'launch', BUNDLE, '--env', 'broken', expected=1)
    d.cli('app', 'launch', BUNDLE, '--language', 'not a language', expected=1)
    # A plain relaunch must not keep this launch's options.
    d.cli('app', 'relaunch', BUNDLE)
    time.sleep(0.5)
    assert d.state()['launch_env'] == '', d.state()


@case('app_launch_by_name', 'apps', ['app launch', 'app relaunch', 'app frontmost'])
def app_launch_by_name(d):
    assert d.cli('app', 'launch', 'icli testhost')['launched'] == BUNDLE
    assert d.cli('app', 'frontmost')['pid'] > 0
    # Helpers hidden from the Home Screen share this name.
    assert d.cli('app', 'launch', 'Settings')['launched'] == 'com.apple.Preferences'
    assert d.cli('app', 'relaunch', 'icli TestHost')['launched'] == BUNDLE
    assert 'not found' in d.cli('app', 'launch', 'no such app name', expected=1)['message']


@case('app_lifecycle_and_metadata', 'apps', ['app list', 'app launch', 'app kill', 'app running', 'app frontmost', 'app info', 'url open'])
def app_lifecycle(d):
    assert any(a['bundle_id'] == BUNDLE for a in d.cli('app', 'list')['apps'])
    d.fixture()
    assert d.cli('app', 'frontmost')['bundle_id'] == BUNDLE
    assert any(a['bundle_id'] == BUNDLE and a['pid'] > 0 for a in d.cli('app', 'running')['apps'])
    info = d.cli('app', 'info', BUNDLE)
    assert info['entitlements']['application-identifier'] == BUNDLE, info
    assert info['encrypted'] is False and info['executable'].endswith('IcliTestHost')
    d.cli('app', 'kill', BUNDLE, '--force')
    assert all(a['bundle_id'] != BUNDLE for a in d.cli('app', 'running')['apps'])
    assert d.cli('app', 'kill', BUNDLE, '--force')['already_stopped']
    d.cli('app', 'launch', BUNDLE)
    d.cli('app', 'launch', 'icli.nonexistent.app', expected=1)
    d.cli('url', 'open', 'icli-test://reset')
    assert d.last_url() == 'icli-test://reset'


@case('brightness_and_volume', 'controls', ['device brightness get', 'device brightness set', 'device volume get', 'device volume set'])
def brightness_volume(d):
    d.fixture()
    reading = d.cli('device', 'brightness', 'get')
    original_b = reading['brightness']
    original_v = d.cli('device', 'volume', 'get')['volume']
    # With auto-brightness on, ambient light can move the level again right
    # after it is set; brightness set itself checks the level it applied.
    auto = reading.get('auto_brightness', False)
    if auto:
        d.observations.append('Auto-brightness is on, so the level read back after brightness set is not asserted: '
                              'the ambient-light controller may move it within seconds.')
    backlight = True
    try:
        for value in [0.25, 0.65]:
            if backlight:
                percent = value * 100
                applied = d.cli('device', 'brightness', 'set', str(percent), expected=None)
                # A virtual display without a backlight reports no auto-brightness
                # and keeps its level; icli says so instead of claiming success.
                if applied.get('error') == 'unavailable' and 'auto_brightness' not in reading:
                    backlight = False
                    d.observations.append('brightness set reported unavailable and brightness get has no auto_brightness '
                                          f'field, so the display has no backlight to set ({applied["message"]}); '
                                          'only volume was tested.')
                else:
                    assert abs(applied['brightness'] - percent) < 1e-9 and applied.get('auto_brightness', False) == auto, applied
                    assert d.cli('app', 'frontmost')['bundle_id'] == BUNDLE
                    time.sleep(0.2)
                    if not auto:
                        assert abs(d.cli('device', 'brightness', 'get')['brightness'] - percent) < 3
            d.cli('device', 'volume', 'set', str(value))
            time.sleep(0.2)
            assert abs(d.cli('device', 'volume', 'get')['volume']-value) < 0.03
        for invalid in ['-1', '101', 'nan']:
            d.cli('device', 'brightness', 'set', invalid, expected=1)
        d.cli('device', 'volume', 'set', 'nan', expected=1)
    finally:
        if backlight:
            d.cli('device', 'brightness', 'set', str(original_b))
        d.cli('device', 'volume', 'set', str(original_v))


@case('install_remove_deb', 'install', ['app install', 'app uninstall'])
def install_deb(d):
    package = '/tmp/icli-install-fixture.deb'
    marker = d.install_prefix + '/var/mobile/Library/Caches/icli-install-test/marker.txt'
    d.cli('app', 'install', package, sudo=True)
    assert d.cli('fs', 'read', marker)['content'] == 'icli installation verified\n'
    d.cli('app', 'uninstall', 'dev.owngoal.icli.installtest', '--package', '--force', sudo=True)
    d.cli('fs', 'read', marker, expected=1)
    d.cli('app', 'install', '/tmp/icli-no-such-package.deb', expected=1)


@case('install_remove_ipa', 'install', ['app install', 'app uninstall'])
def install_ipa(d):
    bundle = 'dev.owngoal.icli.InstallFixture'
    d.cli('app', 'install', '/tmp/icli-install-fixture.ipa', timeout=150, sudo=True)
    assert d.cli('app', 'info', bundle)['bundle_id'] == bundle
    d.cli('app', 'launch', bundle)
    upgraded = d.cli('app', 'install', '/tmp/icli-install-fixture.ipa', timeout=150, sudo=True)
    assert upgraded['upgraded'], upgraded
    d.cli('app', 'launch', bundle)
    d.cli('app', 'uninstall', bundle, '--force', sudo=True)
    d.cli('app', 'info', bundle, expected=1)
    d.fixture()


@case('install_remove_ipa_container', 'install', ['app install', 'app uninstall'])
def install_ipa_container(d):
    # The TestHost-shaped fixture runs unsandboxed; the second is App Store-shaped
    # and gets a sandbox in its data container. Both are installed as signed.
    d.cli('app', 'install', '/tmp/icli-install-fixture.ipa', '--registration', 'user', expected=1, sudo=True)
    # The container fixture carries a plug-in, which LaunchServices must list
    # at its installed path for the extension to be found (Lakr233/vphone-cli#546).
    for package, bundle, plugins in [
            ('/tmp/icli-install-fixture.ipa', 'dev.owngoal.icli.InstallFixture', []),
            ('/tmp/icli-container-install-fixture.ipa', 'dev.owngoal.icli.ContainerInstallFixture',
             ['dev.owngoal.icli.ContainerInstallFixture.Tunnel'])]:
        installed = d.cli('app', 'install', package, '--container', timeout=150, sudo=True)
        container, data, app = installed['bundle_container'], installed['data_container'], installed['bundle_path']
        try:
            assert installed['bundle_id'] == bundle and not installed['upgraded'], installed
            assert installed['plugins'] == plugins and installed['unregistered_plugins'] == [], installed
            assert container.removeprefix('/private').startswith('/var/containers/Bundle/Application/'), container
            assert app.startswith(container + '/') and data.removeprefix('/private').startswith('/var/mobile/Containers/Data/Application/'), installed
            info = d.cli('app', 'info', bundle)
            assert info['bundle_path'] == app and info['type'] == 'System', info
            if installed['containerized']:
                assert info['data_path'] == data, info
            owner = d.run(['ls', '-ldn', d.sh(app)], sudo=True).stdout.split()
            assert owner[2:4] == ['33', '33'], owner
            assert d.run(['test', '-f', d.sh(container + '/_icli')]).returncode == 0, 'no _icli marker'
            assert d.run(['test', '-d', d.sh(data)], sudo=True).returncode == 0, 'no data container'
            # The bootstrap install leaves an identifier a container app holds alone.
            d.cli('app', 'install', package, expected=1, sudo=True)
            launch = d.run([d.binary, 'app', 'launch', bundle])
            if launch.returncode == 0:
                assert any(a['bundle_id'] == bundle for a in d.cli('app', 'running')['apps']), 'launched app is not running'
            else:
                # FrontBoard either refuses the launch outright (iOS 15) or starts
                # a process that never comes forward; other errors still fail.
                message = json.loads(launch.stdout)['message']
                assert 'did not become frontmost' in message or message.startswith('launch refused: ' + bundle), launch.stdout
                d.observations.append(f'{bundle} installed and registered but did not launch ({message}): this device does '
                                      'not run its ad-hoc signature from an app container (where this was diagnosed, the '
                                      'kernel log named the CMS blob). The same binary launches from the bootstrap install.')
            upgraded = d.cli('app', 'install', package, '--container', '--registration', 'user', timeout=150, sudo=True)
            assert upgraded['upgraded'] and upgraded['bundle_container'] == container and upgraded['data_container'] == data, upgraded
            assert upgraded['plugins'] == plugins and upgraded['unregistered_plugins'] == [], upgraded
            assert d.cli('app', 'info', bundle)['type'] == 'User'
        finally:
            removed = d.cli('app', 'uninstall', bundle, '--force', sudo=True)
        assert removed['method'] == 'container' and {container, data} <= set(removed['removed_containers']), removed
        d.cli('app', 'info', bundle, expected=1)
        for path in [container, data]:
            assert d.run(['test', '-e', d.sh(path)], sudo=True).returncode != 0, f'{path} still exists'
    d.fixture()


def break_signature(source, target):
    """Copy an IPA, changing one page hash in its main executable's
    CodeDirectories so the kernel refuses that page: a signature this device
    rejects, without touching any code."""
    import zipfile
    with zipfile.ZipFile(source) as ipa:
        names = ipa.namelist()
        app = next(n for n in names if re.fullmatch(r'Payload/[^/]+\.app/Info\.plist', n)).rsplit('/', 1)[0]
        executable = app + '/' + plistlib.loads(ipa.read(app + '/Info.plist'))['CFBundleExecutable']
        with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as out:
            for info in ipa.infolist():
                data = ipa.read(info)
                if info.filename == executable:
                    binary = bytearray(data)
                    starts = [0]
                    if binary[:4] == b'\xca\xfe\xba\xbe':
                        count = struct.unpack('>I', binary[4:8])[0]
                        starts = [struct.unpack('>I', binary[16 + i * 20:20 + i * 20])[0] for i in range(count)]
                    changed = 0
                    for base in starts:
                        commands, offset = struct.unpack('<I', binary[base + 16:base + 20])[0], base + 32
                        for _ in range(commands):
                            command, size = struct.unpack('<II', binary[offset:offset + 8])
                            if command == 0x1D:
                                signature = base + struct.unpack('<I', binary[offset + 8:offset + 12])[0]
                                for i in range(struct.unpack('>I', binary[signature + 8:signature + 12])[0]):
                                    kind, relative = struct.unpack('>II', binary[signature + 12 + i * 8:signature + 20 + i * 8])
                                    directory = signature + relative
                                    if struct.unpack('>I', binary[directory:directory + 4])[0] == 0xFADE0C02:
                                        hash_offset, = struct.unpack('>I', binary[directory + 16:directory + 20])
                                        binary[directory + hash_offset] ^= 0xFF  # page 0's hash
                                        changed += 1
                            offset += size
                    assert changed, 'fixture executable has no CodeDirectory'
                    data = bytes(binary)
                out.writestr(info, data)


@case('install_resign_ipa_container', 'install', ['app install'])
def install_resign_ipa_container(d):
    # --container re-signs ad-hoc, so an app whose signature the kernel
    # rejects launches; --keep-signature installs it as it is and it does not.
    broken = ROOT / '.build/install-fixtures/icli-broken-signature-fixture.ipa'
    break_signature(ROOT / '.build/install-fixtures/icli-container-install-fixture.ipa', broken)
    remote = '/tmp/' + broken.name
    d.upload(broken, remote)
    bundle = 'dev.owngoal.icli.ContainerInstallFixture'
    try:
        kept = d.cli('app', 'install', remote, '--container', '--keep-signature', timeout=150, sudo=True)
        assert kept['bundle_id'] == bundle and kept['resigned'] is False, kept
        launch = d.run([d.binary, 'app', 'launch', bundle])
        assert launch.returncode != 0, 'an app with a rejected signature launched: ' + launch.stdout
        assert not any(a['bundle_id'] == bundle for a in d.cli('app', 'running')['apps']), 'rejected app is running'
        signed = d.cli('app', 'install', remote, '--container', timeout=150, sudo=True)
        assert signed['resigned'] is True and signed['upgraded'], signed
        assert signed['signed_binaries'] >= 2 and signed['encrypted_binaries'] == [], signed
        d.cli('app', 'launch', bundle)
        assert any(a['bundle_id'] == bundle for a in d.cli('app', 'running')['apps']), 're-signed app is not running'
        d.cli('app', 'install', remote, '--keep-signature', expected=1, sudo=True)
    finally:
        d.cli('app', 'uninstall', bundle, '--force', sudo=True)
        d.run(['rm', '-f', remote], sudo=True)
    d.fixture()


@case('crash_report_roundtrip', 'logs', ['log crashes', 'log crash'])
def crash_report(d):
    d.fixture()
    old = set(d.cli('log', 'crashes', '--bundle-id', BUNDLE)['crashes'])
    d.cli('url', 'open', 'icli-test://crash')
    deadline = time.monotonic() + 35
    found = set()
    while time.monotonic() < deadline:
        found = set(d.cli('log', 'crashes', '--bundle-id', BUNDLE)['crashes']) - old
        if found:
            break
        time.sleep(1)
    assert found, 'no new TestHost crash report'
    report = d.cli('log', 'crash', sorted(found)[0])
    assert not report['truncated'] and 'IcliTestHost' in report['content']
    head = d.cli('log', 'crash', sorted(found)[0], '--max-bytes', '64')
    assert head['truncated'] and head['bytes'] <= 64 and head['size'] == report['size'], head
    d.cli('log', 'crash', '/tmp/icli-missing.ips', expected=1)
    d.fixture()


@case('home_power_wake', 'controls', ['button home', 'button power', 'button wake'])
def home_power(d):
    d.fixture()

    d.cli('button', 'home')
    # The app-to-home animation takes longer than 0.4 s on some devices.
    deadline = time.monotonic() + 3
    while (frontmost := d.cli('app', 'frontmost')['bundle_id']) != 'com.apple.springboard':
        assert time.monotonic() < deadline, 'button home left ' + frontmost + ' in front'
        time.sleep(0.3)
    passcode = d.passcode_enabled()
    if passcode and not d.can_unlock_after_lock():
        d.observations.append('button power was not run: configure ICLI_TEST_SAVED_UNLOCK=1 or ICLI_UNLOCK_WAIT to unlock afterward.')
        d.fixture()
        return
    d.cli('button', 'power')
    try:
        # The display blanks after the lock animation, which takes longer on some devices.
        deadline = time.monotonic() + 3
        while not d.cli('screen', 'info')['screen_off']:
            assert time.monotonic() < deadline, 'screen did not turn off after button power'
            time.sleep(0.3)
        d.cli('screen', 'tap', '100', '245', expected=2)
        assert d.cli('screen', 'shot', '--base64')['data']
        # One wake must bring the display back, and without a passcode unlock it.
        d.cli('button', 'wake')
        time.sleep(0.4)
        info = d.cli('screen', 'info')
        assert not info['screen_off'], info
        if passcode:
            assert info['locked'], info
        else:
            assert not info['locked'], info
    finally:
        # A failure above must not leave a locked device to every later case.
        if passcode:
            d.wait_unlocked('button power')
        else:
            deadline = time.monotonic() + 3
            while True:
                info = d.cli('screen', 'info', expected=None)
                if info.get('locked') is False and info.get('screen_off') is False or time.monotonic() > deadline:
                    break
                d.cli('button', 'wake', expected=None)
                time.sleep(0.3)
    d.fixture()


@case('device_lock', 'controls', ['lock', 'unlock'])
def device_lock(d):
    if d.user != 'root':
        d.observations.append('lock and unlock were not run: icli unlock needs root.')
        return
    d.fixture()
    try:
        locked = d.cli('lock')
        assert locked == {'status': 0, 'locked': True, 'screen_off': True,
                          'requested': True, 'already_locked': False}, locked
        info = d.cli('screen', 'info')
        assert info['locked'] and info['screen_off'], info
        # A locked, blanked device is left alone: no second power press.
        again = d.cli('lock')
        assert again['already_locked'] and not again['requested'], again
    finally:
        # A failure above must not leave a locked device to every later case.
        unlocked = d.cli('unlock', expected=None)
    assert unlocked.get('status') == 0, unlocked
    info = d.cli('screen', 'info')
    assert not info['locked'] and not info['screen_off'], info
    d.fixture()


@case('audio_route_noop', 'controls', ['cc audio list', 'cc audio select'])
def audio_route_noop(d):
    before = d.cli('cc', 'audio', 'list')
    uid = before['selected_uid']
    assert isinstance(uid, str) and uid, before
    assert [r['uid'] for r in before['routes'] if r['selected']] == [uid], before
    volume = d.cli('device', 'volume', 'get')['volume']
    result = d.cli('cc', 'audio', 'select', uid)
    assert result['selected_uid'] == uid and result['changed'] is False, result
    missing = d.cli('cc', 'audio', 'select', 'icli-acceptance-missing-' + uuid.uuid4().hex, expected=1)
    assert missing['error'] == 'route_unavailable' and missing['selected_uid'] == uid, missing
    native = d.cli('probe', '-e', 'var c=ObjC.use("AVSystemController").sharedAVSystemController(); '
                   'JSON.stringify(c.pickableRoutesForCategory_("Audio/Video").$value)')
    assert native['ok'], native
    picked = [r['RouteUID'] for r in json.loads(native['result']) if r.get('RouteCurrentlyPicked')]
    assert picked == [uid], picked
    assert abs(d.cli('device', 'volume', 'get')['volume'] - volume) < 0.00001
    d.observations.append('Selection covered the current output and a missing UID; changing to another output was not tested.')


@case('passcode_preflight', 'security', ['device passcode status', 'device passcode unlock', 'device passcode forget'])
def passcode_preflight(d):
    before = d.cli('device', 'passcode', 'status')
    # This non-secret marker is used only with --check, which never authenticates.
    checked = d.cli('device', 'passcode', 'unlock', '--passcode-stdin', '--check',
                    input='icli-acceptance-check-only\n')
    assert checked['attempted'] is False, checked
    after = d.cli('device', 'passcode', 'status')
    for key in ['failed_attempts', 'ledger_failures']:
        assert after[key] == before[key], (before, after)
    if before['ledger_failures'] == 0:
        cleared = d.cli('device', 'passcode', 'forget', '--force')
        assert cleared['cleared'] == 0 and not cleared['was_unreadable'], cleared
        assert d.cli('device', 'passcode', 'status')['ledger_failures'] == 0
    else:
        d.observations.append('The nonempty rejected-passcode ledger was preserved; forget was not run.')
    d.observations.append('Passcode unlock ran with --check only; no authentication attempt was made.')


@case('flex_fixture', 'runtime', ['flex'])
def flex_fixture(d):
    bundle = 'dev.owngoal.icli.ContainerFixture'
    launched = d.cli('app', 'launch', bundle, '--wait-foreground')
    answer = d.cli('flex', 'ping', '--target', bundle, timeout=90)
    assert answer['ok'] and answer['result']['pid'] == launched['pid'], answer
    window = d.cli('flex', 'ui', 'key-window', '--target', bundle)
    assert window['ok'] and window['result']['window'], window
    d.observations.append('FLEX covered injection, process identity, and key-window inspection on the disposable fixture.')


@case('audio_buttons', 'controls', ['button volume-up', 'button volume-down', 'button mute'])
def audio_buttons(d):
    d.fixture('audio-start')
    assert d.state()['audio_playing']
    original = d.cli('device', 'volume', 'get')
    d.cli('device', 'volume', 'set', '0.5')
    try:
        d.cli('button', 'volume-up')
        increased = d.cli('device', 'volume', 'get')['active_volume']
        assert increased > 0.5, increased
        d.cli('button', 'volume-down')
        assert d.cli('device', 'volume', 'get')['active_volume'] < increased
        before = d.cli('device', 'volume', 'get')['active_muted']
        d.cli('button', 'mute')
        assert d.cli('device', 'volume', 'get')['active_muted'] != before
        d.cli('button', 'mute')
        assert d.cli('device', 'volume', 'get')['active_muted'] == before
    finally:
        d.cli('device', 'volume', 'set', str(original['volume']))
        d.cli('url', 'open', 'icli-test://audio-stop')


@case('siri_button', 'controls', ['button siri'])
def siri_button(d):
    """Works with Siri on or off and leaves the setting alone. On: Siri shows a
    system accessibility element identified "Listening", and Home closes it.
    Off: the press brings up the "Turn On Siri" sheet, which Home does not
    close; a downward swipe does."""
    def ocr_text():
        return ' '.join(block['text'] for block in d.cli('screen', 'ocr', '--fast')['blocks'])

    def listening():
        return any(e.get('identifier') == 'Listening' for e in d.cli('ui', 'tree')['elements'])

    d.cli('button', 'home')
    d.cli('ui', 'wait-gone', '--identifier', 'Listening', '--timeout', '10')
    assert not listening() and 'Turn On Siri' not in ocr_text()
    assert d.cli('button', 'siri')['button'] == 'siri'
    shown = None
    try:
        deadline = time.time() + 5
        while shown is None:
            if listening():
                shown = 'siri'
            elif 'Turn On Siri' in ocr_text():
                shown = 'sheet'
            else:
                assert time.time() < deadline, 'neither Siri nor the Turn On Siri sheet appeared'
                time.sleep(0.3)
    finally:
        if shown == 'sheet':
            screen = d.cli('screen', 'info')
            x = str(screen['width'] / 2)
            d.cli('screen', 'swipe', '--from-x', x, '--from-y', str(screen['height'] * 0.13),
                  '--to-x', x, '--to-y', str(screen['height'] * 0.86))
        else:
            d.cli('button', 'home')
        d.cli('ui', 'wait-gone', '--identifier', 'Listening', '--timeout', '10')
        d.cli('ui', 'wait-gone', 'Turn On Siri', '--source', 'ocr', '--timeout', '10')
    assert not listening() and 'Turn On Siri' not in ocr_text(), 'Siri UI remained after dismissal'


@case('screenshot_coordinates', 'screen', ['screen shot', 'screen info'])
def screenshot(d):
    d.fixture()
    info = d.cli('screen', 'info')
    shot = d.cli('screen', 'shot', '--base64')
    data = base64.b64decode(shot['data'])
    assert data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9')
    assert shot['width'] == info['width'] and shot['height'] == info['height'] and shot['coordinate_scale'] == 1
    assert shot['bytes'] == len(data)
    (ROOT / '.build/testhost.jpg').write_bytes(data)


@case('raster_ocr_and_description', 'screen', ['screen ocr', 'screen describe'])
def raster_ocr(d):
    d.fixture()
    result = d.cli('screen', 'ocr', expected=None)
    described = d.cli('screen', 'describe')
    assert described['frontmost']['bundle_id'] == BUNDLE
    assert described['elements']['source'] == 'ax'
    if 'error' in result:
        assert result['error'] == 'unavailable' and result['message'], result
        assert described['ocr']['error'] == 'unavailable', described['ocr']
        d.cli('url', 'open', 'icli-test://ocr')
        deadline = time.monotonic() + 30
        while 'ocr' not in (state := d.state()) and time.monotonic() < deadline:
            time.sleep(0.25)
        assert 'ocr' in state, 'TestHost did not finish its independent OCR request'
        oracle = state['ocr']
        # Vision can fail without an NSError when its text models are missing.
        assert not oracle['texts'], oracle
        d.observations.append('System Vision OCR is unavailable; direct OCR and screen description report it explicitly, '
                              'independently confirmed by TestHost (ok=%s, error=%r).' % (oracle['ok'], oracle['error']))
    elif d.cli('screen', 'info')['height'] < 750:
        # TestHost draws the OCR sample at y 670-750, below a 568-point screen.
        assert result['engine'] == 'vision', result
        d.observations.append("The screen is shorter than TestHost's OCR sample (y 670-750), so the recognized text "
                              "and its positions were not checked; OCR itself ran.")
    else:
        assert result['engine'] == 'vision'
        for text, expected_y in [('HELLO 123', 691), ('中文测试', 726)]:
            block = next(b for b in result['blocks'] if b['text'] == text)
            # Vision's confidence is coarse (0.3, 0.5, 1 on iOS 17) and says little
            # about a correct read; the exact text and its position are the oracle.
            assert abs(block['y']-expected_y) < 15 and block['confidence'] >= 0.3, block
        assert any(b['text'] == '中文测试' for b in described['ocr']['blocks'])
    assert not described['context_changed']
    assert base64.b64decode(described['screenshot']['data']).startswith(b'\xff\xd8')
    d.cli('screen', 'ocr', '--min-confidence', '2', expected=1)


@case('invalid_gesture_parameters', 'gestures', ['screen tap', 'screen swipe', 'screen pinch', 'screen drag', 'screen long-press', 'screen double-tap'])
def invalid_gestures(d):
    d.cli('screen', 'tap', 'nan', '10', expected=1)
    d.cli('screen', 'tap', '99999', '10', expected=1)
    d.cli('screen', 'long-press', '10', '10', '--seconds', '0', expected=1)
    d.cli('screen', 'double-tap', '10', '10', '--interval', 'nan', expected=1)
    d.cli('screen', 'drag', '--points', '[{"x":10}]', expected=1)
    d.cli('screen', 'swipe', '--from-x', '10', '--from-y', '10', '--to-x', '20', '--to-y', '20', '--seconds', '0', expected=1)
    d.cli('screen', 'pinch', '100', '100', '--from', '0', '--to', '50', expected=1)
    d.cli('screen', 'pinch', '100', '100', '--from', '50', '--to', '99999', expected=1)
    d.cli('screen', 'pinch', '100', '100', '--from', '10', '--to', '50', '--steps', '0', expected=1)


@case('unified_log_events', 'logs', ['log syslog'])
def unified_log(d):
    d.fixture()
    result = d.cli('log', 'syslog', '--seconds', '3', '--process', 'IcliTestHost', '--level', 'error')
    assert result['source'] == 'unified_log'
    assert any('icli-testhost-heartbeat' in event['message'] for event in result['entries']), result
    assert all(event['level'] in ['error', 'fault'] for event in result['entries'])
    # The filters run before the cap: three lines are enough for the heartbeat.
    marked = d.cli('log', 'syslog', '--seconds', '3', '--message-contains', 'icli-testhost-heartbeat', '--max-lines', '3')
    assert marked['entries'] and all('icli-testhost-heartbeat' in event['message'] for event in marked['entries']), marked



@case('extended_files', 'runtime', ['fs find', 'fs plist'])
def extended_files(d):
    path = '/tmp/icli-acceptance/sample.plist'
    xml = plistlib.dumps({'name': 'icli', 'count': 3}).decode()
    d.cli('fs', 'write', path, xml)
    assert path in d.cli('fs', 'find', '/tmp/icli-acceptance', '.plist')['matches']
    assert d.cli('fs', 'plist', path)['plist'] == {'name': 'icli', 'count': 3}


@case('filesystem_maintenance', 'runtime', ['fs mkdir', 'fs rm', 'fs link', 'fs chmod', 'fs chown', 'fs copy', 'fs move', 'fs plist-set'])
def filesystem_maintenance(d):
    folder = '/tmp/icli-fs-' + uuid.uuid4().hex
    source, copied, moved, link = [folder + '/' + name for name in ['source', 'copied', 'moved', 'link']]
    try:
        assert d.cli('fs', 'mkdir', folder, '--mode', '750')['created']
        assert d.run(['stat', '-c', '%a', d.sh(folder)]).stdout.strip() == '750'
        assert not d.cli('fs', 'mkdir', folder)['created']
        d.cli('fs', 'write', source, 'filesystem fixture 中文')
        d.cli('fs', 'copy', source, copied)
        assert d.run(['cmp', d.sh(source), d.sh(copied)]).returncode == 0
        d.cli('fs', 'copy', source, copied, expected=1)
        d.cli('fs', 'move', copied, moved)
        assert d.run(['test', '-e', d.sh(copied)]).returncode == 1
        assert d.run(['cat', d.sh(moved)]).stdout == 'filesystem fixture 中文'
        d.cli('fs', 'link', source, link)
        assert d.run(['readlink', d.sh(link)]).stdout.strip() == d.sh(source)
        d.cli('fs', 'link', moved, link, expected=1)
        d.cli('fs', 'link', moved, link, '--replace')
        assert d.run(['readlink', d.sh(link)]).stdout.strip() == d.sh(moved)
        d.cli('fs', 'chmod', source, '640')
        assert d.run(['stat', '-c', '%a', d.sh(source)]).stdout.strip() == '640'
        d.cli('fs', 'chmod', source, '888', expected=1)
        d.cli('fs', 'chown', source, '0:0', sudo=True)
        assert d.run(['stat', '-c', '%u:%g', d.sh(source)]).stdout.strip() == '0:0'
        d.cli('fs', 'chown', source, 'mobile:mobile', sudo=True)
        assert d.run(['stat', '-c', '%u:%g', d.sh(source)]).stdout.strip() == '501:501'
        for format in [plistlib.FMT_XML, plistlib.FMT_BINARY]:
            path = folder + '/settings.plist'
            body = plistlib.dumps({'keep': ['original'], 'flag': False}, fmt=format)
            d.cli('fs', 'write', path, base64.b64encode(body).decode(), '--encoding', 'base64')
            d.cli('fs', 'plist-set', path, 'flag', 'true')
            d.cli('fs', 'plist-set', path, 'count', '42')
            d.cli('fs', 'plist-set', path, 'flag', '--remove')
            actual = base64.b64decode(d.cli('fs', 'read', path, '--binary')['content'])
            assert plistlib.loads(actual) == {'keep': ['original'], 'count': 42}
            assert actual.startswith(b'bplist00') == (format == plistlib.FMT_BINARY)
            d.cli('fs', 'plist-set', path, 'count', 'invalid-json', expected=1)
            assert base64.b64decode(d.cli('fs', 'read', path, '--binary')['content']) == actual
        d.cli('fs', 'rm', source, expected=1)
        assert d.run(['test', '-f', d.sh(source)]).returncode == 0
        d.cli('fs', 'rm', folder, '--force', expected=1)
        d.cli('fs', 'rm', link, '--force')
        assert d.run(['test', '-f', d.sh(moved)]).returncode == 0
        d.cli('fs', 'rm', folder, '--recursive', '--force')
        assert d.run(['test', '-e', d.sh(folder)]).returncode == 1
        assert not d.cli('fs', 'rm', folder, '--force')['removed']
    finally:
        assert d.run(['rm', '-rf', d.sh(folder)], sudo=True).returncode == 0


@case('extended_app_metadata', 'apps', ['app search', 'app open', 'app handlers', 'app schemes', 'app binary', 'app data', 'proc list'])
def extended_apps(d):
    d.fixture()
    assert any(a['bundle_id'] == BUNDLE for a in d.cli('app', 'search', 'TestHost')['apps'])
    d.cli('app', 'open', 'icli-test://reset', '--bundle', BUNDLE)
    time.sleep(0.3)
    assert d.last_url() == 'icli-test://reset'
    handlers = d.cli('app', 'handlers', 'icli-test://reset')
    assert BUNDLE in json.dumps(handlers), handlers
    assert 'icli-test' in d.cli('app', 'schemes')['schemes'][BUNDLE]
    binary = d.cli('app', 'binary', BUNDLE)
    assert binary['encrypted'] is False and binary['executable'].endswith('IcliTestHost'), binary
    data = d.cli('app', 'data', BUNDLE)
    assert data['bundle_id'] == BUNDLE, data
    processes = d.cli('proc', 'list', '--filter', 'IcliTestHost')['processes']
    assert any(p['pid'] > 0 and p['name'] == 'IcliTestHost' for p in processes)


@case('rotation_and_lock', 'controls', ['device rotation get', 'device rotation set', 'device rotation lock get', 'device rotation lock set'])
def rotation(d):
    d.fixture()
    original = d.cli('device', 'rotation', 'get')
    try:
        d.cli('device', 'rotation', 'lock', 'set', 'off')
        assert d.cli('device', 'rotation', 'lock', 'get')['locked'] is False
        for value, degrees in [('landscape-left', 90), ('portrait', 0)]:
            d.cli('device', 'rotation', 'set', value)
            time.sleep(0.5)
            assert d.cli('device', 'rotation', 'get')['degrees'] == degrees
        d.cli('device', 'rotation', 'lock', 'set', 'on')
        assert d.cli('device', 'rotation', 'lock', 'get')['locked'] is True
        d.cli('device', 'rotation', 'set', 'diagonal', expected=1)
        d.cli('device', 'rotation', 'lock', 'set', 'invalid', expected=1)
    finally:
        d.cli('device', 'rotation', 'lock', 'set', 'off')
        d.cli('device', 'rotation', 'set', str(original['degrees']))
        d.cli('device', 'rotation', 'lock', 'set', 'on' if original['locked'] else 'off')


@case('developer_mode', 'controls', ['device devmode get', 'device devmode enable'])
def developer_mode(d):
    status = d.cli('device', 'devmode', 'get')
    assert all(isinstance(status[key], bool) for key in ['enabled', 'armed', 'writable']), status
    major = int(d.cli('device', 'info')['ios_version'].split('.')[0])
    if major < 16:
        # No Developer Mode before iOS 16, so nothing gates and amfid is not asked.
        assert status == {'enabled': True, 'armed': False, 'writable': False}, status
        assert d.cli('device', 'devmode', 'get', sudo=True) == status
        enabled = d.cli('device', 'devmode', 'enable')
        assert enabled['enabled'] and enabled['already_enabled'] and not enabled['restart_required'], enabled
        return
    # The kernel's own record of the state, read outside icli.
    # The bootstrap's sysctl: a rootless login's PATH has no /var/jb/usr/sbin.
    kernel = d.run([d.sh(d.jb('/usr/sbin/sysctl')), '-n', 'security.mac.amfi.developer_mode_status'])
    assert kernel.returncode == 0 and status['enabled'] == (kernel.stdout.strip() == '1'), (status, kernel.stdout)
    # amfid answers a status request without root or entitlements; root sees the same.
    assert d.cli('device', 'devmode', 'get', sudo=True) == status
    if not status['enabled']:
        # Arming changes the next boot, so it is left to an operator.
        d.observations.append('Developer Mode is off, so devmode enable was not run.')
        return
    enabled = d.cli('device', 'devmode', 'enable')
    assert enabled['enabled'] and enabled['already_enabled'] and not enabled['restart_required'], enabled
    assert d.cli('device', 'devmode', 'get') == status


@case('low_power_mode', 'controls', ['device low-power get', 'device low-power set'])
def low_power_mode(d):
    original = d.cli('device', 'low-power', 'get')
    assert original['method'] == 'powerd', original
    try:
        for value in [not original['enabled'], original['enabled']]:
            applied = d.cli('device', 'low-power', 'set', 'on' if value else 'off')
            assert applied['enabled'] is value and applied['changed'], applied
            # A new process reads the state through NSProcessInfo.
            assert d.cli('device', 'low-power', 'get')['enabled'] is value
        repeated = d.cli('device', 'low-power', 'set', 'on' if original['enabled'] else 'off')
        assert repeated['changed'] is False, repeated
        d.cli('device', 'low-power', 'set', 'maybe', expected=1)
    finally:
        d.cli('device', 'low-power', 'set', 'on' if original['enabled'] else 'off', expected=None)
        assert d.cli('device', 'low-power', 'get')['enabled'] == original['enabled']


@case('control_center', 'controls', ['cc list', 'cc get', 'cc set', 'cc toggle'])
def control_center(d):
    listed = {entry['toggle']: entry for entry in d.cli('cc', 'list', sudo=True)['toggles']}
    assert list(listed) == ['airplane', 'wifi', 'bluetooth', 'cellular', 'hotspot', 'airdrop', 'focus', 'silent',
                            'flashlight', 'mirroring', 'rotation-lock', 'low-power', 'appearance', 'vibration',
                            'system-haptics', 'ring-haptics', 'silent-haptics'], listed
    unreadable = {name: entry['error'] for name, entry in listed.items() if 'error' in entry}
    assert not unreadable, unreadable
    assert d.cli('cc', 'get', 'dnd', sudo=True)['toggle'] == 'focus'
    assert d.cli('cc', 'get', 'haptics', sudo=True)['toggle'] == 'vibration'
    d.cli('cc', 'get', 'teleporter', sudo=True, expected=1)
    d.cli('cc', 'set', 'mirroring', 'off', sudo=True, expected=1)
    d.cli('cc', 'set', 'bluetooth', 'maybe', sudo=True, expected=1)
    d.cli('cc', 'set', 'airdrop', 'on', sudo=True, expected=1)
    d.cli('cc', 'set', 'flashlight', '2', sudo=True, expected=1)
    d.cli('cc', 'set', 'focus', 'no-such-focus', sudo=True, expected=1)

    def restore(name, value):
        back = d.cli('cc', 'set', name, value, sudo=True, expected=None)
        assert back.get('state') == value or back.get('level') == value, back

    # Each on/off toggle: flip, read back from a new process, flip with
    # `toggle`, and set the original again, which must report no change.
    for name in ['bluetooth', 'cellular', 'rotation-lock', 'vibration', 'system-haptics', 'ring-haptics', 'silent-haptics']:
        original = listed[name]['state']
        flipped = 'off' if original == 'on' else 'on'
        try:
            applied = d.cli('cc', 'set', name, flipped, sudo=True)
            assert applied['state'] == flipped and applied['changed'], applied
            assert d.cli('cc', 'get', name, sudo=True)['state'] == flipped
            toggled = d.cli('cc', 'toggle', name, sudo=True)
            assert toggled['state'] == original and toggled['changed'], toggled
            again = d.cli('cc', 'set', name, original, sudo=True)
            assert again['changed'] is False, again
        finally:
            restore(name, original)

    hotspot = listed['hotspot']['state']
    if hotspot == 'unavailable':
        d.observations.append('Personal Hotspot is unavailable on this device, so cc set hotspot was not run.')
    else:
        try:
            applied = d.cli('cc', 'set', 'hotspot', 'off' if hotspot == 'on' else 'on', sudo=True)
            assert applied['changed'], applied
            assert d.cli('cc', 'get', 'hotspot', sudo=True)['state'] == applied['state']
        finally:
            restore('hotspot', hotspot)

    airdrop = listed['airdrop']['state']
    try:
        for value in ['everyone', 'off', 'contacts']:
            applied = d.cli('cc', 'set', 'airdrop', value, sudo=True)
            assert applied['state'] == value, applied
            assert d.cli('cc', 'get', 'airdrop', sudo=True)['state'] == value
        assert d.cli('cc', 'toggle', 'airdrop', sudo=True)['state'] == 'off'
    finally:
        restore('airdrop', airdrop)

    torch = listed['flashlight']['level']
    try:
        lit = d.cli('cc', 'set', 'flashlight', '0.5', sudo=True)
        assert lit['state'] == 'on' and lit['level'] == 0.5, lit
        assert d.cli('cc', 'get', 'flashlight', sudo=True)['level'] == 0.5
        assert d.cli('cc', 'set', 'flashlight', 'off', sudo=True)['level'] == 0
        assert d.cli('cc', 'set', 'flashlight', 'on', sudo=True)['level'] in [0.25, 0.5, 0.85, 1.0]
    finally:
        back = d.cli('cc', 'set', 'flashlight', str(torch), sudo=True, expected=None)
        assert back.get('level') == torch, back

    focus = d.cli('cc', 'get', 'focus', sudo=True)
    names = {mode['name'].lower(): mode['id'] for mode in focus['modes']}
    other = next((name for name, mode in names.items() if mode != focus.get('mode_id')
                  and mode != 'com.apple.donotdisturb.mode.default'), None)
    try:
        assert d.cli('cc', 'set', 'focus', 'off', sudo=True)['state'] == 'off'
        on = d.cli('cc', 'set', 'focus', 'on', sudo=True)
        assert on['mode_id'] == 'com.apple.donotdisturb.mode.default', on
        # The Focus outlives the icli process that turned it on.
        assert d.cli('cc', 'get', 'focus', sudo=True)['state'] == 'on'
        if other:
            assert d.cli('cc', 'set', 'focus', other, sudo=True)['mode_id'] == names[other]
        assert d.cli('cc', 'toggle', 'focus', sudo=True)['state'] == 'off'
    finally:
        back = d.cli('cc', 'set', 'focus', focus['mode_id'] if focus['enabled'] else 'off', sudo=True, expected=None)
        assert back.get('state') == focus['state'], back


@case('control_center_network', 'controls', ['cc set'])
def control_center_network(d):
    """Wi-Fi off and Airplane Mode on cut a Wi-Fi SSH session, so each runs in
    a detached script on the device that restores the toggle itself; the
    results are read after it finishes."""
    token = shlex.join(['env', 'ICLI_LEASE=' + d.lease]) + ' ' if d.lease else ''
    icli = token + d.binary
    log = '/tmp/icli-cc-network.log'
    for name, flipped, original in [('wifi', 'off', 'on'), ('airplane', 'on', 'off')]:
        start = d.cli('cc', 'get', name, sudo=True)
        if start['state'] != original:
            d.observations.append(f'{name} was {start["state"]} at the start, so its network check was not run.')
            continue
        script = (f'{icli} cc set {name} {flipped}; echo @@; sleep 3; {icli} cc get {name}; echo @@; '
                  f'{icli} cc set {name} {original}; echo @@; echo DONE')
        d.run(f'rm -f {log}; nohup sh -c {shlex.quote(script)} > {log} 2>&1 &', sudo=True)
        deadline = time.monotonic() + 90
        text = ''
        while time.monotonic() < deadline:
            time.sleep(3)
            try:
                text = d.run(['cat', log], timeout=15).stdout
            except subprocess.TimeoutExpired:
                continue
            if 'DONE' in text:
                break
        assert 'DONE' in text, f'{name}: the detached check did not finish: {text[-1000:]}'
        answers = [json.loads(chunk) for chunk in text.split('@@')[:3]]
        assert [answer.get('state') for answer in answers] == [flipped, flipped, original], answers
        assert answers[0]['changed'] and answers[2]['changed'], answers
        assert d.cli('cc', 'get', name, sudo=True)['state'] == original
        d.run(f'rm -f {log}', sudo=True)


@case('time_zone', 'controls', ['device timezone get', 'device timezone set', 'device timezone automatic'])
def time_zone(d):
    original = d.cli('device', 'timezone', 'get')
    assert original['identifier'] and isinstance(original['automatic'], bool), original
    # Two zones a whole hour apart, neither of them the original.
    zones = [zone for zone in ['Asia/Tokyo', 'America/New_York', 'Europe/Paris'] if zone != original['identifier']][:2]
    try:
        for zone in zones:
            applied = d.cli('device', 'timezone', 'set', zone)
            assert applied['identifier'] == zone and applied['automatic'] is False and applied['changed'], applied
            # A new process reads the zone from the link.
            assert d.cli('device', 'timezone', 'get')['identifier'] == zone
        repeated = d.cli('device', 'timezone', 'set', zones[-1])
        assert repeated['changed'] is False, repeated
        for name in ['Mars/Olympus', '../etc/passwd', 'Asia']:
            d.cli('device', 'timezone', 'set', name, expected=1)
        assert d.cli('device', 'timezone', 'get')['identifier'] == zones[-1]
        # Setting a zone turned the automatic zone off; turn it on and off
        # again whatever the original setting, which finally restores.
        for value in [True, False]:
            applied = d.cli('device', 'timezone', 'automatic', 'on' if value else 'off')
            assert applied['automatic'] is value and applied['changed'], applied
            assert d.cli('device', 'timezone', 'get')['automatic'] is value
            assert d.cli('device', 'timezone', 'automatic', 'on' if value else 'off')['changed'] is False
        d.cli('device', 'timezone', 'automatic', 'maybe', expected=1)
    finally:
        d.cli('device', 'timezone', 'set', original['identifier'], expected=None)
        if original['automatic']:
            d.cli('device', 'timezone', 'automatic', 'on', expected=None)
        restored = d.cli('device', 'timezone', 'get')
        assert restored['identifier'] == original['identifier'], restored
        assert restored['automatic'] == original['automatic'], restored


@case('darwin_notifications', 'controls', ['notify post', 'notify get'])
def darwin_notifications(d):
    name = f'dev.owngoal.icli.acceptance.{os.getpid()}'
    posted = d.cli('notify', 'post', name)
    assert posted == {'name': name, 'posted': True, 'delivered': True}, posted
    for value in [1, 2**64 - 1, 0]:
        applied = d.cli('notify', 'post', name, '--state', str(value))
        assert applied['delivered'] and applied['state'] == value, applied
    # notifyd drops a name's state with its last registration, and nothing
    # else observes this one, so the state is gone once the poster exits.
    assert d.cli('notify', 'get', name) == {'name': name, 'state': 0}
    # SpringBoard holds the lock state; the case runs unlocked.
    assert d.cli('notify', 'get', 'com.apple.springboard.lockstate')['state'] == 0
    # The argument parser rejects these before icli runs, so they print usage, not JSON.
    for value in ['-1', str(2**64)]:
        assert d.run([d.binary, 'notify', 'post', name, '--state', value]).returncode == 64
    assert d.cli('notify', 'post', '', expected=1)['error'] == 'failed'
    # notifyd may reserve com.apple.system. names for root: it refuses mobile's
    # post, or (iOS 26) accepts it and never delivers it. Root always posts them.
    system = d.cli('notify', 'post', 'com.apple.system.icli.acceptance', '--state', '1', expected=None,
                   unprivileged=d.can_drop_privileges)
    assert system.get('error') == 'unavailable' or system['posted'], system
    assert d.cli('notify', 'post', 'com.apple.system.icli.acceptance', sudo=True)['delivered']


def redact(entries):
    """Keep the device's real location out of the saved report."""
    for entry in entries:
        entry['stdout'] = entry['stderr'] = '[redacted: real location]'
        if 'location set' in entry['command']:
            entry['command'] = entry['command'].split(' location set ')[0] + ' location set [redacted]'


@case('location_simulation', 'location', ['location set', 'location clear', 'location get'])
def location_simulation(d):
    def at(reading, latitude, longitude):
        return abs(reading['latitude'] - latitude) < 1e-6 and abs(reading['longitude'] - longitude) < 1e-6

    for arguments in [['91', '10'], ['-90.5', '10'], ['10', '-180.5'], ['nan', '10'], ['10', 'inf'], ['10'], ['10', '20', '30'],
                      # A vertical accuracy of -1 marks the altitude unknown and is accepted (0.7.7).
                      ['10', '10', '--horizontal-accuracy=-1'],
                      ['10', '10', '--speed=-1'], ['10', '10', '--course', '360'], ['10', '10', '--altitude', 'nan']]:
        d.cli('location', 'set', *arguments, expected=1)
    d.cli('location', 'get', '--timeout', '0', expected=1)
    # locationd keeps the last simulated fix until a real one, and a Wi-Fi-only
    # device rejects real fixes far from it for about 15 minutes, so the case
    # ends by handing back the real location it found.
    private = len(d.trace)
    try:
        before = d.cli('location', 'get', '--timeout', '5', expected=None)
        off_exit = d.trace[-1]['exit']
    finally:
        redact(d.trace[private:])
    if before.get('message') == 'Location Services are turned off':
        # locationd hands out no fix, simulated or real, with the switch off;
        # setting one must say so at once rather than time out.
        d.observations.append('Location Services are turned off on this device, so only the refusal was tested; '
                              'turn them on in Settings > Privacy for the full round trip.')
        start = time.monotonic()
        refused = d.cli('location', 'set', '-33.861234', '151.209876', expected=off_exit)
        assert refused == {'error': before['error'], 'message': before['message']}, refused
        assert time.monotonic() - start < 5, 'location set did not fail fast with Location Services off'
        return
    real = None if before.get('error') or before['simulated'] else (before['latitude'], before['longitude'])
    try:
        first = (-33.861234, 151.209876)
        applied = d.cli('location', 'set', *map(str, first), '--altitude=-12.5', '--horizontal-accuracy', '7',
                        '--vertical-accuracy', '4', '--speed', '3', '--course', '135')
        assert applied['simulating'] and at(applied['location'], *first), applied
        # The setter has exited: new processes, as mobile and as root, read the
        # simulated fix, and it is still there after a pause.
        for sudo in [False, True]:
            reading = d.cli('location', 'get', '--timeout', '5', sudo=sudo, unprivileged=not sudo and d.can_drop_privileges)
            assert reading['fresh'] and reading['simulated'] and at(reading, *first), reading
            assert (reading['altitude'], reading['horizontal_accuracy'], reading['vertical_accuracy'],
                    reading['speed'], reading['course']) == (-12.5, 7, 4, 3, 135), reading
        time.sleep(15)
        reading = d.cli('location', 'get', '--timeout', '5')
        assert reading['fresh'] and reading['simulated'] and at(reading, *first), reading
        second = (48.851234, 2.351234)
        assert at(d.cli('location', 'set', *map(str, second))['location'], *second)
        reading = d.cli('location', 'get', '--timeout', '5')
        assert reading['fresh'] and reading['simulated'] and at(reading, *second), reading
        assert reading['speed'] == -1 and reading['course'] == -1, reading
        cleared = d.cli('location', 'clear')
        assert cleared['simulating'] is False and not (cleared['location']['fresh'] and cleared['location']['simulated']), cleared
        # Another process agrees: locationd no longer refreshes the simulated fix.
        reading = d.cli('location', 'get', '--timeout', '3')
        assert not (reading['fresh'] and reading['simulated']), reading
        if reading['simulated']:
            d.observations.append(f'After clear, locationd reported the last simulated location as stale '
                                  f'({reading["age_seconds"]:.0f} s old).')
    finally:
        if real:
            private = len(d.trace)
            d.run([d.binary, 'location', 'set', *map(str, real), '--horizontal-accuracy', '30'])
            redact(d.trace[private:])
        d.cli('location', 'clear')
    if real:
        d.observations.append('The real location was handed back before the final clear.')


@case('package_commands', 'packages', ['pkg list', 'pkg install', 'pkg remove', 'pkg tweaks', 'pkg status'])
def packages(d):
    name = 'dev.owngoal.icli.installtest'
    marker = d.install_prefix + '/var/mobile/Library/Caches/icli-install-test/marker.txt'
    assert d.cli('pkg', 'status', name)['installed'] is False
    try:
        installed = d.cli('pkg', 'install', '/tmp/icli-install-fixture.deb', sudo=True, timeout=150)
        assert installed['result'] == 'installed' and installed['version'] == '1.0', installed
        status = d.cli('pkg', 'status', name)
        assert status['installed'] and status['version'] == '1.0' and status['status'] == 'install ok installed', status
        assert any(p['package'] == name for p in d.cli('pkg', 'list', '--filter', name)['packages'])
        assert d.cli('fs', 'read', marker)['content'] == 'icli installation verified\n'
        # Same version again: the transaction runs but nothing changes (PKG-02 reinstall).
        again = d.cli('pkg', 'install', '/tmp/icli-install-fixture.deb', sudo=True, timeout=150)
        assert again['result'] == 'reinstalled' and again['previous_version'] == '1.0', again
    finally:
        removed = d.cli('pkg', 'remove', name, sudo=True)
    assert removed['removed'] is True and removed['previous_version'] == '1.0', removed
    assert d.cli('pkg', 'remove', name, sudo=True)['removed'] is False
    assert d.cli('pkg', 'status', name)['installed'] is False
    d.cli('fs', 'read', marker, expected=1)
    d.cli('pkg', 'install', '/tmp/icli-no-such-package.deb', sudo=True, expected=1)
    assert 'error' in d.cli('pkg', 'install', 'icli.no.such.package', sudo=True, expected=None)
    d.cli('pkg', 'status', 'Bad Name', expected=1)
    assert isinstance(d.cli('pkg', 'tweaks')['tweaks'], list)


@case('package_metadata_native', 'packages', ['pkg info', 'pkg extract', 'pkg compare'])
def package_metadata(d):
    info = d.cli('pkg', 'info', '/tmp/icli-install-fixture.deb')
    assert info['control']['Package'] == 'dev.owngoal.icli.installtest' and info['control']['Version'] == '1.0', info
    assert info['format'] == '2.0' and info['data_member'].startswith('data.tar') and info['extracted'] is False
    assert any(f['path'].endswith('icli-install-test/marker.txt') and f['type'] == 'file' for f in info['files']), info['files']
    stage = '/tmp/icli-extract-' + uuid.uuid4().hex
    try:
        extracted = d.cli('pkg', 'extract', '/tmp/icli-install-fixture.deb', stage)
        assert extracted['extracted'] is True
        assert d.cli('fs', 'read', stage + '/var/mobile/Library/Caches/icli-install-test/marker.txt')['content'] == 'icli installation verified\n'
        assert 'Package: dev.owngoal.icli.installtest' in d.cli('fs', 'read', stage + '/DEBIAN/control')['content']
        d.cli('pkg', 'extract', '/tmp/icli-install-fixture.deb', stage, expected=1)
    finally:
        d.run(['rm', '-rf', d.sh(stage)])
    d.cli('pkg', 'info', '/tmp/icli-no-such-package.deb', expected=1)
    d.cli('pkg', 'info', '/tmp/icli-install-fixture.ipa', expected=1)
    for left, right, relation in [('1.0', '1:0.9', 'lt'), ('1.0~beta', '1.0', 'lt'), ('2.0.6', '0:2.0.6:compat', 'lt'), ('1.0-2', '1.0-1', 'gt'), ('1.0', '1.0', 'eq')]:
        assert d.cli('pkg', 'compare', left, right)['relation'] == relation, (left, right)
    d.cli('pkg', 'compare', 'not a version', '1', expected=1)


@case('launchd_services', 'system', [
    'svc bootstrap', 'svc bootout', 'svc load', 'svc unload', 'svc enable',
    'svc disable', 'svc start', 'svc stop', 'svc kill',
    'svc remove', 'svc list', 'svc print', 'svc print-disabled', 'svc getenv',
    'svc setenv', 'svc unsetenv', 'svc status', 'svc paths',
])
def launchd_services(d):
    label = 'dev.owngoal.icli.testdaemon'
    plist = d.jb(f'/Library/LaunchDaemons/{label}.plist')
    folder = '/tmp/icli-daemons-' + uuid.uuid4().hex
    body = plistlib.dumps({'Label': label, 'ProgramArguments': [d.jb('/usr/bin/sleep'), '3600'], 'KeepAlive': True, 'RunAtLoad': True}).decode()
    initial = d.cli('svc', 'status', label)
    assert initial['enabled'] and not initial['loaded'] and not initial['running'], initial
    d.cli('svc', 'status', 'bad label!', expected=1)
    d.cli('svc', 'load', '/tmp/icli-no-such-daemon.plist', sudo=True, expected=1)
    d.cli('fs', 'write', '/tmp/icli-daemon.plist', body)
    staged, target, copies = d.sh('/tmp/icli-daemon.plist'), d.sh(plist), d.sh(folder)
    assert d.run(['sh', '-c', f'cp {staged} {target} && chown root:wheel {target} && chmod 644 {target} && mkdir -p {copies} && cp {target} {copies}/'], sudo=True).returncode == 0
    try:
        program = d.cli('svc', 'paths', plist)['plists'][0]['paths'][0]
        assert program['launchd'] == d.jb('/usr/bin/sleep') and program['exists'] is True, program
        loaded = d.cli('svc', 'bootstrap', plist, sudo=True)
        assert loaded['verified'] and loaded['services'][0]['label'] == label, loaded
        assert ('patched' in loaded) == (d.layout == 'roothide'), loaded
        time.sleep(1)
        status = d.cli('svc', 'status', label)
        assert status['loaded'] and status['running'] and status['pid'] > 0 and status['program'] == d.jb('/usr/bin/sleep'), status
        assert any(p['pid'] == status['pid'] for p in d.cli('proc', 'list', '--filter', 'sleep')['processes']), 'launchd pid is not a live process'
        assert d.cli('svc', 'list', label)['pid'] == status['pid']
        assert any(row['label'] == label for row in d.cli('svc', 'list')['services'])
        printed = d.cli('svc', 'print', label)
        assert printed['label'] == label and label in printed['description'], printed
        assert isinstance(d.cli('svc', 'print-disabled')['disabled'], dict)
        d.cli('svc', 'kill', 'TERM', label, sudo=True)
        # launchd holds a KeepAlive restart until the job's 10 s minimum
        # runtime has passed, so a daemon killed early comes back late.
        deadline = time.monotonic() + 15
        while True:
            time.sleep(1)
            killed_status = d.cli('svc', 'status', label)
            if killed_status['running'] or time.monotonic() > deadline:
                break
        assert killed_status['running'] and killed_status['pid'] != status['pid'], killed_status
        assert d.cli('svc', 'stop', label, sudo=True)['accepted'] is True
        time.sleep(1)
        assert d.cli('svc', 'start', label, sudo=True)['accepted'] is True
        env_key = 'ICLI_ACCEPTANCE_' + uuid.uuid4().hex.upper()
        assert d.cli('svc', 'getenv', env_key)['exists'] is False
        assert d.cli('svc', 'setenv', env_key, 'launchd-value', sudo=True)['verified'] is True
        assert d.cli('svc', 'getenv', env_key)['value'] == 'launchd-value'
        assert d.cli('svc', 'unsetenv', env_key, sudo=True)['verified'] is True
        assert d.cli('svc', 'getenv', env_key)['exists'] is False
        assert d.cli('svc', 'load', plist, sudo=True)['unchanged'] is True
        assert d.cli('svc', 'disable', label, sudo=True)['changed'] is True
        disabled = d.cli('svc', 'status', label)
        assert disabled['enabled'] is False and disabled['override'] is True, disabled
        assert d.cli('svc', 'disable', label, sudo=True)['changed'] is False
        assert d.cli('svc', 'enable', label, sudo=True)['changed'] is True
        assert d.cli('svc', 'status', label)['enabled'] is True
        refused_unprivileged(d, 'svc', 'disable', label)
        removed = d.cli('svc', 'remove', label, sudo=True)
        assert removed['accepted'] is True
        time.sleep(0.5)
        after = d.cli('svc', 'status', label)
        assert not after['loaded'] and not after['running'], after
        assert all(p['pid'] != status['pid'] for p in d.cli('proc', 'list', '--filter', 'sleep')['processes']), 'daemon process survived unload'
        reloaded = d.cli('svc', 'bootstrap', plist, sudo=True)
        assert reloaded['verified'] is True
        unloaded = d.cli('svc', 'bootout', plist, sudo=True)
        assert unloaded['verified'] and unloaded['services'][0]['loaded'] is False, unloaded
        assert d.cli('svc', 'unload', plist, sudo=True)['unchanged'] is True
        # SVC-03: a directory of daemons loads in one request.
        batch = d.cli('svc', 'load', folder, sudo=True)
        assert batch['verified'] and batch['services'][0]['path'] == f'{folder}/{label}.plist', batch
        time.sleep(1)
        assert d.cli('svc', 'status', label)['running'] is True
        assert d.cli('svc', 'unload', folder, sudo=True)['verified'] is True
    finally:
        d.cli('svc', 'unload', plist, sudo=True, expected=None)
        d.run(['rm', '-rf', d.sh(plist), d.sh(folder), d.sh('/tmp/icli-daemon.plist')], sudo=True)
    assert d.cli('svc', 'status', label)['loaded'] is False


@case('launchd_kickstart_upgrade', 'system', ['svc kickstart'])
def launchd_kickstart_upgrade(d):
    label = 'dev.owngoal.icli.kickstarttest'
    folder = d.jb('/var/tmp/icli-kickstart-' + uuid.uuid4().hex)
    program = folder + '/daemon'
    marker = folder + '/version.txt'
    plist = d.jb(f'/Library/LaunchDaemons/{label}.plist')
    body = plistlib.dumps({'Label': label, 'ProgramArguments': [program, marker],
                          'RunAtLoad': True, 'ThrottleInterval': 1}).decode()
    assert not d.cli('svc', 'status', label)['loaded']
    # Dopamine's bootstrap has no var/tmp until something makes it.
    scratch = d.jb('/var/tmp')
    made_scratch = d.run(['test', '-d', d.sh(scratch)]).returncode != 0
    if made_scratch:
        assert d.run(['mkdir', '-m', '1777', d.sh(scratch)], sudo=True).returncode == 0
    assert d.run(['mkdir', d.sh(folder)]).returncode == 0
    try:
        for version in [1, 2]:
            d.upload(ROOT / f'.build/install-fixtures/kickstart-daemon-{version}', folder + f'/daemon-{version}')
        assert d.run(['chown', '-R', 'root:wheel', d.sh(folder)], sudo=True).returncode == 0
        assert d.run(['cp', d.sh(folder + '/daemon-1'), d.sh(program)], sudo=True).returncode == 0
        d.cli('fs', 'write', plist, body, sudo=True)
        d.cli('svc', 'bootstrap', plist, sudo=True)

        def observed(version, previous_pid=None):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                result = d.run(['cat', d.sh(marker)])
                words = result.stdout.split()
                if result.returncode == 0 and len(words) == 2 and words[0] == str(version):
                    pid = int(words[1])
                    if pid > 0 and pid != previous_pid:
                        status = d.cli('svc', 'status', label)
                        assert status['running'] and status['pid'] == pid, status
                        return pid
                time.sleep(0.25)
            raise AssertionError(f'daemon version {version} did not start: {result.stdout}')

        first = observed(1)
        unchanged = d.cli('svc', 'kickstart', label, sudo=True)
        assert unchanged['accepted'] and unchanged['unchanged'], unchanged
        assert observed(1) == first
        # Atomic replacement preserves the running old image while changing
        # what launchd will execute, as a package upgrade does.
        assert d.run(['mv', d.sh(folder + '/daemon-2'), d.sh(program)], sudo=True).returncode == 0
        assert d.cli('svc', 'start', label, sudo=True)['accepted']
        assert observed(1) == first
        assert d.cli('svc', 'kickstart', label, sudo=True)['unchanged']
        assert observed(1) == first
        restarted = d.cli('svc', 'kickstart', '-k', label, sudo=True)
        assert restarted['accepted'] and restarted['kill'], restarted
        second = observed(2, first)
        assert restarted['pid'] == second, restarted
        d.observations.append({'old_pid': first, 'new_pid': second, 'running_version': 2})
        refused_unprivileged(d, 'svc', 'kickstart', '-k', label)
        d.cli('svc', 'kickstart', 'bad label!', sudo=True, expected=1)
        d.cli('svc', 'kickstart', label + '.missing', sudo=True, expected=1)
    finally:
        d.cli('svc', 'bootout', plist, sudo=True, expected=None)
        d.run(['rm', '-rf', d.sh(plist), d.sh(folder)], sudo=True)
        if made_scratch:
            d.run(['rmdir', d.sh(scratch)], sudo=True)
    assert not d.cli('svc', 'status', label)['loaded']


@case('app_registration_refresh', 'apps', ['app refresh', 'app unregister-dir', 'app register', 'app unregister'])
def app_refresh(d):
    bundle = 'dev.owngoal.icli.InstallFixture'
    folder = '/tmp/icli-apps-' + uuid.uuid4().hex
    app = folder + '/IcliInstallFixture.app'
    assert d.run(['mkdir', '-p', d.sh(folder)]).returncode == 0
    d.upload(ROOT / '.build/install-fixtures/Payload/IcliInstallFixture.app', app)
    try:
        # APP-01: registration is proven by LaunchServices listing the bundle at that path.
        registered = d.cli('app', 'register', app)
        assert registered['registered'] and registered['bundle_id'] == bundle, registered
        assert d.cli('app', 'info', bundle)['bundle_path'].endswith('/IcliInstallFixture.app')
        d.cli('app', 'register', folder + '/missing.app', expected=1)
        d.cli('app', 'unregister', app, expected=1)
        assert d.cli('app', 'unregister', app, '--force')['unregistered'] is True
        assert d.run(['test', '-f', d.sh(app) + '/Info.plist']).returncode == 0, 'unregister deleted the app bundle'
        d.cli('app', 'info', bundle, expected=1)
        assert d.cli('app', 'unregister', app, '--force')['unregistered'] is False
        d.cli('app', 'register', app)
        # APP-03: unchanged apps are skipped; missing bundles are unregistered.
        refreshed = d.cli('app', 'refresh', '--directory', folder)
        assert refreshed['registered'] == [] and refreshed['unchanged'] == [app.replace('/tmp/', '/var/tmp/')] and not refreshed['failed'] and not refreshed['unverified'], refreshed
        d.run(['rm', '-rf', d.sh(app)])
        # Missing bundles must retain LaunchServices' original directory URL.
        assert d.cli('app', 'unregister', app, '--force')['unregistered'] is True
        d.cli('app', 'info', bundle, expected=1)
        assert d.cli('app', 'unregister', app, '--force')['unregistered'] is False
        d.upload(ROOT / '.build/install-fixtures/Payload/IcliInstallFixture.app', app)
        d.cli('app', 'register', app)
        d.run(['rm', '-rf', d.sh(app)])
        refreshed = d.cli('app', 'refresh', '--directory', folder)
        assert refreshed['registered'] == [] and len(refreshed['unregistered']) == 1 and not refreshed['unverified'], refreshed
        d.cli('app', 'info', bundle, expected=1)
        d.cli('app', 'refresh', '--directory', folder + '/nonexistent', expected=1)
        d.upload(ROOT / '.build/install-fixtures/Payload/IcliInstallFixture.app', app)
        assert d.cli('app', 'refresh', '--directory', folder)['registered'] == [app.replace('/tmp/', '/var/tmp/')]
        # APP-04: batch unregistration of everything directly in a directory.
        d.cli('app', 'unregister-dir', folder, expected=1)
        removed = d.cli('app', 'unregister-dir', folder, '--force')
        assert removed['unregistered'] and not removed['failed'] and not removed['unverified'], removed
        d.cli('app', 'info', bundle, expected=1)
        assert d.cli('app', 'unregister', app, '--force')['unregistered'] is False
        # APP-02 on the bootstrap's own app directory, as root, restored by refresh.
        path = d.jb('/Applications/IcliTestHost.app')
        d.cli('app', 'unregister', path, expected=1)
        assert d.cli('app', 'unregister', path, '--force', sudo=True)['unregistered'] is True
        assert BUNDLE not in json.dumps(d.cli('app', 'handlers', 'icli-test://reset'))
    finally:
        d.cli('app', 'unregister-dir', folder, '--force', expected=None)
        d.run(['rm', '-rf', d.sh(folder)])
        restored = d.cli('sb', 'uicache', sudo=True, timeout=90)
    assert any(p.endswith('/IcliTestHost.app') for p in restored['registered']) and not restored['failed'], restored
    assert BUNDLE in json.dumps(d.cli('app', 'handlers', 'icli-test://reset'))
    d.fixture()


@case('app_network_policy', 'apps', ['app network get', 'app network repair'])
def app_network(d):
    before = d.cli('app', 'network', 'get', BUNDLE)
    assert before['bundle_id'] == BUNDLE and isinstance(before['allowed'], bool) and 'kCTWiFiDataUsagePolicy' in before['policy'], before
    repaired = d.cli('app', 'network', 'repair', BUNDLE, sudo=True)
    assert repaired['allowed'] is True and repaired['changed'] == (not before['allowed']), repaired
    after = d.cli('app', 'network', 'get', BUNDLE)
    assert after['policy']['kCTCellularDataUsagePolicy'] == 'kCTCellularDataUsagePolicyAlwaysAllow'
    assert after['policy']['kCTWiFiDataUsagePolicy'] == 'kCTCellularDataUsagePolicyAlwaysAllow'
    d.cli('app', 'network', 'get', 'not a bundle id', expected=1)
    d.fixture()
    d.cli('url', 'open', 'icli-test://network-probe')
    assert d.state()['network_bytes'] > 0, 'TestHost could not use the network after the repair'


@case('system_apps_visibility', 'system', ['sb system-apps get', 'sb system-apps set'])
def system_apps(d):
    original = d.cli('sb', 'system-apps', 'get')
    assert isinstance(original['visible'], bool) and isinstance(original['configured'], bool)
    flipped = not original['visible']
    try:
        changed = d.cli('sb', 'system-apps', 'set', 'on' if flipped else 'off', sudo=True)
        assert changed['changed'] and changed['visible'] is flipped and changed['requires_respring'], changed
        assert d.cli('sb', 'system-apps', 'get')['visible'] is flipped
        assert d.cli('sb', 'system-apps', 'set', 'on' if flipped else 'off', sudo=True)['changed'] is False
        # cfprefsd acknowledges synchronization before its disk flush finishes.
        deadline = time.monotonic() + 15
        while True:
            stored = d.cli('fs', 'plist', '/var/mobile/Library/Preferences/com.apple.springboard.plist', sudo=True)
            if stored['plist'].get('SBShowNonDefaultSystemApps') is flipped:
                break
            assert time.monotonic() < deadline, 'preference not persisted on disk'
            time.sleep(0.5)
        d.cli('sb', 'system-apps', 'set', 'maybe', sudo=True, expected=1)
    finally:
        d.cli('sb', 'system-apps', 'set', 'on' if original['visible'] else 'off', sudo=True)
    assert d.cli('sb', 'system-apps', 'get')['visible'] is original['visible']
    if not original['configured']:
        d.observations.append('SBShowNonDefaultSystemApps was absent before the test; it is now stored explicitly as false, which is the same default.')


@case('preferences_roundtrip', 'system', ['prefs read', 'prefs write', 'prefs delete'])
def preferences_roundtrip(d):
    domain = 'dev.owngoal.icli.prefs-test'
    token = uuid.uuid4().hex[:8]
    values = {
        'string': ('text 中文', 'text 中文'),
        'int': ('-7', -7),
        'float': ('2.5', 2.5),
        'bool': ('yes', True),
        'date': ('2024-01-02T03:04:05Z', '2024-01-02T03:04:05Z'),
        'data': (base64.b64encode(b'\x00icli').decode(), base64.b64encode(b'\x00icli').decode()),
        'json': ('{"list": [1, true, "x"], "ratio": 1.5}', {'list': [1, True, 'x'], 'ratio': 1.5}),
    }
    read_type = {'json': 'dictionary'}
    keys = {kind: f'{kind}-{token}' for kind in values}
    # The bootstrap's cfprefsd keeps a jailbroken process's non-Apple domains
    # in the jbroot (Dopamine's /var/jb/var/mobile, RootHide's jbroot that its
    # shell sees as /var/mobile); elsewhere they stay at the physical path.
    def plists(home):
        path = home + '/Library/Preferences/' + domain + '.plist'
        return list(dict.fromkeys([d.sh(d.jb(path)), d.sh(path)]))
    mobile_plists, root_plists = plists('/var/mobile'), plists('/var/root')
    path_domain = f'/tmp/icli-prefs-{token}.plist'
    # Dopamine's cfprefsd keeps a path domain under /tmp inside the jbroot.
    path_domain_files = list(dict.fromkeys([d.sh(d.jb(path_domain)), d.sh(path_domain)]))

    def on_disk(paths, sudo=False):
        for path in paths:
            result = d.run(['base64', path], sudo=sudo)
            if result.returncode == 0 and result.stdout.strip():
                return path, plistlib.loads(base64.b64decode(result.stdout))
        return None, {}

    def wait_on_disk(paths, check, sudo=False):
        # cfprefsd acknowledges synchronization before its disk flush finishes.
        deadline = time.monotonic() + 15
        while True:
            path, stored = on_disk(paths, sudo)
            if check(stored):
                return path, stored
            assert time.monotonic() < deadline, f'preferences not flushed to disk: {stored}'
            time.sleep(0.5)

    try:
        for kind, (text, expected) in values.items():
            written = d.cli('prefs', 'write', '--type', kind, domain, keys[kind], '--', text)
            assert written['value'] == expected and written['type'] == read_type.get(kind, kind) and written['user'] == 'mobile', written
        for sudo in [False, True]:
            listed = d.cli('prefs', 'read', domain, sudo=sudo, unprivileged=not sudo and d.can_drop_privileges)
            assert listed['user'] == 'mobile', listed
            for kind, (_, expected) in values.items():
                assert listed['values'][keys[kind]] == {'value': expected, 'type': read_type.get(kind, kind)}, (kind, listed)
            one = d.cli('prefs', 'read', domain, keys['int'], sudo=sudo)
            assert one['exists'] and one['value'] == -7 and one['type'] == 'int', one
        path, stored = wait_on_disk(mobile_plists, lambda stored: all(key in stored for key in keys.values()))
        assert stored[keys['date']] == datetime(2024, 1, 2, 3, 4, 5) and stored[keys['data']] == b'\x00icli' and stored[keys['bool']] is True, stored
        d.observations.append(f'mobile preferences for {domain} were flushed to {path}')
        written = d.cli('prefs', 'write', domain, keys['int'], '1700000000.25', '--type', 'date', '--notify', domain + '.changed', sudo=True)
        assert written['type'] == 'date' and written['value'] == '2023-11-14T22:13:20.250Z' and written['notified'] == domain + '.changed', written
        assert d.cli('prefs', 'read', domain, keys['int'])['type'] == 'date'

        # --user root is a separate set of preferences.
        root_key = 'root-' + token
        d.cli('prefs', 'write', domain, root_key, 'root only', '--user', 'root', sudo=True)
        assert d.cli('prefs', 'read', domain, root_key, '--user', 'root')['value'] == 'root only'
        assert not d.cli('prefs', 'read', domain, root_key, sudo=True)['exists']
        assert d.cli('prefs', 'delete', domain, root_key, '--user', 'root', sudo=True)['removed']

        # An absolute path to a .plist is a domain of its own.
        d.cli('prefs', 'write', path_domain, 'answer', '42', '--type', 'int')
        assert d.cli('prefs', 'read', path_domain)['values'] == {'answer': {'value': 42, 'type': 'int'}}
        stored_at, _ = wait_on_disk(path_domain_files, lambda stored: stored == {'answer': 42})
        if stored_at != d.sh(path_domain):
            d.observations.append(f'The path domain {path_domain} was flushed to {stored_at}')

        for kind, key in keys.items():
            removed = d.cli('prefs', 'delete', domain, key, sudo=kind == 'int')
            assert removed['removed'] and not removed['exists'], removed
        assert not d.cli('prefs', 'delete', domain, keys['int'])['removed']
        assert not any(key in d.cli('prefs', 'read', domain, sudo=True)['values'] for key in keys.values())
        wait_on_disk(mobile_plists, lambda stored: not any(key in stored for key in keys.values()))

        for arguments in [['write', domain, 'bad', '12x', '--type', 'int'], ['write', domain, 'bad', '1', '--type', 'integer'],
                          ['write', domain, 'bad', '[null]', '--type', 'json'], ['write', domain, 'bad', '"x"', '--type', 'json'],
                          ['write', domain, 'bad', 'maybe', '--type', 'bool'], ['write', domain, 'bad', '%%', '--type', 'data'],
                          ['read', domain, '--user', 'nobody'], ['read', '/tmp/not-a-plist']]:
            d.cli('prefs', *arguments, expected=1)
        assert 'bad' not in d.cli('prefs', 'read', domain)['values']

        # A real system domain is readable, and sudo still reads mobile's copy.
        springboard = d.cli('prefs', 'read', 'com.apple.springboard')
        assert springboard['count'] > 0 and springboard['count'] == len(springboard['values']), springboard
        assert set(d.cli('prefs', 'read', 'com.apple.springboard', sudo=True)['values']) == set(springboard['values'])
        disk = d.cli('fs', 'plist', '/var/mobile/Library/Preferences/com.apple.springboard.plist', sudo=True)['plist']
        assert len(set(disk) & set(springboard['values'])) >= len(disk) // 2, 'com.apple.springboard does not match its plist'
    finally:
        for key in keys.values():
            d.cli('prefs', 'delete', domain, key, expected=None)
        d.cli('prefs', 'delete', domain, 'root-' + token, '--user', 'root', expected=None, sudo=True)
        d.run(['rm', '-f'] + path_domain_files)
        # Only remove the scratch plists once they no longer hold anything;
        # cfprefsd may still be flushing the deletions above.
        for paths, sudo in [(mobile_plists, False), (root_plists, True)]:
            for path in paths:
                deadline = time.monotonic() + 5
                while d.run(['test', '-e', path], sudo=sudo).returncode == 0:
                    _, stored = on_disk([path], sudo)
                    if not stored:
                        d.run(['rm', '-f', path], sudo=sudo)
                    elif time.monotonic() > deadline:
                        d.observations.append(f'{path} still holds {sorted(stored)} and was left in place.')
                        break
                    if time.monotonic() > deadline:
                        d.observations.append(f'{path} could not be removed.')
                        break
                    time.sleep(0.5)


@case('account_password', 'system', ['account set-password'])
def account_password(d):
    # The case changes mobile's password and puts the current one back, so it
    # must know it: the login password for a mobile login, ICLI_MOBILE_PASSWORD
    # for any other login (root's password is not mobile's).
    password = d.password if d.user == 'mobile' else d.env.get('ICLI_MOBILE_PASSWORD', '')
    assert password, ('account_password needs mobile\'s current password to log in with the new value and restore the '
                      'original: ICLI_SSH_PASSWORD for a mobile login, ICLI_MOBILE_PASSWORD otherwise')
    temporary = 'icli-acceptance-' + uuid.uuid4().hex[:12]
    passwd = d.sh(d.jb('/etc/master.passwd'))

    def login(secret, command='id -u', input=None):
        # Password only: a key would log in whatever the password is.
        return subprocess.run(['sshpass', '-e', 'ssh', '-p', d.port, '-o', 'NumberOfPasswordPrompts=1', '-o', 'PubkeyAuthentication=no'] +
                              d.direct_options + ['mobile@' + d.host, command], env=dict(d.env, SSHPASS=secret), input=input or '',
                              capture_output=True, text=True, timeout=60)

    # Prove the password the case will restore is mobile's before changing anything.
    first = login(password)
    assert first.returncode == 0 and first.stdout.strip() == '501', 'mobile does not log in with the password the case would restore: ' + first.stderr
    snapshot = d.run(['sh', '-c', f'grep ^mobile: {passwd} | cut -d: -f2'], sudo=True)
    before = snapshot.stdout.strip()
    snapshot.icli_trace['stdout'] = '<redacted account hash>'
    # Procursus stores sha512-crypt; a stock iOS account database holds 13-character DES hashes.
    des = re.fullmatch(r'[./0-9A-Za-z]{13}', before) is not None
    assert before.startswith('$6$') or des, 'expected a sha512-crypt or DES hash for mobile'
    # Only root may change a password. These run while the runner's login still
    # works, and carry mobile's current password, so a broken check changes nothing.
    refused_unprivileged(d, 'account', 'set-password', 'mobile', input=password + '\n')
    assert d.run([d.binary, 'account', 'set-password', 'nobody-here'], sudo=True, input=password + '\n').returncode == 1
    # sudo reads its password from stdin only when it asks for one; -k makes it ask
    # even with cached credentials, so icli always gets the line after it.
    asks = d.user != 'root' and d.run('sudo -n -k true').returncode != 0

    def change(current, new):
        argv = [d.binary, 'account', 'set-password', 'mobile']
        if d.lease:
            argv = ['env', 'ICLI_LEASE=' + d.lease] + argv
        command = shlex.join(argv)
        if d.user != 'root':
            command = 'sudo -S -k -p "" ' + command
        # A mobile login authenticates with mobile's password as it is now.
        result = subprocess.run(d.prefix + ['ssh', '-p', d.port] + d.direct_options + [d.user + '@' + d.host, command],
                                env=dict(d.env, SSHPASS=current) if d.user == 'mobile' else d.env,
                                input=(current + '\n' if asks else '') + new + '\n', capture_output=True, text=True, timeout=60)
        d.trace.append({'command': 'account set-password mobile (stdin)', 'cli_arguments': ['account', 'set-password', 'mobile'], 'exit': result.returncode, 'seconds': 0, 'stdout': result.stdout[:2000], 'stderr': result.stderr[:500]})
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout)

    restored = None
    try:
        changed = change(password, temporary)
        assert changed['user'] == 'mobile' and changed['spwd_db_records'] == 3 and changed['scheme'] == 'sha512crypt', changed
        # The new password must log in, and sudo must take it, before anything else runs.
        check = login(temporary, f'sudo -S -p "" sh -c "id -u; grep ^mobile: {passwd} | cut -d: -f2"', input=temporary + '\n')
        assert check.returncode == 0 and check.stdout.splitlines()[0] == '0', 'new password rejected by sshd or sudo: ' + check.stderr
        # sshd and sudo just checked the digest with the system's own crypt;
        # scripts/test-sha512-crypt.sh checks it against known answers.
        stored = check.stdout.splitlines()[1]
        assert stored != before and re.fullmatch(r'\$6\$[./0-9A-Za-z]{16}\$[./0-9A-Za-z]{86}', stored) and stored.split('$')[2] == changed['salt'], 'stored hash is not the sha512-crypt set-password reported'
        assert temporary not in json.dumps(d.trace), 'password leaked into the trace'
    finally:
        # The second attempt covers a change that never took, for a mobile login.
        for current in [temporary, password]:
            try:
                restored = change(current, password)
                break
            except (AssertionError, ValueError, subprocess.TimeoutExpired):
                pass
        back = login(password)
        if restored is None or back.returncode != 0 or back.stdout.strip() != '501':
            # The console only, never the report: an operator needs it to recover.
            print(f'[account_password] could not restore mobile\'s password; it may still be {temporary}', file=sys.stderr, flush=True)
            raise AssertionError('mobile\'s original password no longer logs in; the temporary password is on the runner\'s console')
    assert restored['spwd_db_records'] == 3, restored
    d.observations.append('The new password is read from stdin and never appears in argv or the trace; the rootfs account database is untouched, so the stock system password remains valid for iOS itself.')
    if des:
        d.observations.append('mobile had a DES hash; set-password always writes sha512-crypt, so mobile now has a sha512-crypt hash of the same password rather than the original DES string.')


@case('environment_report', 'runtime', ['env info', 'env basebin'])
def environment(d):
    env = d.cli('env')
    assert env['layout'] == d.layout and env['jbroot'] == d.jbroot and env['platform_binary'] is True, env
    assert env['bootstrap_tools_present']['dpkg'] is True and isinstance(env['roothide_runtime_active'], bool)
    assert env['external_tools_used'] == {} and env['spawns_processes'] is False, env
    assert d.cli('env', 'info', sudo=True)['euid'] == 0
    installed = d.cli('env', 'basebin')
    assert 'bundled' not in installed, installed
    version = d.run(['cat', d.sh(d.jb('/basebin/.version'))])
    if version.returncode == 0:
        assert installed['installed_present'] is True and installed['installed'] == version.stdout.strip(), installed
    else:
        assert installed['installed_present'] is False, installed
        d.observations.append('This device has no BaseBin version file; the installed side of the comparison reports installed_present=false.')
    archive = '/tmp/icli-basebin-' + uuid.uuid4().hex + '.tar'
    assert d.run(['sh', '-c', f'rm -rf /tmp/icli-bb && mkdir -p /tmp/icli-bb/basebin && printf "2.3.4\\n" > /tmp/icli-bb/basebin/.version && tar -C /tmp/icli-bb -cf {d.sh(archive)} basebin && rm -rf /tmp/icli-bb']).returncode == 0
    try:
        compared = d.cli('env', 'basebin', '--bundled', archive)
        assert compared['bundled'] == '2.3.4' and compared['bundled_present'] and compared['matches'] is False and compared['update_available'] is True, compared
    finally:
        d.run(['rm', '-f', d.sh(archive)])
    d.cli('env', 'basebin', '--bundled', '/tmp/icli-no-such.tar', expected=1)


@case('boot_logo_render', 'system', ['device bootlogo'])
def boot_logo(d):
    mark = '/tmp/icli-mark-' + uuid.uuid4().hex + '.jpg'
    output = '/tmp/icli-bootlogo-' + uuid.uuid4().hex + '.jp2'
    try:
        d.cli('screen', 'shot', '--output', mark)
        screen = d.cli('screen', 'info')
        for dark in [True, False]:
            rendered = d.cli('device', 'bootlogo', '--mark', mark, '--output', output, *(['--dark'] if dark else []))
            assert rendered['format'] == 'public.jpeg-2000' and rendered['bytes'] > 1000, rendered
            # The boot screen is drawn in the fixed portrait space, whatever the UI orientation.
            short, long = sorted([round(screen['width'] * screen['scale']), round(screen['height'] * screen['scale'])])
            assert rendered['width'] == short and rendered['height'] == long, rendered
            assert max(rendered['mark_pixels']) == round(128 * screen['scale'])
            head = base64.b64decode(d.cli('fs', 'read', output, '--binary', '--limit', '12')['content'])
            assert head == b'\x00\x00\x00\x0cjP  \r\n\x87\n', head
        custom = d.cli('device', 'bootlogo', '--mark', mark, '--output', output, '--width', '640', '--height', '480', '--mark-points', '64')
        assert custom['width'] == 640 and custom['height'] == 480 and max(custom['mark_pixels']) == round(64 * screen['scale']), custom
        d.cli('device', 'bootlogo', '--mark', '/tmp/icli-no-mark.png', '--output', output, expected=1)
    finally:
        d.run(['rm', '-f', d.sh(mark), d.sh(output)])


def wait_for_reconnect(d, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if d.run(['true'], timeout=15).returncode == 0:
                return True
        except subprocess.TimeoutExpired:
            pass
        time.sleep(3)
    return False


def wait_usable(d, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        d.cli('button', 'wake', expected=None)
        if d.cli('env', expected=None).get('layout') == d.layout and d.cli('screen', 'info', expected=None).get('locked') is False:
            break
        time.sleep(3)


def request_reboot(d, userspace=False):
    arguments = ['device', 'reboot'] + (['--userspace'] if userspace else []) + ['--force']
    try:
        result = d.run([d.binary] + arguments, sudo=True)
    except subprocess.TimeoutExpired:
        # sshd can die without closing the TCP connection, leaving ssh hung until the timeout.
        d.trace.append({'command': ' '.join(arguments), 'cli_arguments': arguments, 'exit': None, 'seconds': 35, 'stdout': '', 'stderr': 'ssh timed out'})
        d.observations.append('SSH hung during the reboot call until its timeout; completion is checked after reconnecting, not inferred from the timeout.')
        return
    result.icli_trace['cli_arguments'] = arguments
    if result.returncode == 0:
        accepted = json.loads(result.stdout)
        assert accepted['accepted'] and accepted['kind'] == ('userspace' if userspace else 'full'), accepted
    else:
        assert result.returncode == 255, result.stdout + result.stderr
        d.observations.append('SSH disconnected during the reboot call before a JSON response; completion is checked after reconnecting, not inferred from the disconnect.')


@case('userspace_reboot', 'reboot', ['device reboot'])
def userspace_reboot(d):
    d.cli('device', 'reboot', '--userspace', sudo=True, expected=1)
    # As root this would restart the device; the helper never runs it privileged.
    refused_unprivileged(d, 'device', 'reboot', '--userspace', '--force')
    before = d.cli('device', 'info')
    session, boot = before['boot_session_uuid'], before['boot_time']
    names = ['logd', 'notifyd', 'SpringBoard']
    def service_pids():
        processes = d.cli('proc', 'list')['processes']
        pids = {p['name']: p['pid'] for p in processes if p['name'] in names}
        assert set(pids) == set(names), pids
        return pids
    pids_before = service_pids()
    request_reboot(d, userspace=True)
    time.sleep(20)
    assert wait_for_reconnect(d, 240), 'device did not come back after the userspace reboot'
    after = d.cli('device', 'info')
    assert after['boot_session_uuid'] == session, 'kernel boot session changed: this was a full reboot'
    # kern.boottime shifts slightly whenever the kernel corrects the wall clock, so allow a few seconds of drift.
    assert abs(after['boot_time'] - boot) < 5, 'kernel boot time changed: this was a full reboot'
    assert after['uptime_seconds'] > before['uptime_seconds'], 'kernel uptime restarted: this was a full reboot'
    # A passcode device comes back locked; ICLI_UNLOCK_WAIT gives the operator time to unlock it.
    wait_usable(d, max(120, d.unlock_wait()))
    assert d.cli('env')['platform_binary'] is True
    pids_after = service_pids()
    assert all(pids_after[name] != pids_before[name] for name in names), (pids_before, pids_after)
    d.observations.append(f'Userspace restart replaced system and UI services: {pids_before} -> {pids_after}; kernel boot time and boot session UUID remained unchanged.')
    d.fixture()
    assert d.cli('app', 'frontmost')['bundle_id'] == BUNDLE


@case('device_reboot', 'reboot', ['device reboot'])
def device_reboot(d):
    boot = d.cli('device', 'info')['boot_time']
    d.cli('fs', 'write', '/tmp/icli-reboot-marker', 'before-reboot', sudo=True)
    request_reboot(d)
    time.sleep(30)
    assert wait_for_reconnect(d, 420), 'device did not come back after the reboot'
    assert d.cli('device', 'info')['boot_time'] != boot, 'kernel boot time unchanged: the device did not reboot'
    wait_usable(d, 180)
    assert d.cli('env')['platform_binary'] is True and d.cli('svc', 'status', 'com.openssh.sshd')['loaded']
    assert d.cli('fs', 'read', '/tmp/icli-reboot-marker', expected=1).get('error'), '/tmp survived the full reboot'
    d.observations.append('A full reboot clears /tmp, so the install fixtures and TestHost must be uploaded again before rerunning other groups.')


@case('repository_configuration', 'packages', ['pkg repos', 'pkg add-repo'])
def repositories(d):
    path = d.sh(d.jb('/etc/apt/sources.list.d/icli.list'))
    backup = '/tmp/icli-repo-backup-' + uuid.uuid4().hex
    saved = d.run(['test', '-e', path]).returncode == 0
    if saved:
        assert d.run(['cp', '-p', path, backup], sudo=True).returncode == 0
    url = 'https://icli-acceptance.invalid/' + uuid.uuid4().hex
    try:
        assert d.cli('pkg', 'add-repo', url, sudo=True)['added'] is True
        assert d.cli('pkg', 'add-repo', url, sudo=True)['added'] is False
        assert url in json.dumps(d.cli('pkg', 'repos'))
        d.cli('pkg', 'add-repo', 'invalid\nrepository', sudo=True, expected=1)
    finally:
        if saved:
            assert d.run(['mv', backup, path], sudo=True).returncode == 0
        else:
            assert d.run(['rm', '-f', path], sudo=True).returncode == 0


@case('system_dumps', 'system', ['device jetsam', 'svc dump', 'sec keychain database'])
def system_dumps(d):
    # jetsam's priority list needs root; without it the field says why and the
    # rest of the snapshot stands.
    unprivileged = d.cli('device', 'jetsam', unprivileged=d.can_drop_privileges)
    assert unprivileged['memory'].get('hw_memsize', 0) > 0, unprivileged['memory']
    assert 'priorities' in unprivileged or unprivileged.get('priorities_error'), sorted(unprivileged)
    privileged = d.cli('device', 'jetsam', sudo=True)
    rows = privileged.get('priorities', [])
    assert len(rows) > 10 and all(isinstance(row['name'], str) for row in rows), privileged.get('priorities_error')
    assert any(row['name'] == 'SpringBoard' for row in rows), 'SpringBoard is not in a jetsam band'
    dump = d.cli('svc', 'dump', timeout=180)
    assert dump['count'] > 50 and dump['described'] + len(dump['errors']) >= dump['count'], {k: dump[k] for k in ['count', 'described']}
    refused_unprivileged(d, 'sec', 'keychain', 'database')
    keychain = d.cli('sec', 'keychain', 'database', sudo=True)
    assert keychain['source'] == 'database' and keychain['count'] == len(keychain['items']), sorted(keychain)
    assert all(item['protectedMetadata'] is True for item in keychain['items'])


@case('keychain_fixture', 'security', ['sec keychain list', 'sec keychain get', 'sec keychain add', 'sec keychain update', 'sec keychain delete'])
def keychain(d):
    service = 'icli.acceptance.' + uuid.uuid4().hex
    selection = ['--class', 'generic_password', '--service', service, '--account', 'acceptance', '--group', 'icli.test']
    assert d.cli('sec', 'keychain', 'list', *selection)['count'] == 0
    try:
        d.cli('sec', 'keychain', 'add', *selection, '--data', 'fixture-before')
        listed = d.cli('sec', 'keychain', 'list', *selection)
        assert listed['count'] == 1 and 'data' not in listed['items'][0]
        assert d.cli('sec', 'keychain', 'get', *selection)['items'][0]['data'] == 'fixture-before'
        d.cli('sec', 'keychain', 'update', *selection, '--data', 'fixture-after')
        assert d.cli('sec', 'keychain', 'get', *selection)['items'][0]['data'] == 'fixture-after'
        d.cli('sec', 'keychain', 'delete', *selection, expected=1)
    finally:
        d.cli('sec', 'keychain', 'delete', *selection, '--force')
    assert d.cli('sec', 'keychain', 'list', *selection)['count'] == 0
    d.cli('sec', 'keychain', 'get', *selection, expected=1)


@case('system_inspection', 'runtime', ['device network', 'device ioreg', 'sec ssl-killswitch'])
def system_inspection(d):
    addresses = d.cli('device', 'network')['addresses']
    assert any('127.0.0.1' in value for value in addresses)
    registry = d.cli('device', 'ioreg')
    assert registry, registry
    assert isinstance(d.cli('sec', 'ssl-killswitch')['present'], bool)


@case('on_device_self_tests', 'runtime', ['tests'])
def on_device_self_tests(d):
    d.fixture()
    # Verify capability results against an independent command invocation.
    # Vision is unavailable on some vphone builds and without a Metal device;
    # the self-test then skips OCR, and any other OCR error must fail it.
    ocr = d.cli('screen', 'ocr', expected=None)
    ocr_unavailable = ocr.get('error') == 'unavailable'
    expected_failures = {'ocr'} if ocr.get('error') and not ocr_unavailable else set()

    def verify_report(report, skipped, additional_failures=()):
        failures = expected_failures | set(additional_failures)
        skipped += ocr_unavailable
        assert {row['name'] for row in report['tests'] if row['result'] == 'failed'} == failures, report
        ocr_row = next(row for row in report['tests'] if row['name'] == 'ocr')
        assert ocr_row['result'] == ('skipped' if ocr_unavailable else 'passed' if 'ocr' not in failures else 'failed'), ocr_row
        assert report['status'] == (1 if failures else 0), report
        assert report['failed'] == len(failures) and report['skipped'] == skipped, report
        assert report['passed'] + report['failed'] + report['skipped'] == len(report['tests']), report
        assert report['complete'] == (not failures and skipped == 0), report

    mismatch = d.cli('tests', '--expect-layout', 'rootful' if d.layout != 'rootful' else 'rootless', expected=1)
    assert 'no tests were run' in mismatch['message'], mismatch
    invalid = d.run([d.binary, 'tests', '--expect-layout', 'invalid'])
    assert invalid.returncode != 0 and 'Expected layout must be' in invalid.stderr, invalid.stderr
    partial = d.cli('tests', '--expect-layout', d.layout, timeout=120, expected=1 if expected_failures else 0)
    verify_report(partial, skipped=1)
    assert any(row['name'] == 'app_registration_refresh' and row['result'] == 'skipped' for row in partial['tests'])
    fixture = '/tmp/icli-selftest-source-' + uuid.uuid4().hex + '.app'
    d.upload(ROOT / '.build/install-fixtures/SelfTestFixture.app', fixture)
    try:
        result = d.cli('tests', '--expect-layout', d.layout, '--registration-fixture', fixture, timeout=120, expected=1 if expected_failures else 0)
        (ROOT / f'.build/selftest-{d.layout}.json').write_text(json.dumps(result, indent=2) + '\n')
        verify_report(result, skipped=0)
        failure = d.cli('tests', '--registration-fixture', fixture + '/missing.app', timeout=120, expected=1)
        verify_report(failure, skipped=0, additional_failures={'app_registration_refresh'})
    finally:
        d.run(['rm', '-rf', d.sh(fixture)])


@case('icon_cache', 'system', ['sb uicache'])
def icon_cache(d):
    d.fixture()
    before = next(app['pid'] for app in d.cli('app', 'running')['apps'] if app['bundle_id'] == BUNDLE)
    refreshed = d.cli('sb', 'uicache', sudo=True, timeout=90)
    assert refreshed['directory'].endswith('/Applications') and not refreshed['failed'] and not refreshed['unverified'], refreshed
    assert any(path.endswith('/IcliTestHost.app') for path in refreshed['unchanged'])
    after = next(app['pid'] for app in d.cli('app', 'running')['apps'] if app['bundle_id'] == BUNDLE)
    assert before == after, 'refresh terminated or restarted an unchanged app'
    assert d.cli('app', 'frontmost')['bundle_id'] == BUNDLE


@case('registration_uncontained_plugin', 'apps', ['app register', 'app refresh', 'app unregister'])
def registration_uncontained_plugin(d):
    # LaunchServices can report a no-container plug-in as containerized; that must
    # neither fail a registration nor register the app again on every refresh.
    directory = '/tmp/icli-uncontained-' + uuid.uuid4().hex
    app = directory + '/IcliUncontainedFixture.app'
    d.run(['mkdir', '-p', d.sh(directory)])
    d.upload(ROOT / '.build/install-fixtures/uncontained-plugin/IcliUncontainedFixture.app', app)
    try:
        registered = d.cli('app', 'register', app)
        assert registered['registered'] and registered['plugins'] == ['dev.owngoal.icli.UncontainedFixture.Tunnel'], registered
        refreshed = d.cli('app', 'refresh', '--directory', directory)
        assert not refreshed['registered'] and not refreshed['unverified'] and len(refreshed['unchanged']) == 1, refreshed
    finally:
        d.cli('app', 'unregister', app, '--force', expected=None)
        d.run(['rm', '-rf', d.sh(directory)])


@case('loopback_packet_capture', 'network', ['net capture'])
def network_capture(d):
    for value in ['nan', '-1', '0', '61']:
        d.cli('net', 'capture', '--seconds=' + value, expected=1)
    d.fixture()
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=1) as pool:
        capture = pool.submit(d.cli, 'net', 'capture', '--seconds', '3', '--interface', 'lo0', '--filter', 'udp port 54321', sudo=True)
        time.sleep(0.5)
        d.cli('url', 'open', 'icli-test://network-probe')
        assert d.state()['network_bytes'] > 0
        result = capture.result()
    assert 2 <= time.monotonic() - start < 8
    try:
        assert result['bytes'] > 24 and result['interface'] == 'lo0'
        # Parse the pcap here so the check does not depend on tcpdump being installed.
        capture = base64.b64decode(d.cli('fs', 'read', result['path'], '--binary', sudo=True)['content'])
        assert udp_ports(capture) & {54321}, 'no UDP packet for port 54321 in the capture'
    finally:
        assert d.run(['rm', '-f', d.sh(result['path'])], sudo=True).returncode == 0


def udp_ports(capture):
    """Destination and source UDP ports of IPv4/IPv6 packets in a classic pcap."""
    magic = capture[:4]
    endian = '<' if magic in (b'\xd4\xc3\xb2\xa1', b'\x4d\x3c\xb2\xa1') else '>'
    link = struct.unpack(endian + 'I', capture[20:24])[0]
    ports, offset = set(), 24
    while offset + 16 <= len(capture):
        included = struct.unpack(endian + 'I', capture[offset + 8:offset + 12])[0]
        frame = capture[offset + 16:offset + 16 + included]
        offset += 16 + included
        # lo0 uses DLT_NULL (a 4-byte host-order family) or DLT_LOOP (network order).
        packet = frame[4:] if link in (0, 108) else frame[14:]
        if packet[:1] and packet[0] >> 4 == 4 and len(packet) >= 20 and packet[9] == 17:
            header = (packet[0] & 0x0f) * 4
            ports |= set(struct.unpack('>HH', packet[header:header + 4]))
        elif packet[:1] and packet[0] >> 4 == 6 and len(packet) >= 48 and packet[6] == 17:
            ports |= set(struct.unpack('>HH', packet[40:44]))
    return ports


@case('springboard_restart', 'system', ['sb respring'])
def springboard_restart(d):
    def springboard_pid():
        return [p['pid'] for p in d.cli('proc', 'list', '--filter', 'SpringBoard')['processes'] if p['name'] == 'SpringBoard']
    before = springboard_pid()
    assert before, 'SpringBoard is not running'
    passcode = d.passcode_enabled()
    if passcode and not d.can_unlock_after_lock():
        d.observations.append('sb respring was not run: configure ICLI_TEST_SAVED_UNLOCK=1 or ICLI_UNLOCK_WAIT to unlock afterward.')
        return
    restarted = d.cli('sb', 'respring', timeout=30)
    assert restarted['restarted'] and restarted['previous_pid'] == before[0] and restarted['pid'] != before[0], restarted
    assert restarted['method'] == 'frontboard_relaunch', restarted
    time.sleep(3)
    # SpringBoard comes back on the lock screen with the display off, which
    # blocks interactive commands, proc list included. Without a passcode,
    # button wake (allowed while locked) must leave it usable again.
    if passcode:
        d.wait_unlocked('sb respring')
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        d.cli('button', 'wake', expected=None)
        time.sleep(1)
        listed = d.cli('proc', 'list', '--filter', 'SpringBoard', expected=None)
        after = [p['pid'] for p in listed.get('processes', []) if p['name'] == 'SpringBoard']
        if after and after != before:
            break
    else:
        raise AssertionError('SpringBoard did not restart')
    info = d.cli('screen', 'info')
    assert not info['locked'] and not info['screen_off'], info
    # Root uses the same FrontBoard path; SpringBoard's pid must change again.
    second = springboard_pid()
    again = d.cli('sb', 'respring', sudo=True, timeout=30)
    assert again['restarted'] and again['previous_pid'] == second[0] and again['pid'] != second[0], again
    if passcode:
        d.wait_unlocked('sb respring as root')
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        d.cli('button', 'wake', expected=None)
        if d.cli('screen', 'info', expected=None).get('locked') is False:
            break
        time.sleep(1)
    assert d.cli('screen', 'info')['locked'] is False


@case('lock_state_after_respring', 'system', ['lock', 'screen info', 'status'])
def lock_state_after_respring(d):
    # SpringBoard writes com.apple.springboard.lockstate only when its UI lock
    # changes, and notifyd keeps the value across a respring. One that comes
    # back unlocked (SBDontLockAfterCrash, as NoPassAfterRespring sets it)
    # leaves the killed SpringBoard's 1 behind; icli must not read that as
    # locked or block commands on it.
    if d.user != 'root':
        d.observations.append('not run: restoring the lock needs icli unlock, which needs root.')
        return
    d.fixture()
    try:
        locked = d.cli('lock')
        assert locked['locked'] and locked['screen_off'], locked
        assert d.cli('notify', 'get', 'com.apple.springboard.lockstate')['state'] == 1
        # Killed, as when the stale state was first seen, not relaunched
        # through FrontBoard (sb respring).
        before = d.cli('status')['springboard_pid']
        killed = d.run('/var/jb/usr/bin/killall SpringBoard')
        assert killed.returncode == 0, killed.stderr
        # Allowed while locked; wait for the new SpringBoard to answer its port.
        deadline = time.monotonic() + 30
        while True:
            d.cli('button', 'wake', expected=None)
            info = d.cli('screen', 'info', expected=None)
            pid = d.cli('status', expected=None).get('springboard_pid')
            # A starting SpringBoard answers locked before it has decided; one
            # that skips the boot lock turns unlocked without writing lockstate.
            # Only one still locked at the deadline is on the lock screen.
            if (pid and pid != before and info.get('lock_sources', {}).get('springboard') is False
                    and not info.get('screen_off')):
                break
            if time.monotonic() > deadline:
                assert pid and pid != before and info.get('lock_sources', {}).get('springboard'), \
                    f'SpringBoard did not answer after the respring: {info}'
                d.observations.append('SpringBoard restarted on the lock screen, so lockstate was rewritten '
                                      'and there was no stale state to read.')
                return
            time.sleep(1)
        sources = info['lock_sources']
        assert info['locked'] is False, info
        if not sources['notification']:
            d.observations.append('SpringBoard restarted unlocked and rewrote lockstate to 0.')
            return
        assert sources == {'springboard': False, 'notification': True, 'agree': False, 'keybag': False}, info
        status = d.cli('status')
        assert status['locked'] is False and status['lock_sources'] == sources, status
        # The disagreement is reported, not enforced.
        tree = d.cli('ui', 'tree')
        assert tree['count'] > 0 and tree['warning'].startswith('lock sources disagree'), tree
    finally:
        # A failure above must not leave a locked device to every later case.
        unlocked = d.cli('unlock', expected=None)
    assert unlocked.get('status') == 0, unlocked
    info = d.cli('screen', 'info')
    assert not info['locked'] and not info['screen_off'], info
    d.fixture()


def run_binary(d, arguments, timeout=35):
    """Runs icli with stdout kept as bytes, for commands that write raw data."""
    command = shlex.join((['env', 'ICLI_LEASE=' + d.lease] if d.lease else []) + [d.binary] + list(arguments))
    start = time.monotonic()
    result = subprocess.run(d.prefix + ['ssh', '-p', d.port] + d.options + [d.user + '@' + d.host, command],
                            env=d.env, capture_output=True, timeout=timeout)
    d.trace.append({'command': command, 'cli_arguments': list(arguments), 'exit': result.returncode,
                    'seconds': round(time.monotonic()-start, 3), 'stdout_bytes': len(result.stdout),
                    'stderr': result.stderr[:2000].decode(errors='replace')})
    return result


def jpeg_size(data):
    """Independent JPEG check: markers up to the scan, then the EOI as the last
    two bytes and nowhere earlier. Returns (width, height) from the frame header."""
    assert data[:2] == b'\xff\xd8', data[:16]
    offset, size = 2, None
    while True:
        assert data[offset] == 0xff, f'no marker at {offset}'
        marker = data[offset + 1]
        length = struct.unpack('>H', data[offset + 2:offset + 4])[0]
        if marker in (0xc0, 0xc1, 0xc2):
            height, width = struct.unpack('>HH', data[offset + 5:offset + 9])
            size = (width, height)
        if marker == 0xda:
            break
        offset += 2 + length
    assert size, 'no frame header before the scan'
    # Entropy-coded data stuffs 0xff as ff00; ffd9 can only be the end of image.
    assert data.index(b'\xff\xd9', offset) == len(data) - 2, 'bytes after the JPEG end of image'
    return size


def batch(d, steps, expected):
    return d.cli('batch', input=steps if isinstance(steps, str) else json.dumps(steps), expected=expected)


def wait_state(d, check, seconds=5):
    deadline = time.monotonic() + seconds
    while True:
        state = d.state()
        if check(state):
            return state
        assert time.monotonic() < deadline, f'TestHost state never matched: {state}'
        time.sleep(0.2)


@case('batch_steps', 'runtime', ['batch'])
def batch_steps(d):
    d.fixture()
    lock = d.cli('device', 'info')['lock']['passcode_enabled']
    # Every step passes, including a nested expect; the URL step's effect shows it ran.
    passed = batch(d, [{'argv': ['app', 'frontmost'], 'expect': {'bundle_id': BUNDLE, 'verified': True}},
                       {'argv': ['device', 'info'], 'expect': {'lock.passcode_enabled': lock}},
                       ['url', 'open', 'icli-test://blur']], expected=0)
    assert passed['ok'] and passed['status'] == 0 and passed['completed'] == passed['count'] == 3, passed
    assert 'failed_step' not in passed and all(step['ok'] and step['exit_code'] == 0 for step in passed['steps']), passed
    assert [step['index'] for step in passed['steps']] == [0, 1, 2], passed
    assert d.last_url() == 'icli-test://blur'

    # An unmet expect stops the batch: the URL step after it never runs.
    d.fixture()
    stopped = batch(d, [{'argv': ['app', 'frontmost'], 'expect': {'bundle_id': 'icli.wrong', 'verified': True}},
                        ['url', 'open', 'icli-test://blur']], expected=1)
    assert not stopped['ok'] and stopped['failed_step'] == 0 and stopped['completed'] == 1 and stopped['count'] == 2, stopped
    assert stopped['steps'][0]['expect_failed'] == ['bundle_id'] and stopped['steps'][0]['result']['bundle_id'] == BUNDLE, stopped
    assert d.last_url() == 'icli-test://reset', 'a step after the failure ran'

    # A failing command also stops it, with that command's own result.
    d.fixture()
    failed = batch(d, [['ui', 'tap', 'no-such-element'], ['url', 'open', 'icli-test://blur']], expected=1)
    assert failed['completed'] == 1 and failed['steps'][0]['result']['message'] == 'element not found', failed
    assert d.last_url() == 'icli-test://reset', 'a step after the failure ran'

    # continue_on_error runs the rest, and the batch still fails on the first failure.
    d.fixture()
    continued = batch(d, [{'argv': ['ui', 'tap', 'no-such-element'], 'continue_on_error': True},
                          ['url', 'open', 'icli-test://blur']], expected=1)
    assert not continued['ok'] and continued['failed_step'] == 0 and continued['completed'] == 2, continued
    assert not continued['steps'][0]['ok'] and continued['steps'][1]['ok'], continued
    assert d.last_url() == 'icli-test://blur', 'continue_on_error did not run the next step'

    # The exit status is the first failed step's: 64 for a usage error, not a later step's 1.
    usage = batch(d, [{'argv': ['screen', 'no-such-command'], 'continue_on_error': True},
                      ['ui', 'tap', 'no-such-element']], expected=64)
    assert usage['status'] == 64 and usage['failed_step'] == 0 and usage['completed'] == 2, usage
    assert usage['steps'][0]['exit_code'] == 64 and 'no-such-command' in usage['steps'][0]['message'], usage
    assert usage['steps'][1]['exit_code'] == 1, usage

    # Refused steps and malformed input stop the batch before any step runs.
    for command in [['batch'], ['probe', '/tmp/x.js'], ['tests']]:
        d.fixture()
        refused = batch(d, [['url', 'open', 'icli-test://blur'], command], expected=1)
        assert refused['error'] == 'failed' and f'{command[0]} cannot run inside a batch' in refused['message'], refused
        assert d.last_url() == 'icli-test://reset', f'a step ran before {command[0]} was refused'
    for steps, message in [('', 'JSON array'), ('{"argv": ["app", "frontmost"]}', 'JSON array'), ([], 'JSON array'),
                           ([['app', 'frontmost']] * 1001, 'JSON array'),
                           ([{'argv': []}], 'non-empty list'), ([{'argv': ['app', 1]}], 'non-empty list'),
                           ([{'argv': ['app', 'frontmost'], 'bogus': 1}], 'unknown field bogus'),
                           ([{'argv': ['app', 'frontmost'], 'expect': ['bundle_id']}], 'expect must be an object'),
                           ([{'argv': ['app', 'frontmost'], 'delay_ms': 60001}], 'delay_ms must be 0-60000'),
                           ([{'argv': ['app', 'frontmost'], 'delay_ms': 'soon'}], 'delay_ms must be 0-60000')]:
        rejected = batch(d, steps, expected=1)
        assert message in rejected['message'] and 'steps' not in rejected, (steps if isinstance(steps, str) else steps[:2], rejected)


@case('batch_refuses_stdout_screenshot', 'runtime', ['batch'])
def batch_refuses_stdout_screenshot(d):
    # 'screen shot --stdout' cannot be a step: like the other refused commands,
    # the batch must refuse it with a JSON answer and run nothing.
    d.fixture()
    result = d.run([d.binary, 'batch'], input=json.dumps([['url', 'open', 'icli-test://blur'], ['screen', 'shot', '--stdout']]))
    assert result.returncode == 1, result.returncode
    assert not result.stdout.startswith('\xff\xd8'), 'a JPEG reached the batch output'
    assert d.last_url() == 'icli-test://reset', 'the step before screen shot --stdout ran before the refusal'
    answer = json.loads(result.stdout)
    assert 'cannot run inside a batch' in answer['message'], answer


@case('screen_shot_stdout', 'screen', ['screen shot'])
def screen_shot_stdout(d):
    d.fixture()
    result = run_binary(d, ['screen', 'shot', '--stdout'])
    assert result.returncode == 0 and result.stderr == b'', (result.returncode, result.stderr[:500])
    size = jpeg_size(result.stdout)
    # Same picture geometry as the JSON route, which the screenshot case checks against screen info.
    shot = d.cli('screen', 'shot', '--base64')
    assert size == jpeg_size(base64.b64decode(shot['data'])) == (shot['width'], shot['height']), (size, shot['width'], shot['height'])
    # Usage errors still keep stdout clean.
    bad = run_binary(d, ['screen', 'shot', '--stdout', '--bogus'])
    assert bad.returncode == 64 and bad.stdout == b'', (bad.returncode, bad.stdout[:200])


# TestHost's "Ready element" label, which toggles one second after icli-test://toggle.
READY_REGION = '24,307,360,30'


@case('screen_wait', 'screen', ['screen wait', 'screen shot'])
def screen_wait(d):
    baseline = '/tmp/icli-acceptance-wait-' + uuid.uuid4().hex + '.jpg'
    try:
        d.fixture()
        stable = d.cli('screen', 'wait', '--stable', '--stable-for', '0.5', '--timeout', '5')
        assert stable['stable'] and stable['stable_ms'] >= 500 and stable['frames'] >= 2 and 'changed' not in stable, stable
        assert stable['trigger'] == 'frames', stable

        # A change after a saved baseline is seen, and then waited out until it settles.
        d.cli('screen', 'shot', '--output', baseline)
        d.cli('url', 'open', 'icli-test://toggle')
        seen = d.cli('screen', 'wait', '--baseline', baseline, '--changed', '--stable', '--region', READY_REGION, '--timeout', '8')
        assert seen['changed'] and seen['stable'] and seen['difference'] > 0.001, seen
        assert d.state()['delayed_visible'], 'TestHost did not show the label the wait reported'
        # The same rectangle without the label still matches the baseline elsewhere.
        title = d.cli('screen', 'wait', '--baseline', baseline, '--changed', '--region', '24,65,360,40', '--timeout', '0.5', expected=1)
        assert not title['changed'], title

        # With nothing changing, --changed runs out its timeout and fails.
        unchanged = d.cli('screen', 'wait', '--changed', '--region', READY_REGION, '--timeout', '1', expected=1)
        assert not unchanged['changed'] and unchanged['waited_ms'] >= 1000 and unchanged['frames'] >= 2, unchanged
        assert unchanged['difference'] <= 0.001, unchanged

        for arguments in [[], ['--stable', '--baseline', baseline], ['--changed', '--region', '1,2,3'],
                          ['--changed', '--region', '0,0,0,10'], ['--changed', '--timeout', '61'],
                          ['--changed', '--baseline', '/tmp/icli-no-such-baseline.jpg']]:
            d.cli('screen', 'wait', *arguments, expected=1)
        # Documented (docs/usage/interaction.md): a timeout exits 1 with error timed_out.
        assert unchanged['error'] == 'timed_out' and unchanged['message'] == 'the screen did not change', unchanged
    finally:
        d.run(['rm', '-f', baseline])


@case('ui_source_ocr', 'ax', ['ui tap', 'ui wait', 'ui wait-gone'])
def ui_source_ocr(d):
    d.fixture()
    if d.cli('screen', 'ocr', expected=None).get('error') == 'unavailable':
        raise AssertionError('System OCR is unavailable on this device; --source ocr cannot be tested')
    assert d.cli('screen', 'info')['height'] >= 750, "TestHost's drawn text (y 670-750) is off this screen"
    # "HELLO 123" is drawn into an image the accessibility tree does not expose.
    d.cli('ui', 'wait', 'HELLO 123', '--timeout', '0.3', expected=1)
    drawn = d.cli('ui', 'wait', 'HELLO 123', '--source', 'ocr', '--timeout', '5')
    assert drawn['found'] and drawn['source'] == 'ocr' and 'HELLO 123' in drawn['element']['label'], drawn
    assert abs(drawn['element']['y'] - 691) < 15, drawn
    fallback = d.cli('ui', 'wait', 'HELLO 123', '--source', 'any', '--timeout', '5')
    assert fallback['found'] and fallback['source'] == 'ocr', fallback
    tree = d.cli('ui', 'wait', 'Increment', '--source', 'any', '--timeout', '5')
    assert tree['found'] and tree['source'] == 'ax' and tree['element']['identifier'] == 'counter.increment', tree

    d.cli('url', 'open', 'icli-test://toggle')
    appeared = d.cli('ui', 'wait', 'Ready element', '--source', 'ocr', '--timeout', '5')
    assert appeared['found'] and appeared['source'] == 'ocr' and d.state()['delayed_visible'], appeared
    d.cli('url', 'open', 'icli-test://toggle')
    gone = d.cli('ui', 'wait-gone', 'Ready element', '--source', 'ocr', '--timeout', '5')
    assert gone['disappeared'] and not d.state()['delayed_visible'], gone
    d.cli('ui', 'wait', 'Never appears', '--source', 'ocr', '--timeout', '0.5', expected=1)
    for arguments in [['--identifier', 'counter.increment'], ['Increment', '--role', 'button']]:
        refused = d.cli('ui', 'wait', *arguments, '--source', 'ocr', '--timeout', '0.5', expected=1)
        assert 'OCR matches text only' in refused['message'], refused
    d.cli('ui', 'tap', 'Increment', '--source', 'screen', expected=1)

    # The button's title found by OCR is tapped where it is drawn.
    tapped = d.cli('ui', 'tap', 'Increment', '--source', 'ocr', '--match', 'exact')
    assert tapped['tapped'] and tapped['source'] == 'ocr', tapped
    wait_state(d, lambda state: state['counter'] == 1)
    any_tap = d.cli('ui', 'tap', 'HELLO 123', '--source', 'any')
    assert any_tap['tapped'] and any_tap['source'] == 'ocr', any_tap
    assert d.state()['counter'] == 1, 'tapping the drawn text changed the counter'


def testhost_pids(d):
    return sorted(a['pid'] for a in d.cli('app', 'running')['apps'] if a['bundle_id'] == BUNDLE)


@case('verified_launch_and_relaunch', 'apps', ['app launch', 'app relaunch', 'log crashes'])
def verified_launch(d):
    d.cli('app', 'kill', BUNDLE, '--force')
    launched = d.cli('app', 'launch', BUNDLE, '--wait-foreground')
    assert launched['verified'] and launched['frontmost'] and launched['launched'] == BUNDLE, launched
    assert testhost_pids(d) == [launched['pid']], (launched, testhost_pids(d))
    front = d.cli('app', 'frontmost')
    assert front['bundle_id'] == BUNDLE and front['verified'], front
    again = d.cli('app', 'launch', BUNDLE, '--wait-foreground')
    assert again['pid'] == launched['pid'], 'launching a running app started another process'

    # TestHost writes a fresh state in viewDidLoad: a counter back at 0 shows a new process.
    d.cli('url', 'open', 'icli-test://reset')
    d.cli('ui', 'tap', '--identifier', 'counter.increment')
    wait_state(d, lambda state: state['counter'] == 1)
    before = time.time()
    relaunched = d.cli('app', 'relaunch', BUNDLE)
    assert relaunched['old_pids'] == [launched['pid']] and relaunched['pid'] != launched['pid'], relaunched
    assert relaunched['verified'] and relaunched['frontmost'], relaunched
    assert testhost_pids(d) == [relaunched['pid']], (relaunched, testhost_pids(d))
    assert d.cli('app', 'frontmost')['bundle_id'] == BUNDLE
    wait_state(d, lambda state: state['counter'] == 0)
    assert re.fullmatch(r'.*T.*\.\d{3}Z', relaunched['launched_at']), relaunched['launched_at']
    launched_at = datetime.fromisoformat(relaunched['launched_at'].replace('Z', '+00:00')).timestamp()
    assert abs(launched_at - before) < 30, (relaunched['launched_at'], before)
    assert d.cli('log', 'crashes', '--bundle-id', BUNDLE, '--since', relaunched['launched_at'])['count'] == 0

    # Relaunching a stopped app reports no old process.
    d.cli('app', 'kill', BUNDLE, '--force')
    cold = d.cli('app', 'relaunch', BUNDLE)
    assert cold['old_pids'] == [] and testhost_pids(d) == [cold['pid']], cold
    for arguments in [['launch', 'icli.nonexistent.app', '--wait-foreground'], ['relaunch', 'icli.nonexistent.app'],
                      ['launch', BUNDLE, '--wait-foreground', '--timeout', '61']]:
        d.cli('app', *arguments, expected=1)
    # An invalid timeout is refused without stopping the running app.
    for timeout in ['-1', '61']:
        d.cli('app', 'relaunch', BUNDLE, '--timeout=' + timeout, expected=1)
        assert testhost_pids(d) == [cold['pid']], f'relaunch --timeout {timeout} was refused but stopped TestHost'
    d.fixture()


@case('crash_cutoff', 'logs', ['log crashes'])
def crash_cutoff(d):
    everything = d.cli('log', 'crashes')['crashes']
    if len(everything) < 2:
        d.fixture()
        d.cli('url', 'open', 'icli-test://crash', expected=None)
        time.sleep(5)
        everything = d.cli('log', 'crashes')['crashes']
    assert len(everything) >= 2, 'need at least two crash reports to test a cutoff'
    # The oracle is each report's modification time as stat reports it.
    stamps = {}
    listing = d.run('stat -c "%.3Y %n" ' + ' '.join(shlex.quote(d.sh(path)) for path in everything), timeout=60)
    for line in listing.stdout.splitlines():
        stamp, path = line.split(' ', 1)
        stamps[path] = float(stamp)
    present = [path for path in everything if d.sh(path) in stamps]
    assert len(present) >= 2, listing.stderr
    times = sorted(stamps[d.sh(path)] for path in present)
    # A cutoff half way between two distinct report times, as epoch seconds and as ISO-8601.
    gaps = [(times[i + 1] - times[i], i) for i in range(len(times) - 1) if times[i + 1] - times[i] > 0.01]
    assert gaps, 'every crash report has the same modification time'
    _, i = max(gaps, key=lambda gap: (gap[0] > 2, -abs(gap[1] - len(times) // 2)))
    cutoff = (times[i] + times[i + 1]) / 2
    expected = {path for path in present if stamps[d.sh(path)] >= cutoff}
    iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    for since in [f'{cutoff:.3f}', iso]:
        found = d.cli('log', 'crashes', '--since', since)
        assert set(found['crashes']) & set(present) == expected and found['count'] == len(found['crashes']), (since, len(expected), found['count'])
    assert set(d.cli('log', 'crashes', '--since', '0')['crashes']) >= set(present)
    assert d.cli('log', 'crashes', '--since', str(int(time.time()) + 86400))['count'] == 0
    assert d.cli('log', 'crashes', '--since', '2099-01-01T00:00:00Z')['count'] == 0
    # Ages: each window contains the shorter one, all within everything.
    windows = [set(d.cli('log', 'crashes', '--since', age)['crashes']) for age in ['30s', '5m', '2h', '100000h']]
    assert all(a <= b for a, b in zip(windows, windows[1:])) and windows[-1] >= set(present), [len(w) for w in windows]
    now = float(d.run(['date', '+%s.%N']).stdout)
    in_two_hours = {path for path in present if stamps[d.sh(path)] >= now - 7200 + 5}
    assert in_two_hours <= windows[2], 'a report from the last two hours is missing from --since 2h'
    for since in ['abc', '5x', '5d', '-5m', 'nan', '2024-13-01T00:00:00Z']:
        rejected = d.cli('log', 'crashes', '--since=' + since, expected=1)
        assert rejected['message'].startswith('since must be'), (since, rejected)


def cfprefsd_pids(d):
    return sorted(p['pid'] for p in d.cli('proc', 'list', '--filter', 'cfprefsd')['processes'] if p['name'] == 'cfprefsd')


@case('app_container_preferences', 'system', ['prefs read', 'prefs write', 'prefs delete'])
def app_container_preferences(d):
    # An App Store-shaped app with a data container. The ad-hoc container
    # fixture does not launch from 'app install --container' on every device;
    # installed through TrollStore it does (ICLI_PREFS_APP picks another app).
    app = d.env.get('ICLI_PREFS_APP', 'dev.owngoal.icli.ContainerFixture')
    reports_preferences = app == 'dev.owngoal.icli.ContainerFixture'
    info = d.cli('app', 'info', app, expected=None)
    assert info.get('data_path'), f'{app} is not installed with a data container: install .build/install-fixtures/icli-container-fixture.ipa with icli app install --container'
    plist = info['data_path'] + '/Library/Preferences/' + app + '.plist'
    token = uuid.uuid4().hex[:8]
    key, number = 'icli-acceptance-' + token, 'icli-acceptance-int-' + token

    def running():
        return sorted(a['pid'] for a in d.cli('app', 'running')['apps'] if a['bundle_id'] == app)

    def on_disk():
        result = d.run(['base64', d.sh(plist)], sudo=True)
        return plistlib.loads(base64.b64decode(result.stdout)) if result.returncode == 0 and result.stdout.strip() else {}

    def owner(path):
        return d.run(['stat', '-c', '%u:%g', d.sh(path)], sudo=True).stdout.strip()

    def launch_and_read_seen():
        # The fixture writes the matching keys it reads from NSUserDefaults when it launches.
        seen_path = d.sh(info['data_path'] + '/Library/Caches/icli-prefs-seen.json')
        d.run(['rm', '-f', seen_path], sudo=True)
        launched = d.cli('app', 'launch', app, '--wait-foreground')['pid']
        deadline = time.monotonic() + 10
        while True:
            result = d.run(['cat', seen_path], sudo=True)
            if result.returncode == 0 and result.stdout.strip():
                return launched, json.loads(result.stdout)
            assert time.monotonic() < deadline, f'{app} did not report its preferences; it is not the current container fixture'
            time.sleep(0.2)

    def settled(check, what):
        # cfprefsd writes the file a few seconds after it takes the change.
        deadline = time.monotonic() + 20
        while not check(values := on_disk()):
            assert time.monotonic() < deadline, f'cfprefsd did not write {what} to the file: {values}'
            time.sleep(0.5)
        return values

    container_owner = owner(info['data_path'])
    assert container_owner, 'cannot stat the data container'
    original = on_disk()
    daemons = cfprefsd_pids(d)
    try:
        pid = d.cli('app', 'launch', app, '--wait-foreground')['pid']
        refused = d.cli('prefs', 'write', '--app', app, key, 'value', expected=1)
        assert refused['error'] == 'force_required', refused
        assert running() == [pid], 'a refused write stopped the app'
        assert key not in on_disk(), 'a refused write changed the file'

        written = d.cli('prefs', 'write', '--app', app, key, 'text 中文', '--force')
        assert written['stopped_app'] and written['value'] == 'text 中文' and written['type'] == 'string', written
        assert written['path'] == plist and written['exists'], written
        assert running() == [], 'the app is still running after a forced write'
        stored = settled(lambda values: values.get(key) == 'text 中文', key)
        assert {k: v for k, v in stored.items() if k != key} == original, 'other keys changed'
        assert owner(plist) == container_owner, (owner(plist), container_owner)
        assert d.run(['stat', '-c', '%a', d.sh(plist)], sudo=True).stdout.strip() == '600'

        # The app is stopped now, so no --force is needed.
        typed = d.cli('prefs', 'write', '--app', app, number, '42', '--type', 'int')
        assert not typed['stopped_app'] and typed['value'] == 42 and typed['type'] == 'int', typed
        one = d.cli('prefs', 'read', '--app', app, key)
        assert one['exists'] and one['value'] == 'text 中文' and one['app'] == app, one
        listed = d.cli('prefs', 'read', '--app', app)
        assert listed['values'][number] == {'value': 42, 'type': 'int'} and listed['count'] == len(listed['values']), listed
        assert not d.cli('prefs', 'read', '--app', app, 'icli-missing-' + token)['exists']

        # The app itself sees the edited values through cfprefsd, and a delete
        # while it runs is refused. Another app has no way to report them.
        if reports_preferences:
            pid, seen = launch_and_read_seen()
            assert seen.get(key) == 'text 中文' and seen.get(number) == 42, seen
        else:
            d.observations.append(f'{app} does not report its preferences, so only the file was checked.')
            pid = d.cli('app', 'launch', app, '--wait-foreground')['pid']
        assert d.cli('prefs', 'delete', '--app', app, key, expected=1)['error'] == 'force_required'
        assert running() == [pid] and key in settled(lambda values: key in values, key)
        removed = d.cli('prefs', 'delete', '--app', app, key, '--force')
        assert removed['removed'] and removed['stopped_app'] and not removed['exists'], removed
        assert d.cli('prefs', 'delete', '--app', app, number)['removed']
        assert not d.cli('prefs', 'delete', '--app', app, number)['removed']
        settled(lambda values: values == original, 'the original keys')
        assert owner(plist) == container_owner, (owner(plist), container_owner)
        if reports_preferences:
            _, seen = launch_and_read_seen()
            assert key not in seen and number not in seen, seen

        for arguments in [['write', '--app', app, key, 'x', '--notify', 'icli.test'], ['delete', '--app', app, key, '--notify', 'icli.test'],
                          ['read', '--app', app, 'one', 'two'], ['write', '--app', app, key], ['write', '--app', 'icli.nonexistent.app', key, 'x'],
                          ['write', '--app', app, key, '12x', '--type', 'int']]:
            d.cli('prefs', *arguments, expected=1)
        assert key not in on_disk()
        # Restarting cfprefsd would drop SpringBoard's preference observers.
        assert cfprefsd_pids(d) == daemons, 'cfprefsd was restarted'
    finally:
        d.cli('prefs', 'delete', '--app', app, key, '--force', expected=None)
        d.cli('prefs', 'delete', '--app', app, number, '--force', expected=None)
    d.fixture()


def unsigned_code(binary):
    """A thin arm64 Mach-O without its code signature and RootHide's section marker."""
    magic, _, _, _, count, _, _, _ = struct.unpack('<8I', binary[:32])
    assert magic == 0xfeedfacf, 'not a thin 64-bit Mach-O'
    data, offset, end = bytearray(binary), 32, len(binary)
    for _ in range(count):
        command, size = struct.unpack('<2I', binary[offset:offset + 8])
        if command == 0x19:  # LC_SEGMENT_64: blank each section's segname padding.
            sections = struct.unpack('<I', binary[offset + 64:offset + 68])[0]
            for index in range(sections):
                header = offset + 72 + index * 80
                name = binary[header + 16:header + 32].split(b'\0', 1)[0]
                data[header + 16 + len(name):header + 32] = bytes(16 - len(name))
        elif command == 0x1d:  # LC_CODE_SIGNATURE
            end = struct.unpack('<I', binary[offset + 8:offset + 12])[0]
        offset += size
    return bytes(data[:end])


@case('session', 'runtime', ['session'])
def session(d):
    d.fixture()
    lines = [json.dumps({'id': 'front', 'argv': ['app', 'frontmost'], 'expect': {'bundle_id': BUNDLE}}),
             json.dumps(['url', 'open', 'icli-test://blur']),
             'not json',
             json.dumps({'id': 7, 'argv': ['ui', 'tap', 'no-such-element']}),
             json.dumps(['batch']),
             '',
             json.dumps({'id': 'tap', 'argv': ['ui', 'tap', '--identifier', 'counter.increment', '--expect', 'Count: 1']}),
             json.dumps({'argv': ['app', 'frontmost'], 'expect': {'bundle_id': 'icli.wrong'}})]
    result = d.run([d.binary, 'session'], input='\n'.join(lines) + '\n')
    result.icli_trace['cli_arguments'] = ['session']
    assert result.returncode == 0, result.stdout + result.stderr
    ready, *replies = [json.loads(line) for line in result.stdout.splitlines()]
    assert ready['ready'] and ready['pid'] > 0 and ready['version'], ready
    # One line back per non-empty line in, numbered in order; an empty line is skipped.
    assert [r['index'] for r in replies] == list(range(7)), replies
    front, blur, garbage, missing, nested, tap, wrong = replies
    assert front['id'] == 'front' and front['ok'] and front['exit_code'] == 0 and front['result']['bundle_id'] == BUNDLE, front
    assert isinstance(front['elapsed_ms'], int) and front['elapsed_ms'] >= 0, front
    assert blur['ok'] and 'id' not in blur, blur
    assert not garbage['ok'] and garbage['exit_code'] == 64 and 'must be JSON' in garbage['message'], garbage
    # A failed step does not end the session; the next line still runs.
    assert missing['id'] == 7 and not missing['ok'] and missing['exit_code'] == 1, missing
    assert missing['result']['message'] == 'element not found', missing
    assert not nested['ok'] and 'cannot run inside a batch or session' in nested['message'], nested
    assert tap['id'] == 'tap' and tap['ok'] and tap['result']['expect']['found'], tap
    assert not wrong['ok'] and wrong['expect_failed'] == ['bundle_id'], wrong
    # TestHost saves its state before its label reads Count: 1, so no wait is needed.
    assert d.state()['counter'] == 1
    assert d.last_url() == 'icli-test://blur'
    # A stop signal ends a session that is waiting for input, with status 0.
    token = shlex.join(['env', 'ICLI_LEASE=' + d.lease]) + ' ' if d.lease else ''
    stopped = d.run(f"{{ echo '[\"app\",\"frontmost\"]'; sleep 3; }} | {token}{d.binary} session & p=$!; "
                    "sleep 1.5; kill -TERM $p; wait $p; echo status $?")
    lines = stopped.stdout.splitlines()
    assert lines[-1] == 'status 0', stopped.stdout + stopped.stderr
    replies = [json.loads(line) for line in lines[:-1]]
    assert replies[0]['ready'] and replies[1]['ok'] and replies[1]['result']['bundle_id'] == BUNDLE and len(replies) == 2, replies
    steps = [r['elapsed_ms'] for r in (front, blur, missing, tap)]
    d.observations.append(f'Session step times: {steps} ms, with no process start or SSH login per step.')


@case('device_status', 'runtime', ['status'])
def device_status(d):
    d.fixture()
    status = d.cli('status')
    assert status['locked'] is False and status['screen_off'] is False, status
    assert status['frontmost']['bundle_id'] == BUNDLE, status
    springboard = [p['pid'] for p in d.cli('proc', 'list', '--filter', 'SpringBoard')['processes'] if p['name'] == 'SpringBoard']
    assert springboard == [status['springboard_pid']], (springboard, status)
    info = d.cli('device', 'info')
    assert abs(status['boot_time'] - info['boot_time']) < 5, (status['boot_time'], info['boot_time'])
    assert status['appearance'] == d.cli('device', 'appearance', 'get')['appearance'], status
    assert status['orientation'] == d.cli('screen', 'info')['orientation'], status
    assert status['keyboard_shown'] is False and status['system_overlay'] is False and status['prompt'] is None, status
    # The keyboard, then an owner-only prompt, as TestHost shows them.
    d.cli('url', 'open', 'icli-test://focus')
    d.wait_state('keyboard_visible', True)
    deadline = time.monotonic() + 4
    while not (status := d.cli('status'))['keyboard_shown']:
        assert time.monotonic() < deadline, status
        time.sleep(0.2)
    d.fixture('alert-passcode')
    deadline = time.monotonic() + 4
    while (status := d.cli('status'))['prompt'] != 'passcode':
        assert time.monotonic() < deadline, status
        time.sleep(0.2)
    d.fixture()
    assert d.cli('status')['prompt'] is None


@case('lease', 'runtime', ['lease acquire', 'lease release', 'lease status', 'lease indicator'])
def lease(d):
    def plain(*arguments, expected=0):
        """A command from another agent: no lease token."""
        return d.cli_env({}, *arguments, expected=expected, lease=False)

    def holding(token, *arguments, expected=0):
        return d.cli_env({'ICLI_LEASE': token}, *arguments, expected=expected)

    if d.lease:
        mine = d.cli('lease', 'status')
        assert mine['held'] and mine['mine'], mine
        assert plain('app', 'frontmost')['bundle_id']
        assert plain('device', 'info')['memory_bytes'] > 0
        refused = plain('button', 'home', expected=75)
        assert refused['error'] == 'leased' and refused['owner'] == mine['owner'], refused
        renewed = d.cli('lease', 'acquire', '--owner', mine['owner'], '--ttl', str(mine['idle_seconds']))
        assert renewed['token'] == d.lease and renewed['owner'] == mine['owner'], renewed
        assert d.cli('lease', 'status')['mine']
        indicator = d.cli('lease', 'indicator')
        assert indicator['indicator'] in ['on', 'off'], indicator
        d.observations.append('The run holds its own lease; background access and guarded refusal without the token were checked.')
        return
    current = plain('lease', 'status')
    assert not current['held'], f'another runner holds the device: {current}'
    try:
        held = plain('lease', 'acquire', '--owner', 'acceptance-case', '--ttl', '60')
        token = held['token']
        assert held['held'] and held['owner'] == 'acceptance-case' and 55 <= held['seconds_left'] <= 60, held
        # Without the token, interaction commands are refused with 75 and the holder's name, and leave no failure artifacts.
        refused = d.cli_env({'ICLI_FAILURE_ARTIFACTS': '/var/tmp/icli-acceptance/lease-artifacts'}, 'button', 'home',
                            expected=75, lease=False)
        assert refused['error'] == 'leased' and refused['owner'] == 'acceptance-case' and 'ICLI_LEASE' in refused['message'], refused
        assert 'artifacts' not in refused and d.run(['test', '-e', d.sh('/var/tmp/icli-acceptance/lease-artifacts')]).returncode == 1
        if d.can_drop_privileges:
            assert d.run(['env', d.binary, 'button', 'home'], unprivileged=True).returncode == 75, 'mobile ran a command under the lease'
        assert holding(token, 'app', 'frontmost')['bundle_id']
        # status and lease commands run for anyone.
        assert plain('status')['springboard_pid']
        assert plain('lease', 'status')['mine'] is False and holding(token, 'lease', 'status')['mine'] is True
        assert plain('lease', 'acquire', '--owner', 'other', expected=75)['error'] == 'leased'
        assert plain('lease', 'release', expected=75)['error'] == 'leased'
        # Acquiring again with the token renews it and keeps the token.
        renewed = holding(token, 'lease', 'acquire', '--owner', 'acceptance-case', '--ttl', '120')
        assert renewed['token'] == token and renewed['seconds_left'] > 60, renewed
        # --force takes it over, and the old token stops working.
        taken = plain('lease', 'acquire', '--owner', 'taker', '--ttl', '60', '--force')
        assert taken['token'] != token and taken['owner'] == 'taker', taken
        assert holding(token, 'button', 'home', expected=75)['owner'] == 'taker'
        released = holding(taken['token'], 'lease', 'release')
        assert released['released'] and released['owner'] == 'taker', released
        assert not plain('lease', 'status')['held'] and plain('app', 'frontmost')['bundle_id']
        assert plain('lease', 'release') == {'released': False, 'held': False}
        # Explicit holder renewal keeps the lease alive past its idle time;
        # it lapses only once nothing has used it for that long.
        short = plain('lease', 'acquire', '--owner', 'short', '--ttl', '3')
        for _ in range(3):
            time.sleep(1.5)
            assert holding(short['token'], 'lease', 'acquire', '--owner', 'short', '--ttl', '3')['token'] == short['token']
        alive = plain('lease', 'status')
        assert alive['held'] and alive['owner'] == 'short' and alive['last_used_at'] > short['acquired_at'], alive
        time.sleep(3.5)
        assert not plain('lease', 'status')['held'] and plain('app', 'frontmost')['bundle_id']
        # An expired lease refuses nothing.
        plain('lease', 'acquire', '--owner', 'short', '--ttl', '1')
        time.sleep(1.5)
        assert not plain('lease', 'status')['held'] and plain('app', 'frontmost')['bundle_id']
        for ttl in ['0', '86401', 'nan']:
            plain('lease', 'acquire', '--owner', 'x', '--ttl', ttl, expected=None)
            assert d.trace[-1]['exit'] in (1, 64), d.trace[-1]
        assert not plain('lease', 'status')['held']
    finally:
        d.cli_env({}, 'lease', 'release', '--force', expected=None, lease=False)
        d.run(['rm', '-rf', d.sh('/var/tmp/icli-acceptance/lease-artifacts')])


@case('failure_artifacts', 'runtime', ['ui tap', 'batch'])
def failure_artifacts(d):
    root = '/var/tmp/icli-acceptance/artifacts'
    d.run(['rm', '-rf', d.sh(root)], sudo=True)
    d.fixture()
    try:
        failed = d.cli_env({'ICLI_FAILURE_ARTIFACTS': root}, 'ui', 'tap', 'no-such-element', expected=1)
        folder = failed['artifacts']
        assert failed['message'] == 'element not found' and folder.startswith(root + '/') and folder.endswith('-ui-tap-no-such-element'), failed
        error = json.loads(d.run(['cat', d.sh(folder + '/error.json')]).stdout)
        assert error['argv'] == ['ui', 'tap', 'no-such-element'] and error['error']['message'] == 'element not found', error
        assert error['frontmost']['bundle_id'] == BUNDLE and error['locked'] is False, error
        picture = base64.b64decode(d.run(['base64', d.sh(folder + '/screen.jpg')]).stdout)
        screen = d.cli('screen', 'info')
        assert jpeg_size(picture) == (screen['width'], screen['height']), (jpeg_size(picture), screen)
        tree = json.loads(d.run(['cat', d.sh(folder + '/tree.json')]).stdout)
        assert any(e.get('identifier') == 'counter.increment' for e in tree['elements']), tree.get('count')
        # A command that succeeds leaves nothing; a batch step's artifacts carry the step's own words.
        d.cli_env({'ICLI_FAILURE_ARTIFACTS': root}, 'ui', 'tap', '--identifier', 'counter.increment')
        steps = json.dumps([['app', 'frontmost'], ['ui', 'tap', 'missing-two']])
        batch = d.cli_env({'ICLI_FAILURE_ARTIFACTS': root}, 'batch', input=steps, expected=1)
        step = batch['steps'][1]['result']
        assert step['artifacts'].endswith('-ui-tap-missing-two'), step
        assert 'artifacts' not in batch['steps'][0]['result'], batch
        listed = sorted(d.run(['ls', d.sh(root)]).stdout.split())
        assert [f'{root}/{name}' for name in listed] == sorted([folder, step['artifacts']]), listed
        # Without the variable, nothing is written.
        assert 'artifacts' not in d.cli('ui', 'tap', 'no-such-element', expected=1)
        assert len(d.run(['ls', d.sh(root)]).stdout.split()) == 2
    finally:
        d.run(['rm', '-rf', d.sh(root)], sudo=True)


@case('ui_tap_expect', 'ax', ['ui tap', 'screen tap', 'ui fill'])
def ui_tap_expect(d):
    d.fixture()
    tapped = d.cli('ui', 'tap', '--identifier', 'counter.increment', '--expect', 'Count: 1')
    assert tapped['expect']['found'] and 'Count: 1' in tapped['expect']['element']['label'], tapped
    assert tapped['expect']['trigger'] == 'frames', tapped
    # TestHost saves its state before it shows the new count, so this needs no sleep.
    assert d.state()['counter'] == 1
    # A wait that fails still says the action ran.
    late = d.cli('ui', 'tap', '--identifier', 'counter.increment', '--expect', 'Count: 99', '--expect-timeout', '0.5', expected=1)
    assert late['error'] == 'expect_failed' and late['action']['element']['identifier'] == 'counter.increment', late
    assert 'did not appear within 0.5 s' in late['message'], late
    d.wait_state('counter', 2)
    gone = d.cli('screen', 'tap', '100', '245', '--expect-gone', 'Count: 2')
    assert gone['expect']['disappeared'], gone
    assert d.state()['counter'] == 3
    # TestHost's title label: a tap there changes nothing.
    stays = d.cli('screen', 'tap', '300', '85', '--expect-gone', 'Increment', '--expect-timeout', '0.3', expected=1)
    assert stays['error'] == 'expect_failed' and 'was still on screen after 0.3 s' in stays['message'], stays
    filled = d.cli('ui', 'fill', '--identifier', 'input.text', '--value', 'expect me', '--expect', 'expect me')
    assert filled['expect']['found'], filled
    d.wait_state('text', 'expect me')
    # Usage errors: both waits at once, and a timeout out of range.
    for extra in [['--expect', 'a', '--expect-gone', 'b'], ['--expect', 'a', '--expect-timeout', '61']]:
        refused = d.run([d.binary, 'ui', 'tap', 'Increment'] + extra)
        refused.icli_trace['cli_arguments'] = ['ui', 'tap', 'Increment'] + extra
        assert refused.returncode == 64 and '--expect' in refused.stderr, (refused.returncode, refused.stderr)
    assert d.state()['counter'] == 3, 'a refused tap ran'


@case('screen_ocr_region_fast', 'screen', ['screen ocr'])
def screen_ocr_region_fast(d):
    d.fixture()
    screen = d.cli('screen', 'info')
    if screen['height'] < 750:
        d.observations.append("The screen is shorter than TestHost's OCR sample (y 670-750); region and fast OCR were not checked.")
        return
    full = d.cli('screen', 'ocr')
    if 'error' in full:
        d.observations.append('Vision OCR is unavailable here; region and fast OCR were not checked.')
        return
    times = {'full': d.trace[-1]['seconds']}
    hello = next(b for b in full['blocks'] if b['text'] == 'HELLO 123')
    # Only the HELLO 123 line of the sample, in screen coordinates.
    region = d.cli('screen', 'ocr', '--region', f"0,670,{screen['width']},38")
    times['region'] = d.trace[-1]['seconds']
    assert [b['text'] for b in region['blocks']] == ['HELLO 123'], region
    near = region['blocks'][0]
    assert abs(near['x'] - hello['x']) < 4 and abs(near['y'] - hello['y']) < 4, (near, hello)
    fast = d.cli('screen', 'ocr', '--fast', '--lang', 'en-US')
    times['fast'] = d.trace[-1]['seconds']
    assert fast['level'] == 'fast' and any(b['text'] == 'HELLO 123' and abs(b['y'] - hello['y']) < 8 for b in fast['blocks']), fast
    both = d.cli('screen', 'ocr', '--fast', '--lang', 'en-US', '--region', f"0,670,{screen['width']},38")
    times['fast_region'] = d.trace[-1]['seconds']
    assert [b['text'] for b in both['blocks']] == ['HELLO 123'], both
    for bad in ['0,0,0,10', '1,2,3', 'a,b,c,d', f"0,{screen['height'] + 10},50,50"]:
        assert d.cli('screen', 'ocr', '--region', bad, expected=1)['error'], bad
    d.observations.append(f'OCR round trips in seconds, SSH included: {times}.')


AV_STATUS = {'not_determined': 0, 'denied': 2, 'granted': 3}
LOCATION_STATUS = {'not_determined': 0, 'denied': 2, 'always': 3, 'while_using': 4}


@case('app_permissions', 'apps', ['app permission get', 'app permission grant', 'app permission deny', 'app permission reset', 'ui alert'])
def app_permissions(d):
    def seen(**expected):
        # TestHost reads its own authorization status when it saves.
        deadline = time.monotonic() + 4
        while True:
            d.fixture('refresh')
            state = d.state()
            if all(state.get(key) == value for key, value in expected.items()):
                return
            assert time.monotonic() < deadline, {key: state.get(key) for key in expected}
            time.sleep(0.2)

    d.fixture()
    original = d.cli('app', 'permission', 'get', BUNDLE)['permissions']
    try:
        granted = d.cli('app', 'permission', 'grant', BUNDLE, 'camera', 'microphone')
        assert granted['permissions']['camera'] == granted['permissions']['microphone'] == 'granted', granted
        assert granted['changed'] == ['camera', 'microphone'] and granted['action'] == 'grant', granted
        # iOS stops an app whose permissions change, as Settings does.
        deadline = time.monotonic() + 3
        while any(a['bundle_id'] == BUNDLE for a in d.cli('app', 'running')['apps']):
            assert time.monotonic() < deadline, 'TestHost still runs after a permission change'
            time.sleep(0.2)
        seen(camera_status=3, microphone_status=3)
        # A display name works as well as a bundle ID.
        named = d.cli('app', 'permission', 'get', 'icli TestHost')
        assert named['app'] == BUNDLE and named['permissions']['camera'] == 'granted', named
        assert d.cli('app', 'permission', 'deny', BUNDLE, 'camera')['permissions']['camera'] == 'denied'
        seen(camera_status=2, microphone_status=3)
        for name, value in [('location', 'while_using'), ('location-always', 'always')]:
            assert d.cli('app', 'permission', 'grant', BUNDLE, name)['permissions']['location'] == value
            seen(location_status=LOCATION_STATUS[value])
        assert d.cli('app', 'permission', 'deny', BUNDLE, 'location')['permissions']['location'] == 'denied'
        seen(location_status=2)
        one = d.cli('app', 'permission', 'reset', BUNDLE, 'camera')['permissions']
        assert 'camera' not in one and one['microphone'] == 'granted', one
        seen(camera_status=0, microphone_status=3)
        everything = d.cli('app', 'permission', 'reset', BUNDLE)
        assert not {'camera', 'microphone', 'location'} & set(everything['permissions']) and everything['changed'] == ['all'], everything
        seen(camera_status=0, microphone_status=0, location_status=0)
        # After a reset the app asks again: the real system prompt comes back.
        d.fixture('permission-camera')
        deadline = time.monotonic() + 6
        while 'tapped' not in (answered := d.cli('ui', 'alert', 'dismiss', expected=None)):
            assert answered.get('error') == 'no_alert' and time.monotonic() < deadline, answered
            time.sleep(0.3)
        d.wait_state('permission_granted', False)
        assert d.cli('app', 'permission', 'get', BUNDLE)['permissions']['camera'] == 'denied'
        # Refusals: unknown names and apps, and grant or deny without a name.
        assert 'unknown permission' in d.cli('app', 'permission', 'grant', BUNDLE, 'teleport', expected=1)['message']
        assert 'name the permissions' in d.cli('app', 'permission', 'deny', BUNDLE, 'all', expected=1)['message']
        assert d.run([d.binary, 'app', 'permission', 'grant', BUNDLE]).returncode == 64
        d.cli('app', 'permission', 'get', 'icli.no.such.app', expected=1)
    finally:
        d.cli('app', 'permission', 'reset', BUNDLE, 'camera', 'microphone', 'location', expected=None)
        for name, value in original.items():
            if name == 'location':
                d.cli('app', 'permission', 'grant' if value != 'denied' else 'deny', BUNDLE,
                      'location-always' if value == 'always' else 'location', expected=None)
            elif value in ('granted', 'denied'):
                d.cli('app', 'permission', 'grant' if value == 'granted' else 'deny', BUNDLE, name, expected=None)
        d.fixture()


@case('app_reset', 'apps', ['app reset', 'app permission get'])
def app_reset(d):
    # The TrollStore-installed container fixture, as app_container_preferences uses it.
    app = 'dev.owngoal.icli.ContainerFixture'
    info = d.cli('app', 'info', app, expected=None)
    assert info.get('data_path'), f'{app} is not installed with a data container: install .build/install-fixtures/icli-container-fixture.ipa with icli app install --container'
    data = info['data_path']
    key = 'icli-acceptance-reset-' + uuid.uuid4().hex[:8]

    def exists(path):
        return d.run(['test', '-e', d.sh(data + '/' + path)], sudo=True).returncode == 0

    def owner(path):
        return d.run(['stat', '-c', '%u:%g', d.sh(data + '/' + path)], sudo=True).stdout.strip()

    def running():
        return [a['pid'] for a in d.cli('app', 'running')['apps'] if a['bundle_id'] == app]

    container_owner = owner('')
    daemons = cfprefsd_pids(d)
    metadata = '.com.apple.mobile_container_manager.metadata.plist'
    assert exists(metadata), 'the container has no metadata file'
    assert d.cli('app', 'reset', app, expected=1)['error'] == 'force_required'
    planted = ['Documents/icli-reset-marker', 'Library/Caches/icli-reset-marker', 'tmp/icli-reset-marker']
    d.run(['sh', '-c', ' && '.join(f'echo x > {shlex.quote(d.sh(data + "/" + path))}' for path in planted)], sudo=True)
    assert d.cli('prefs', 'write', '--app', app, key, 'stale', '--force')['value'] == 'stale'
    d.cli('app', 'permission', 'grant', app, 'camera')
    pid = d.cli('app', 'launch', app, '--wait-foreground')['pid']
    assert running() == [pid]
    try:
        reset = d.cli('app', 'reset', app, '--force')
        assert reset['reset'] == app and reset['container'] == data and reset['stopped_app'], reset
        assert reset['removed'] >= len(planted) and reset['permissions_reset'] and 'camera' not in reset['permissions'], reset
        assert reset['preferences_cleared'] >= 1, reset
        assert running() == [], 'the app still runs after the reset'
        assert not any(exists(path) for path in planted), 'a planted file survived'
        assert exists(metadata), 'the reset removed the container metadata'
        assert owner('Library/Caches') == owner('Library/Preferences') == container_owner, 'recreated folders have the wrong owner'
        assert not d.cli('prefs', 'read', '--app', app, key)['exists']
        assert 'camera' not in d.cli('app', 'permission', 'get', app)['permissions']
        # The app starts again as freshly installed: it reads no stale preference.
        seen_path = d.sh(data + '/Library/Caches/icli-prefs-seen.json')
        d.cli('app', 'launch', app, '--wait-foreground')
        deadline = time.monotonic() + 10
        while (result := d.run(['cat', seen_path], sudo=True)).returncode != 0 or not result.stdout.strip():
            assert time.monotonic() < deadline, f'{app} did not report its preferences after the reset'
            time.sleep(0.2)
        assert key not in json.loads(result.stdout), result.stdout
        # --keep-permissions leaves them alone. A permission change stops the
        # app, so it is granted before the launch.
        d.cli('app', 'permission', 'grant', app, 'camera')
        d.cli('app', 'launch', app, '--wait-foreground')
        kept = d.cli('app', 'reset', app, '--force', '--keep-permissions')
        assert kept['permissions_reset'] is False and 'permissions' not in kept and kept['stopped_app'], kept
        assert d.cli('app', 'permission', 'get', app)['permissions']['camera'] == 'granted'
        assert not exists('Library/Caches/icli-prefs-seen.json')
        assert d.cli('app', 'reset', 'icli.no.such.app', '--force', expected=1)['error']
        # Restarting cfprefsd would drop SpringBoard's preference observers.
        assert cfprefsd_pids(d) == daemons, 'cfprefsd was restarted'
        if d.can_drop_privileges:
            d.cli('app', 'launch', app, '--wait-foreground')
            as_mobile = d.cli('app', 'reset', app, '--force', '--keep-permissions', unprivileged=True)
            assert as_mobile['stopped_app'] and running() == [], as_mobile
    finally:
        d.cli('app', 'permission', 'reset', app, expected=None)
        d.cli('app', 'kill', app, '--force', expected=None)


def command_inventory(command, prefix=()):
    children = command.get('subcommands', [])
    if children:
        return [name for child in children for name in command_inventory(child, prefix + (child['commandName'],))]
    return [' '.join(prefix)] if prefix and prefix != ('help',) else []


def observed_commands(cases, inventory):
    observed = set()
    for case in cases:
        for trace in case['trace']:
            arguments = trace.get('cli_arguments', [])
            for command in inventory:
                words = command.split()
                if arguments[:len(words)] == words:
                    observed.add(command)
    return observed

FIXTURE_APPS = [
    # (bundle id, how the suite installs it, local file)
    (BUNDLE, 'deb', 'icli-testhost_1.0_{arch}.deb'),
    ('dev.owngoal.icli.ContainerFixture', 'container', 'install-fixtures/icli-container-fixture.ipa'),
]


def install_fixture_apps(device):
    """Installs the test apps the suite needs and are missing, under the run's lease.

    TestHost's maintainer scripts call icli, which refuses them while a lease is held
    unless they carry its token, so dpkg runs with ICLI_LEASE; without it the package is
    left half-configured. Returns the bundle ids it installed, for removal at the end.
    """
    arch = {'rootless': 'iphoneos-arm64', 'roothide': 'iphoneos-arm64e', 'rootful': 'iphoneos-arm'}[device.layout]
    installed = []
    for bundle, kind, name in FIXTURE_APPS:
        local = ROOT / '.build' / name.format(arch=arch)
        info = device.cli('app', 'info', bundle, expected=None)
        if kind == 'deb':
            status = device.run(['dpkg-query', '-W', '-f=${Status}', 'dev.owngoal.icli.testhost']).stdout.strip()
            if info.get('bundle_id') == bundle and status == 'install ok installed':
                continue
        elif info.get('data_path'):
            continue
        if not local.exists():
            print(f'{bundle} is not installed and {local} is missing: build it on the Mac', flush=True)
            continue
        remote = '/tmp/icli-acceptance-' + local.name
        device.upload(local, remote)
        try:
            if kind == 'deb':
                result = device.run(['env', 'ICLI_LEASE=' + (device.lease or ''), 'dpkg', '-i', device.sh(remote)],
                                    sudo=True, timeout=120)
                assert result.returncode == 0, f'installing {local.name} failed: {result.stdout}{result.stderr}'
            else:
                device.cli('app', 'install', device.sh(remote), '--container', timeout=180)
        finally:
            device.run(['rm', '-f', device.sh(remote)], sudo=True)
        assert device.cli('app', 'info', bundle, expected=None).get('bundle_id') == bundle, f'{bundle} did not register'
        print(f'installed {bundle}', flush=True)
        installed.append(bundle)
    return installed


def remove_fixture_apps(device, bundles):
    """Removes the test apps this run installed, while the lease is still held."""
    apps = device.cli('app', 'list', expected=None).get('apps', [])
    bundles = sorted(set(bundles) | {a['bundle_id'] for a in apps
                                   if a.get('bundle_id', '').startswith('dev.owngoal.icli.')})
    # Removing the app in front leaves SpringBoard showing its emptied window,
    # a black screen that stays until someone presses Home: go home first.
    front = device.cli('app', 'frontmost', expected=None).get('bundle_id')
    if front in bundles:
        device.cli('screen', 'gesture', 'home', expected=None)
        deadline = time.monotonic() + 5
        while device.cli('app', 'frontmost', expected=None).get('bundle_id') != 'com.apple.springboard':
            if time.monotonic() > deadline:
                print(f'{front} is still in front; removing it anyway', flush=True)
                break
            time.sleep(0.1)
    for bundle in bundles:
        try:
            if bundle == BUNDLE:
                result = device.run(['env', 'ICLI_LEASE=' + (device.lease or ''), 'dpkg', '-r', 'dev.owngoal.icli.testhost'],
                                    sudo=True, timeout=120)
                ok = result.returncode == 0
            else:
                ok = device.run([device.binary, 'app', 'uninstall', bundle, '--force'], timeout=120).returncode == 0
            print(('removed ' if ok else 'could not remove ') + bundle, flush=True)
        except subprocess.TimeoutExpired:
            print(f'could not remove {bundle}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--group', choices=['all', 'runtime', 'ax', 'gestures', 'input', 'screen', 'logs', 'apps', 'controls', 'install', 'packages', 'security', 'network', 'system', 'location', 'reboot'], default='all')
    parser.add_argument('--install', action='store_true')
    parser.add_argument('--skip-reboot', action='store_true', help='Leave out the reboot group (the run is then not a full run).')
    parser.add_argument('--case', action='append', dest='cases', help='Run only named cases (repeatable).')
    parser.add_argument('--report', default='.build/acceptance.json')
    parser.add_argument('--layout', choices=['rootless', 'roothide', 'rootful'], default='rootless',
                        help='Bootstrap layout the device is expected to use.')
    parser.add_argument('--lease', action='store_true',
                        help='Hold an icli lease for the run, so other agents\' icli commands are refused until it ends.')
    parser.add_argument('--keep-fixtures', action='store_true',
                        help='Leave the test apps this run installed on the device afterwards.')
    args = parser.parse_args()
    # A stopped run (SIGTERM from a task runner, SIGHUP from a closed terminal)
    # unwinds through the finally below, so it still releases its lease and
    # removes its test apps instead of leaving the device leased.
    for stop in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(stop, lambda number, frame: sys.exit(128 + number))
    (ROOT / '.build').mkdir(exist_ok=True)
    device = Device(args.layout)
    if args.install:
        device.install()
    fingerprint = device.run(['sha256sum', device.binary])
    assert fingerprint.returncode == 0, fingerprint.stderr
    local = (ROOT / '.build/icli').read_bytes()
    local_hash = hashlib.sha256(local).hexdigest()
    device_hash = fingerprint.stdout.split()[0]
    if device_hash != local_hash:
        # RootHide re-signs installed Mach-O files and stamps a marker into a
        # section header, so compare everything else byte for byte.
        assert args.layout == 'roothide', 'device binary differs from local build'
        installed = subprocess.run(device.prefix + ['ssh', '-p', device.port] + device.options +
                                   [device.user + '@' + device.host, shlex.join(['cat', device.binary])],
                                   env=device.env, capture_output=True, timeout=60, check=True).stdout
        assert unsigned_code(installed) == unsigned_code(local), 'device binary differs from local build beyond RootHide signing'
    device.configure()
    # Install cases read these fixtures from the physical /tmp, which a
    # RootHide shell sees as /rootfs/tmp, so stage them for every run.
    fixtures = ['icli-install-fixture.deb', 'icli-install-fixture.ipa', 'icli-container-install-fixture.ipa']
    for name in fixtures:
        fixture = ROOT / '.build/install-fixtures' / name
        if fixture.exists():
            device.upload(fixture, '/tmp/' + name)
    version = device.run([device.binary, '--version'])
    help_output = device.run([device.binary, '--experimental-dump-help'])
    assert help_output.returncode == 0, help_output.stderr
    inventory = command_inventory(json.loads(help_output.stdout)['command'])
    report = {'environment': args.layout, 'root_only': device.root_only,
              'binary_sha256': local_hash, 'installed_binary_sha256': device_hash,
              'runner_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'version': version.stdout.strip(), 'device': device.cli('device', 'info'), 'cases': [], 'lifecycle': []}
    if args.cases:
        unknown = set(args.cases) - {c[0] for c in CASES}
        if unknown:
            parser.error('Unknown cases: ' + ', '.join(sorted(unknown)))
    report['command_inventory'] = inventory
    report['full_run'] = args.group == 'all' and not args.cases and not args.skip_reboot
    report['tested_at'] = datetime.now(timezone.utc).isoformat()
    # The reboot group disconnects the device, so it always runs last.
    ordered = [c for c in CASES if c[1] != 'reboot'] + [c for c in CASES if c[1] == 'reboot']
    selected = [c for c in ordered
                if (args.group == 'all' or args.group == c[1])
                and (not args.cases or c[0] in args.cases)
                and not (args.skip_reboot and c[1] == 'reboot')]
    report['planned_cases'] = [c[0] for c in selected]
    # The device shows the lease owner to whoever holds it.
    owner = 'icli-acceptance'
    if args.lease:
        # Held for the whole run: every command carrying the token keeps it alive.
        waiting_for = None
        while True:
            held = device.cli('lease', 'acquire', '--owner', owner, expected=None)
            if held.get('error') != 'leased':
                break
            if held.get('owner') != waiting_for:
                waiting_for = held.get('owner')
                print('Waiting for device lease: ' + str(waiting_for), flush=True)
            time.sleep(15)
        assert held.get('token') and held['held'] and held['owner'] == owner, held
        device.lease = held['token']
        report['lifecycle'].append({'name': 'run_lease_acquire', 'passed': True, 'trace': [device.trace[-1]]})
    fixture_apps = []
    try:
        fixture_apps = install_fixture_apps(device)
        springboard = device.springboard_pid()
        for name, group, tools, test in selected:
            device.trace = []
            device.observations = []
            start = time.monotonic()
            try:
                test(device)
                result = {'name': name, 'tools': tools, 'passed': True}
            except Exception as error:
                result = {'name': name, 'tools': tools, 'passed': False, 'error': str(error)}
            result['seconds'] = round(time.monotonic()-start, 3)
            result['trace'] = device.trace
            result['observations'] = device.observations
            # Another agent sharing the device can respring it mid-case; such
            # a result says nothing about icli, so the report flags it.
            restarted = springboard
            springboard = device.springboard_pid()
            if restarted and springboard and restarted != springboard and 'sb respring' not in tools and group != 'reboot':
                result['springboard_restarted'] = True
                result['observations'].append(f'SpringBoard restarted during this case (pid {restarted} -> {springboard}).')
                device.trace = []
                if device.user == 'root' and device.cli('status', expected=None).get('locked'):
                    device.run([device.binary, 'unlock'], timeout=30)
            report['cases'].append(result)
            report['completed_run'] = len(report['cases']) == len(report['planned_cases'])
            flag = ' (SpringBoard restarted)' if result.get('springboard_restarted') else ''
            print(('PASS' if result['passed'] else 'FAIL') + ' ' + name + flag + ' ' + result.get('error', ''), flush=True)
            report['untested_commands'] = sorted(set(inventory) - observed_commands(report['cases'] + report['lifecycle'], inventory))
            Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        # file_roundtrip and extended_files write here; it would outlive the run.
        device.trace = []
        if not args.keep_fixtures:
            remove_fixture_apps(device, fixture_apps)
        if device.lease:
            released = device.cli('lease', 'release')
            assert released['released'] and released['owner'] == owner, released
            report['lifecycle'].append({'name': 'run_lease_release', 'passed': True, 'trace': [device.trace[-1]]})
            device.lease = None
        try:
            device.run(['rm', '-rf', device.sh('/var/tmp/icli-acceptance')]
                       + [device.sh('/tmp/' + name) for name in fixtures], sudo=True)
        except subprocess.TimeoutExpired:
            print('could not remove /var/tmp/icli-acceptance and the fixtures from the device', flush=True)
        report['untested_commands'] = sorted(set(inventory) - observed_commands(report['cases'] + report['lifecycle'], inventory))
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2))
    complete = not report['full_run'] or not report['untested_commands']
    return 0 if report['cases'] and complete and all(case['passed'] for case in report['cases']) else 1


if __name__ == '__main__':
    raise SystemExit(main())

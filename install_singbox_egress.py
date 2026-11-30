#!/usr/bin/env python3
"""为已有 ss-remote 出站的 sing-box 节点安装首选菜单和每小时自动切换。"""

import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile


ROOT = Path('/etc/sing-box')
CONFIG = ROOT / 'conf/01_outbounds.json'
SBIN = Path('/usr/local/sbin')
UNITS = Path('/etc/systemd/system')
DEFAULT_PREFIX = 'sing-box-egress'
LEGACY_PREFIX = 'sing-box-tokyo'


def has_installation(prefix):
    name = prefix + '-check'
    return any(path.exists() for path in (
        SBIN / name, SBIN / (prefix + '-select'), UNITS / (name + '.timer'),
        UNITS / (name + '.service'), Path('/var/lib') / name / 'preferred',
    ))


# Reuse an earlier installation's timer, locks and saved preference on upgrade.
PREFIX = LEGACY_PREFIX if has_installation(LEGACY_PREFIX) else DEFAULT_PREFIX
NAME = PREFIX + '-check'
BIN = SBIN / NAME
SELECTOR = SBIN / (PREFIX + '-select')
BACKUPS = Path('/var/backups') / NAME
LOCK = Path('/run') / (NAME + '.install.lock')
RUN_LOCK = Path('/run') / (NAME + '.lock')
PREFERENCE = Path('/var/lib') / NAME / 'preferred'


CHECKER = r'''#!/usr/bin/python3
"""Select a reachable Shadowsocks peer, giving the saved preference priority."""

import fcntl
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path('/etc/sing-box')
CONFIG = ROOT / 'conf/01_outbounds.json'
UNIT = 'sing-box.service'
BACKUPS = Path('/var/backups/sing-box-egress-check')
LOCK = Path('/run/sing-box-egress-check.lock')
PREFERENCE = Path('/var/lib/sing-box-egress-check/preferred')
PEERS = (
    ('DDPS-Tokyo', '2602:fd6f:20:63::a'),
    ('BageVM-Tokyo-Standard', '2602:fd6f:1f:fdf::7cf'),
    ('NoBrand-Tokyo', '2a14:7586:6109:1:be24:11ff:fe4e:7d53'),
    ('BackWaves-Tokyo-Global', '2401:ce20:4:88::f'),
)


def preferred_peer():
    try:
        name = PREFERENCE.read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        return PEERS[0]
    for peer in PEERS:
        if name == peer[0]:
            return peer
    raise ValueError(f'Unknown preferred peer in {PREFERENCE}. Choose a node from the menu.')


def save_preference(peer):
    if peer not in PEERS:
        raise ValueError('Unknown Shadowsocks peer')
    data = (peer[0] + '\n').encode()
    try:
        if PREFERENCE.read_bytes() == data:
            return
    except FileNotFoundError:
        pass
    PREFERENCE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_atomic(PREFERENCE, data, 0o600)


def first_reachable(port, preferred):
    candidates = (preferred, *(peer for peer in PEERS if peer != preferred))
    for name, address in candidates:
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
                sock.settimeout(3)
                sock.connect((address, port))
            return name, address
        except OSError as error:
            print(f'{name} [{address}]:{port} unreachable ({error})', flush=True)
    return None


def write_atomic(path, data, mode, owner=None):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.egress-', delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            if owner is not None:
                os.fchown(tmp.fileno(), *owner)
            os.fchmod(tmp.fileno(), mode)
            os.fsync(tmp.fileno())
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


def patched(original, config, outbound, address):
    # Preserve whitespace and formatting when this peer has a unique server string.
    old = json.dumps(outbound['server']).encode()
    new = json.dumps(address).encode()
    outbound['server'] = address
    candidate, count = re.subn(rb'("server"\s*:\s*)' + re.escape(old),
                               lambda match: match[1] + new, original)
    if count == 1 and json.loads(candidate) == config:
        return candidate
    return (json.dumps(config, ensure_ascii=False, indent=2) + '\n').encode()


def validate(candidate):
    # Check the entire service configuration before publishing the changed fragment.
    with tempfile.TemporaryDirectory(prefix='.egress-check-', dir=ROOT) as scratch:
        stage = Path(scratch)
        for source in CONFIG.parent.iterdir():
            if source.name != CONFIG.name and source.suffix == '.json' and source.is_file():
                (stage / source.name).symlink_to(source)
        (stage / CONFIG.name).write_bytes(candidate)
        subprocess.run([ROOT / 'sing-box', 'check', '-C', stage], cwd=ROOT,
                       check=True, timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def listeners():
    pid = subprocess.check_output(['systemctl', 'show', '-p', 'MainPID', '--value', UNIT],
                                  text=True, timeout=5).strip()
    result = {}
    for line in subprocess.check_output(['ss', '-Hlntpe'], text=True, timeout=5).splitlines():
        inode = re.search(r'\bino:(\d+)', line)
        if f'pid={pid},' in line and inode:
            result[line.split()[3]] = inode[1]
    return result


def activate(action, before):
    subprocess.run(['systemctl', action, UNIT], check=True, timeout=25)
    # ExecReload sends SIGHUP asynchronously. Confirm the new instance opened its listeners.
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        now = listeners()
        if before.keys() <= now.keys() and any(now[key] != inode for key, inode in before.items()):
            return
        time.sleep(0.25)
    raise RuntimeError('sing-box listener did not reopen after ' + action)


def load_outbound():
    original = CONFIG.read_bytes()
    config = json.loads(original)
    matches = [o for o in config['outbounds'] if o.get('tag') == 'ss-remote']
    if len(matches) != 1 or matches[0].get('type') != 'shadowsocks':
        raise ValueError('expected one Shadowsocks outbound tagged ss-remote')
    return original, config, matches[0]


def check():
    preferred = preferred_peer()
    original, config, outbound = load_outbound()
    current, port = outbound['server'], outbound['server_port']
    peer = first_reachable(port, preferred)
    if peer is None:
        print(f'All four peers unreachable. Preferred {preferred[0]}. Keeping ss-remote [{current}]:{port}.')
        return 1
    name, address = peer
    role = 'preferred' if peer == preferred else f'fallback for {preferred[0]}'
    if ipaddress.IPv6Address(address) == ipaddress.IPv6Address(current):
        print(f'OK {name} [{address}]:{port} ({role}). No change.')
        return 0

    candidate = patched(original, config, outbound, address)
    validate(candidate)
    before = listeners()
    if not before:
        raise RuntimeError('sing-box has no active TCP listener. Keeping current configuration.')
    meta = CONFIG.stat()
    mode, owner = stat.S_IMODE(meta.st_mode), (meta.st_uid, meta.st_gid)
    BACKUPS.mkdir(mode=0o700, exist_ok=True)
    if CONFIG.read_bytes() != original:
        raise RuntimeError('configuration was modified during check. Run the check again.')
    write_atomic(BACKUPS / '01_outbounds.previous.json', original, 0o600)
    write_atomic(CONFIG, candidate, mode, owner)
    try:
        activate('reload', before)
    except Exception as error:
        if CONFIG.read_bytes() != candidate:
            raise RuntimeError('configuration changed during reload. Inspect it before retrying.') from error
        write_atomic(CONFIG, original, mode, owner)
        activate('restart', before)
        raise RuntimeError('reload failed. Restored previous configuration and service.') from error
    print(f'Switched ss-remote [{current}] -> {name} [{address}]:{port} ({role}). Reload verified.')
    return 0


def main():
    os.umask(0o077)
    with LOCK.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('Another check is in progress.')
            return 0
        return check()


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f'sing-box-egress-check: {error}')
'''.replace('sing-box-egress-', PREFIX + '-')
MENU = r'''#!/usr/bin/python3
"""Set this relay's persistent first choice for the Shadowsocks outbound."""

import fcntl
import ipaddress
import os
from pathlib import Path
import signal
import subprocess
import sys
import types


CHECKER = Path('/usr/local/sbin/sing-box-egress-check')
TIMER = 'sing-box-egress-check.timer'


def load_checker():
    # Keep the same peer list, config validation, backup and rollback as the hourly job.
    core = types.ModuleType('egress_checker')
    exec(compile(CHECKER.read_bytes(), str(CHECKER), 'exec'), core.__dict__)
    return core


def current_outbound(core):
    _, _, outbound = core.load_outbound()
    return ipaddress.IPv6Address(outbound['server']), outbound['server_port']


def timer_active():
    return subprocess.run(['systemctl', 'is-active', '--quiet', TIMER], timeout=10).returncode == 0


def menu(core):
    with core.LOCK.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        current, port = current_outbound(core)
        try:
            preferred = core.preferred_peer()
        except ValueError:
            preferred = None
            print('首选记录无效，请重新选择。')
    print(f'当前 ss-remote 出站为 [{current}]:{port}')
    for number, peer in enumerate(core.PEERS, start=1):
        name, address = peer
        preferred_mark = '  [首选]' if peer == preferred else ''
        current_mark = '  [当前]' if ipaddress.IPv6Address(address) == current else ''
        print(f'  {number}) {name:<24} {address}{preferred_mark}{current_mark}')
    print('  0) 退出')


def select_peer(core, peer):
    name, _ = peer
    with core.LOCK.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Persist intent first. A later check can retry even if applying the route fails.
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGHUP, signal.SIGTERM})
        try:
            core.save_preference(peer)
            print(f'首选已保存为 {name}。正在检测。', flush=True)
            result = core.check()
            current, port = current_outbound(core)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
    active = next((n for n, ip in core.PEERS if ipaddress.IPv6Address(ip) == current), str(current))
    if result:
        print(f'四个节点均不可达，继续保留当前出站 [{current}]:{port}。')
    elif active != name:
        print(f'当前使用备用 {active}。{name} 恢复后，下次检测会切回。')
    else:
        print(f'当前使用首选 {active}。')
    return result


def main():
    if os.geteuid() != 0:
        raise PermissionError('请在服务器的 root 终端中运行。')
    os.umask(0o077)
    core = load_checker()
    menu(core)
    if timer_active():
        print('每小时整点先检测所选首选，故障时按原顺序选备用，首选恢复后切回。')
    choices = {str(i): peer for i, peer in enumerate(core.PEERS, start=1)}
    while True:
        try:
            choice = input('请选择自动检测的首选出口 [1–4，0 退出]：').strip()
        except EOFError:
            return 0
        if choice in ('', '0', 'q', 'Q'):
            return 0
        if choice not in choices:
            print('请输入菜单中的编号。')
        else:
            return select_peer(core, choices[choice])


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f'手动选择失败：{error}')
'''.replace('sing-box-egress-', PREFIX + '-')
SERVICE = '''[Unit]
Description=Check the preferred Shadowsocks peer for sing-box
Wants=network-online.target
After=network-online.target sing-box.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/sing-box-egress-check
UMask=0077
TimeoutStartSec=150
'''.replace('sing-box-egress-', PREFIX + '-')
TIMER = '''[Unit]
Description=Check the sing-box outbound every hour

[Timer]
OnCalendar=hourly
AccuracySec=1s
Persistent=true

[Install]
WantedBy=timers.target
'''


def systemctl(*args, capture=False):
    return subprocess.run(['systemctl', *args], check=True, text=True,
                          stdout=subprocess.PIPE if capture else None, timeout=170)


def is_state(option, unit):
    return subprocess.run(['systemctl', option, '--quiet', unit],
                          stderr=subprocess.DEVNULL).returncode == 0


def prepare():
    if PREFIX == LEGACY_PREFIX and has_installation(DEFAULT_PREFIX):
        raise RuntimeError('检测到两套独立的出口定时器配置，请先核对当前使用的服务。')
    if not shutil.which('ss'):
        raise RuntimeError('需要 iproute2 提供的 ss 命令。')
    if not is_state('is-active', 'sing-box.service'):
        raise RuntimeError('sing-box.service 未运行。')
    if systemctl('show', 'sing-box.service', '-p', 'CanReload', '--value', capture=True).stdout.strip() != 'yes':
        raise RuntimeError('当前 sing-box.service 未配置 reload。')
    pid = systemctl('show', 'sing-box.service', '-p', 'MainPID', '--value', capture=True).stdout.strip()
    proc = Path('/proc') / pid
    argv = os.fsdecode((proc / 'cmdline').read_bytes()).split('\0')
    cwd = (proc / 'cwd').resolve()
    directories = []
    for index, arg in enumerate(argv[:-1]):
        if arg in ('-C', '--config-directory'):
            directories.append((cwd / argv[index + 1]).resolve())
        elif arg.startswith('--config-directory='):
            directories.append((cwd / arg.split('=', 1)[1]).resolve())
    if directories != [CONFIG.parent.resolve()]:
        raise RuntimeError(f'运行中的 sing-box 未使用单一配置目录 {CONFIG.parent}。')
    cfg = json.loads(CONFIG.read_bytes())
    matches = [o for o in cfg.get('outbounds', []) if o.get('tag') == 'ss-remote']
    if len(matches) != 1 or matches[0].get('type') != 'shadowsocks':
        raise RuntimeError(f'{CONFIG} 中需要有一个名为 ss-remote 的 Shadowsocks 出站。')
    peer = matches[0]
    ipaddress.IPv6Address(peer['server'])
    port = peer.get('server_port')
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('ss-remote 缺少有效的 server_port。')
    subprocess.run([ROOT / 'sing-box', 'check', '-C', CONFIG.parent], cwd=ROOT,
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25)


def put_file(path, data, mode, *, replace=False):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.egress-install-', delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fchmod(tmp.fileno(), mode)
            os.fsync(tmp.fileno())
            if replace:
                os.replace(name, path)
            else:
                os.link(name, path)
        finally:
            name.unlink(missing_ok=True)


def known_previous(path, data):
    if PREFIX != LEGACY_PREFIX:
        return False
    # Only replace our previously released files. Preserve local customizations.
    previous_hashes = {
        BIN: '8b095cc2d331f9f59717d36cc28b06e1209af4d7478e2def6d25d9c84f352567',
        SELECTOR: '0347c9fe5a5bce370a035fd81f810b13d02cb4d9373aed1bed3b9e7e776df268',
        UNITS / (NAME + '.service'): '6d6c63df44bdfd13fb800c9dadb4230e5db30f4c69d7e6cd7fdc2a3f928048fe',
        UNITS / (NAME + '.timer'): '665c5bbf6c3919f4151174da61f859621a9e9e73969e76a89135cee4ee441944',
    }
    if hashlib.sha256(data).hexdigest() == previous_hashes.get(path):
        return True
    if path == BIN:
        normalized = re.sub(rb'(?m)^"""Check the ss-remote IPv6 peer on [A-Za-z0-9_.-]+\."""$',
                            b'"""Check the ss-remote IPv6 peer on @HOST@."""', data, count=1)
        return hashlib.sha256(normalized).hexdigest() == 'a7293561097c9704808514d5f40e5273132cc943091f6adb7fc5bf39934a16de'
    if path == SELECTOR:
        return hashlib.sha256(data).hexdigest() == '6584b4292fff469137e144fe0686ce71371e0d242fec9bd8e85974d4311124dd'
    return False


def install_locked():
    service, timer = NAME + '.service', NAME + '.timer'
    targets = ((BIN, CHECKER.encode(), 0o755), (SELECTOR, MENU.encode(), 0o755),
               (UNITS / service, SERVICE.encode(), 0o644), (UNITS / timer, TIMER.encode(), 0o644))
    changes = []
    for path, data, mode in targets:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise RuntimeError(f'请核对同名文件 {path}')
        previous = path.read_bytes() if path.exists() else None
        if previous == data:
            continue
        if previous is not None and not known_previous(path, previous):
            raise RuntimeError(f'已有自定义文件，已保留 {path}')
        old_mode = stat.S_IMODE(path.stat().st_mode) if previous is not None else None
        changes.append((path, data, mode, previous, old_mode))

    if not BIN.parent.exists():
        BIN.parent.mkdir(mode=0o755, parents=True)
        BIN.parent.chmod(0o755)
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    initial = BACKUPS / '01_outbounds.before-install.json'
    if not initial.exists():
        put_file(initial, CONFIG.read_bytes(), 0o600)
    for path, _, _, previous, _ in changes:
        if previous is not None:
            backup = BACKUPS / 'before-preferred-peer' / path.name
            backup.parent.mkdir(mode=0o700, exist_ok=True)
            if not backup.exists():
                put_file(backup, previous, 0o600)

    # Initialize once. Reinstalling must preserve even an unreachable preferred peer.
    PREFERENCE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not PREFERENCE.exists():
        changes.append((PREFERENCE, b'DDPS-Tokyo\n', 0o600, None, None))
    was_enabled, was_active = is_state('is-enabled', timer), is_state('is-active', timer)
    units_changed = any(path.parent == UNITS for path, *_ in changes)
    applied = []
    enabling = False
    try:
        for path, data, mode, previous, old_mode in changes:
            put_file(path, data, mode, replace=previous is not None)
            applied.append((path, previous, old_mode))
        if units_changed:
            subprocess.run(['systemd-analyze', 'verify', UNITS / service, UNITS / timer],
                           check=True, timeout=35)
            systemctl('daemon-reload')
        if not was_enabled or not was_active:
            enabling = True
            systemctl('enable', '--now', timer)
        if not is_state('is-enabled', timer) or not is_state('is-active', timer):
            raise RuntimeError('整点检测定时器未正常启用。')
    except (OSError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt):
        try:
            if enabling:
                if not was_active:
                    systemctl('stop', timer)
                if not was_enabled:
                    systemctl('disable', timer)
        finally:
            for path, previous, old_mode in reversed(applied):
                if previous is None:
                    path.unlink(missing_ok=True)
                else:
                    put_file(path, previous, old_mode, replace=True)
            if units_changed:
                systemctl('daemon-reload')
        raise


def main():
    parser = argparse.ArgumentParser(prog='install_singbox_egress.py', description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--menu', dest='mode', action='store_const', const='menu',
                       help='安装后打开首选菜单（默认）')
    modes.add_argument('--check', dest='mode', action='store_const', const='check',
                       help='按已保存的首选立即检测')
    modes.add_argument('--install-only', dest='mode', action='store_const', const='install',
                       help='只安装工具并启用整点检测')
    parser.set_defaults(mode='menu')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise PermissionError('请在目标服务器的 root 终端中运行。')
    if args.mode == 'menu' and sys.argv[0] == '-' and not sys.stdin.isatty():
        # When the source arrived from curl, the menu still needs the operator's terminal.
        try:
            keyboard = open('/dev/tty', 'rb', buffering=0)
        except OSError as error:
            raise RuntimeError('请选择带终端的 SSH 会话，或使用 --install-only。') from error
        with keyboard:
            os.dup2(keyboard.fileno(), sys.stdin.fileno())
    os.umask(0o077)
    with LOCK.open('a') as installer, RUN_LOCK.open('a') as runtime:
        fcntl.flock(installer, fcntl.LOCK_EX)
        fcntl.flock(runtime, fcntl.LOCK_EX)
        prepare()
        install_locked()

    if args.mode == 'install':
        print(f'已启用整点检测。运行 {SELECTOR.name} 选择首选。')
        return 0
    if args.mode == 'menu':
        print('每小时整点检测已启用。请选择这台服务器的首选出口。', flush=True)
        os.execv(SELECTOR, [str(SELECTOR)])
    service = NAME + '.service'
    job = subprocess.run(['systemctl', 'start', service], timeout=170)
    subprocess.run(['journalctl', '-u', service, '-n', '5', '--no-pager', '-o', 'cat'], timeout=10)
    systemctl('show', NAME + '.timer', '-p', 'NextElapseUSecRealtime')
    return job.returncode


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f'出口检测安装或执行失败：{error}')

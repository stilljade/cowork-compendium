from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
SKILL = '.agents/skills/code-first-ops/SKILL.md'
SOURCES = ('AGENTS.md', SKILL, 'config/team.json', 'config/guide.json')
BEGIN = '<!-- COWORK-WORKFLOW:BEGIN -->'
END = '<!-- COWORK-WORKFLOW:END -->'
CLIENTS = {
    '.deepseek/AGENTS.md': ('deepseek', 'ds'),
    '.gemini/config/GEMINI.md': ('antigravity', 'agy'),
    '.codex/AGENTS.md': ('codex', 'chatgpt'),
    '.claude/CLAUDE.md': ('claude',),
    '.pi/agent/AGENTS.md': ('pi', 'gemini.app'),
    '.grok/AGENTS.md': ('grok',),
    '.codebuddy/CODEBUDDY.md': ('codebuddy',),
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def source_paths(root):
    refs = root / SKILL
    folder = refs.parent / 'references'
    require(folder.is_dir() and folder.resolve() == folder, '中台参考目录不可用')
    return [root / n for n in SOURCES] + sorted(folder.glob('*.md'))


def snapshot(root):
    files = {}
    for path in source_paths(root):
        require(path.is_file() and path.resolve() == path, f'规则文件不可用 {path.name}')
        data = path.read_bytes()
        require(data.strip(), f'规则文件为空 {path.name}')
        files[path.relative_to(root).as_posix()] = data.decode('utf-8')
    team = json.loads(files['config/team.json'])
    guide = json.loads(files['config/guide.json'])
    require(isinstance(guide, dict) and guide, 'guide.json 无效')
    mapping = team['pm_by_main_cli']
    require(isinstance(mapping, dict) and mapping and all(
        isinstance(k, str) and k and v in team['members'] for k, v in mapping.items()), 'PM 入口配置无效')
    direct = team['policies']['pm_direct_author_by_main_cli']
    require(all(k in mapping and mapping[k] == v for k, v in direct.items()), '主写授权与 PM 不符')
    source = files[SKILL]
    require(source.count('\n## 0.') == source.count('\n## 1.') == 1, '工作流开工段缺失或重复')
    core = source.split('\n## 0.', 1)[1].split('\n## 1.', 1)[0]
    require('pm decide' in core and 'sessions claim' in core and 'gate check-delivery' in core,
            '工作流开工段不完整')
    body = files['AGENTS.md'].strip() + '\n\n## 0.' + core.rstrip()
    require(BEGIN not in body and END not in body, '规则中不能嵌套入口标记')
    fingerprint = hashlib.sha256(json.dumps(files, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    overview = [line for line in core.splitlines()
                if line.startswith(('**禁令**', '1. **先判模式', '2. **入口选择', '3. **主写和复核'))]
    excerpt = files['AGENTS.md'].strip() + '\n\n' + '\n'.join(overview)
    return dict(version=fingerprint, excerpt=excerpt, root=str(root), sources=list(files), mapping=mapping,
                direct=direct, body=body, members=team['members'])


def entry_info(snap, name):
    require(name in snap['mapping'], f'未登记的入口 {name}')
    member = snap['mapping'][name]
    return dict(entry=name, pm=member, direct=snap['direct'].get(name) == member,
                paused=snap['members'][member].get('paused') is True)


def render(snap, entries):
    root = Path(snap['root'])
    known = [entry_info(snap, entry) for entry in entries if entry in snap['mapping']]
    require(known, '该客户端没有已登记入口')
    labels = '、'.join(f"{r['entry']} → {r['pm']}" for r in known)
    if any(k in entries for k in ('agy', 'antigravity')):
        labels += '。桌面端用 antigravity，独立命令行用 agy，不混用。'
    command = shlex.quote(str(root / 'tools/workflow_entry.py'))
    cli = shlex.quote(str(root / 'manage.py'))
    return '\n'.join([
        BEGIN, '## 共事录中台工作流',
        '规则版本 CW-' + snap['version'][:16], '入口映射 ' + labels,
        '只在中台及其受管项目任务中应用。日常聊天不触发派单。作为已派单成员时只执行本单，禁止抢占主会话、另建卡或再次派单。',
        '主会话接到新任务、恢复会话、切换项目或准备派单及验收前，先按实际客户端读取最新规则。只读核查不替换活动 PM。',
        f'跨目录执行 `python3 -B {command} show`，根据实际入口选取对应映射。读取失败时停止中台写操作与派单，报告错误。版本变化立即以最新输出为准，无须用户提醒。',
        '署名、视觉资产、账号保护、提交与对外授权的本地约束保留。不要自行恢复旧名单、固定分工或过期的操作步骤。',
        f'中台根目录为 `{root}`，完整规则取自该处的 `AGENTS.md` 和 `{SKILL}`。下列 manage.py 均指 `python3 -B {cli}`。以实际入口登记、回读状态并执行 pm decide 后再分工，不把其他会话的 PM 当成本会话。',
        '以下为自动同步的开工摘要，后续更新以实时命令输出和机器规则为准。禁止主动设置派单时限。',
        snap['excerpt'], END,
    ])


def replace_block(text, block, *, initial=False):
    if BEGIN not in text and END not in text:
        require(initial, '缺少受管标记，保留原文件')
        return block + '\n\n' + text
    require(text.count(BEGIN) == text.count(END) == 1 and text.index(BEGIN) < text.index(END),
            '受管标记不匹配，保留原文件')
    left, rest = text.split(BEGIN, 1)
    return left + block + rest.split(END, 1)[1]


def resolve_target(home, rel):
    require(rel in CLIENTS, '不支持的全局文件')
    path = home / rel
    require(path.resolve() == path and not path.is_symlink(), f'禁止写入重定向路径 {rel}')
    require(path.is_file() and path.stat().st_nlink == 1 and path.stat().st_uid == os.getuid(),
            f'全局指令须为本人常规文件 {rel}')
    return path


def change(path, old, new):
    info = path.stat()
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.entry-')
    try:
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(f.fileno(), stat.S_IMODE(info.st_mode))
            f.write(new)
            f.flush()
            os.fsync(f.fileno())
        require(not path.is_symlink() and path.resolve() == path and path.stat().st_ino == info.st_ino
                and path.stat().st_nlink == 1 and path.read_bytes() == old, f'检测到并发修改 {path.name}')
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def synchronize(root, home, clients, *, check):
    require(clients and len(set(clients)) == len(clients), '客户端列表为空或重复')
    snap = snapshot(root)
    planned = []
    for rel in clients:
        path = resolve_target(home, rel)
        original = path.read_bytes()
        updated = replace_block(original.decode(), render(snap, CLIENTS[rel])).encode()
        if original != updated:
            planned.append((rel, path, original, updated))
    if not check:
        applied = []
        try:
            for rel, path, original, updated in planned:
                require(resolve_target(home, rel) == path, '指令路径已变化')
                change(path, original, updated)
                applied.append((rel, path, original, updated))
            require(snapshot(root)['version'] == snap['version'], '规则源在同步时变化')
            for rel in clients:
                actual = resolve_target(home, rel).read_bytes().decode()
                require(actual == replace_block(actual, render(snap, CLIENTS[rel])), '同步回读失败')
        except BaseException:
            for rel, path, original, updated in reversed(applied):
                if resolve_target(home, rel) == path and path.read_bytes() == updated:
                    change(path, updated, original)
            raise
    return dict(ok=not check or not planned, version=snap['version'], clients=clients,
                drift=[rel for rel, *_ in planned] if check else [],
                changed=[] if check else [rel for rel, *_ in planned])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['show', 'check', 'sync'])
    parser.add_argument('--entry')
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    try:
        root = args.root.resolve(strict=True)
        if args.action == 'show':
            snap = snapshot(root)
            names = [args.entry] if args.entry else sorted(snap['mapping'])
            result = dict(ok=True, version=snap['version'], root=snap['root'], sources=snap['sources'],
                          entries=[entry_info(snap, n) for n in names], workflow=snap['body'])
            if not args.json:
                print('CW-' + result['version'][:16], json.dumps(result['entries'], ensure_ascii=False))
                print(result['workflow'])
                return 0
        else:
            home = Path.home().resolve()
            folder = home / '.local/share/cowork-workflow'
            require(folder.resolve() == folder, '本机入口目录不能重定向')
            manifest = folder / 'install.json'
            require(manifest.is_file() and not manifest.is_symlink(), '缺少本机入口清单')
            plan = json.loads(manifest.read_bytes())
            require(plan['root'] == str(root) and isinstance(plan['clients'], list), '安装位置不匹配')
            if args.action == 'check':
                result = synchronize(root, home, plan['clients'], check=True)
                require(snapshot(root)['version'] == result['version'], '核对时规则已更新，请重试')
            else:
                lockfile = folder / 'sync.lock'
                require(not lockfile.is_symlink(), '拒绝重定向的同步锁')
                fd = os.open(lockfile, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                with os.fdopen(fd, 'r+b') as lock:
                    info = os.fstat(lock.fileno())
                    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                            and info.st_nlink == 1, '无效的同步锁')
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    result = synchronize(root, home, plan['clients'], check=False)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, AttributeError) as exc:
        result = dict(ok=False, error=str(exc))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())

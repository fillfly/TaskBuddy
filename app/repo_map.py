"""Index Python definitions with ast and read Git metadata.

Reference searches match names lexically. The index is bounded by file
count, byte size and time, with cache entries keyed by content hash.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

MAX_FILES = 400
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 4 * 1024 * 1024
MAX_SECONDS = 5.0
MAX_SYMBOLS = 1500
MAX_REFERENCES = 60
MAX_MAP_OUTPUT_CHARS = 20000
SKIP_DIRS = {'__pycache__', '.git', 'node_modules', 'venv', '.venv', 'build', 'dist', 'vendor'}
GIT_TIMEOUT = 8.0


class RepoError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class Symbol:
    name: str
    kind: str            # 'class' | 'function' | 'method'
    path: str
    line: int
    parent: str | None = None

    def public(self) -> dict:
        return {'name': self.name, 'kind': self.kind, 'path': self.path,
                'line': self.line, 'parent': self.parent}


@dataclass
class FileSummary:
    path: str
    lines: int
    imports: list[str] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    functions: list[str] = field(default_factory=list)
    error: str | None = None
    sha256: str = ''


def _iter_python(root: Path, cancel=None):
    count = 0
    total = 0
    started = time.monotonic()
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith('.'))
        for name in sorted(files):
            if not name.endswith('.py'):
                continue
            path = Path(base) / name
            try:
                if path.is_symlink():
                    continue
                size = path.stat().st_size
            except OSError:
                continue
            if size > MAX_FILE_BYTES:
                continue
            total += size
            count += 1
            if count > MAX_FILES or total > MAX_TOTAL_BYTES or time.monotonic() - started > MAX_SECONDS:
                return
            if cancel is not None and cancel.is_set():
                return
            yield path


def _parse_file(path: Path, root: Path) -> tuple[FileSummary, list[Symbol]]:
    rel = path.relative_to(root).as_posix()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return FileSummary(rel, 0, error=type(exc).__name__), []
    digest = hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode('utf-8')
        tree = ast.parse(text)
    except (UnicodeDecodeError, SyntaxError):
        return FileSummary(rel, len(raw.splitlines()), error='unparsed', sha256=digest), []
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
    symbols: list[Symbol] = []
    classes = []
    functions = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            classes.append(node.name)
            symbols.append(Symbol(node.name, 'class', rel, node.lineno))
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.append(Symbol(child.name, 'method', rel, child.lineno, parent=node.name))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(node.name)
            symbols.append(Symbol(node.name, 'function', rel, node.lineno))
    return (FileSummary(rel, text.count('\n') + 1, imports=sorted(set(imports)),
                        classes=classes, functions=functions, sha256=digest), symbols)


class RepositoryIndex:
    """Bounded, hash-invalidated index of a Python project."""

    def __init__(self, root: Path, *, cancel=None):
        self.root = Path(root).resolve()
        self.cancel = cancel
        self.files: dict[str, FileSummary] = {}
        self.symbols: list[Symbol] = []
        self.truncated = False
        self.elapsed = 0.0
        self.built_at = 0.0
        self._fingerprint = ''

    def build(self) -> 'RepositoryIndex':
        started = time.monotonic()
        files: dict[str, FileSummary] = {}
        symbols: list[Symbol] = []
        for path in _iter_python(self.root, self.cancel):
            summary, file_symbols = _parse_file(path, self.root)
            files[summary.path] = summary
            if len(symbols) + len(file_symbols) > MAX_SYMBOLS:
                self.truncated = True
                break
            symbols.extend(file_symbols)
        self.files, self.symbols = files, symbols
        self.fingerprint = hashlib.sha256(
            json.dumps({p: f.sha256 for p, f in sorted(files.items())}, sort_keys=True).encode()
        ).hexdigest()
        self.built_at = time.time()
        self.elapsed = round(time.monotonic() - started, 3)
        return self

    @property
    def fingerprint(self) -> str:
        return self._fingerprint

    @fingerprint.setter
    def fingerprint(self, value: str):
        self._fingerprint = value

    def is_stale(self) -> bool:
        current = hashlib.sha256(json.dumps(
            {p: hashlib.sha256(path.read_bytes()).hexdigest()
             for p, path in ((f.path, self.root / f.path) for f in self.files.values())
             if path.is_file()}, sort_keys=True).encode()).hexdigest()
        return current != self._fingerprint

    # queries
    def overview(self, *, max_files: int = 120) -> dict:
        modules = []
        for summary in sorted(self.files.values(), key=lambda f: f.path)[:max_files]:
            modules.append({'path': summary.path, 'lines': summary.lines,
                            'classes': summary.classes[:6], 'functions': summary.functions[:8],
                            'imports': summary.imports[:8],
                            **({'error': summary.error} if summary.error else {})})
        payload = {'root': str(self.root), 'file_count': len(self.files),
                   'symbol_count': len(self.symbols), 'truncated': self.truncated,
                   'elapsed_seconds': self.elapsed, 'modules': modules,
                   'note': '结构摘要；引用查询是词法匹配，不是精确调用图'}
        text = json.dumps(payload, ensure_ascii=False)
        if len(text) > MAX_MAP_OUTPUT_CHARS:
            payload['modules'] = modules[:max_files // 2]
            payload['output_truncated'] = True
        return payload

    def find_symbol(self, name: str, kind: str | None = None) -> list[dict]:
        if not name or len(name) > 120:
            return []
        return [s.public() for s in self.symbols
                if s.name == name and (kind is None or s.kind == kind)]

    def find_references(self, name: str, *, include_definition: bool = True) -> dict:
        """Lexical name matches, honestly labelled. Not a resolved call graph."""
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,99}', name or ''):
            raise RepoError('INVALID_NAME', '引用查询需要合法的 Python 标识符')
        pattern = re.compile(r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])')
        hits = []
        definitions = {s.path for s in self.symbols if s.name == name}
        for summary in sorted(self.files.values(), key=lambda f: f.path):
            if summary.error:
                continue
            try:
                lines = (self.root / summary.path).read_text(encoding='utf-8').splitlines()
            except (OSError, UnicodeDecodeError):
                continue
            for number, line in enumerate(lines, 1):
                if pattern.search(line):
                    is_definition = summary.path in definitions and re.match(
                        rf'\s*(class|def|async def)\s+{re.escape(name)}\b', line)
                    if not include_definition and is_definition:
                        continue
                    hits.append({'path': summary.path, 'line': number,
                                 'text': line.strip()[:160],
                                 'kind': 'definition' if is_definition else 'reference'})
                    if len(hits) >= MAX_REFERENCES:
                        return {'name': name, 'mode': 'lexical', 'matches': hits,
                                'truncated': True,
                                'note': '词法匹配，不代表精确的静态调用图'}
        return {'name': name, 'mode': 'lexical', 'matches': hits, 'truncated': False,
                'note': '词法匹配，不代表精确的静态调用图'}


class IndexCache:
    """One index per root, rebuilt when the file fingerprint changes."""

    def __init__(self):
        self._cache: dict[str, RepositoryIndex] = {}
        self._lock = __import__('threading').RLock()

    def get(self, root: Path, *, cancel=None) -> RepositoryIndex:
        key = str(Path(root).resolve())
        with self._lock:
            existing = self._cache.get(key)
            if existing is not None and not existing.is_stale():
                return existing
            index = RepositoryIndex(root, cancel=cancel).build()
            self._cache[key] = index
            return index

    def invalidate(self, root: Path):
        with self._lock:
            self._cache.pop(str(Path(root).resolve()), None)


# Git awareness
def _run_git(args: list[str], cwd: Path) -> tuple[int, str, str]:
    """Fixed argv, no shell. Read-only subcommands only."""
    allowed = {'rev-parse', 'status', 'diff', 'log', 'ls-files', 'show-top-level'}
    if not args or args[0] not in allowed:
        raise RepoError('GIT_COMMAND_REFUSED', f'只允许只读 Git 子命令，收到 {args[:1]}')
    try:
        proc = subprocess.run(['git', *args], cwd=str(cwd), capture_output=True,
                              timeout=GIT_TIMEOUT, shell=False,
                              env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0',
                                   'GIT_TERMINAL_PROMPT': '0'})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RepoError('GIT_UNAVAILABLE', 'Git 不可用或超时') from exc
    return proc.returncode, proc.stdout.decode('utf-8', 'replace'), proc.stderr.decode('utf-8', 'replace')


def git_status(root: Path) -> dict:
    """Read-only snapshot. Returns {is_git: False} for non-Git directories."""
    root = Path(root).resolve()
    code, out, _ = _run_git(['rev-parse', '--is-inside-work-tree'], root)
    if code != 0 or out.strip() != 'true':
        return {'is_git': False, 'note': '非 Git 目录；原有非 Git 工作流仍可用'}
    _, top, _ = _run_git(['rev-parse', '--show-toplevel'], root)
    top_path = Path(top.strip()) if top.strip() else root
    _, branch, _ = _run_git(['rev-parse', '--abbrev-ref', 'HEAD'], root)
    _, head, _ = _run_git(['rev-parse', 'HEAD'], root)
    code_status, porcelain, _ = _run_git(['status', '--porcelain=v1', '--untracked-files=normal'], root)
    staged, unstaged, untracked = [], [], []
    if code_status == 0:
        for line in porcelain.splitlines():
            if not line:
                continue
            x, y, path = line[:1], line[1:2], line[3:]
            if x == '?' and y == '?':
                untracked.append(path)
            else:
                if x not in (' ', '?'):
                    staged.append(path)
                if y not in (' ', '?'):
                    unstaged.append(path)
    _, diff_tracked, _ = _run_git(['diff', '--unified=0', '--'], root)
    _, log_out, _ = _run_git(['log', '-n', '5', '--pretty=format:%h %s'], root)
    return {
        'is_git': True,
        'worktree_root': str(top_path),
        'is_worktree': (top_path / '.git').is_file() if top_path.exists() else False,
        'branch': branch.strip() or 'HEAD',
        'head': head.strip(),
        'staged': staged[:50],
        'unstaged': unstaged[:50],
        'untracked': untracked[:50],
        'dirty': bool(staged or unstaged or untracked),
        'diff_excerpt': diff_tracked[:4000],
        'recent_commits': [l for l in log_out.splitlines() if l][:5],
        'note': '只读状态；不会 reset/clean/checkout，不会改动用户数据',
    }


def file_git_state(root: Path, relative: str) -> dict:
    """Whether the user has local modifications to a specific file."""
    status = git_status(root)
    if not status.get('is_git'):
        return {'is_git': False, 'user_modified': None}
    return {'is_git': True, 'user_modified': (relative in status['staged']
                                              or relative in status['unstaged']),
            'staged': relative in status['staged'],
            'unstaged': relative in status['unstaged'],
            'untracked': relative in status['untracked']}

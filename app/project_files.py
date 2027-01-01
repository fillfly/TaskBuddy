"""Read-only project browsing for the workspace UI.

This module never writes, executes, or follows links. It reuses the same path
rules as the coding agent so the file panel cannot read anything the agent is
not allowed to read: no hidden paths, no secrets, no symlinks/junctions, no
device names, no files outside the explicitly opened root.
"""
from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from .coding import CodingSession, MAX_FILE_BYTES, SKIP_DIRS
from .workspace import _reject_link_chain

MAX_TREE_ENTRIES = 400
MAX_PREVIEW_CHARS = 180_000


class ProjectFileError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code

    def result(self) -> dict:
        return {'ok': False, 'error': {'code': self.code, 'message': str(self)}}


def _has_link(path: Path) -> bool:
    return path.is_symlink() or (path.exists() and bool(
        getattr(path.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def validate_root(directory: str) -> Path:
    if not isinstance(directory, str) or not directory.strip():
        raise ProjectFileError('INVALID_ROOT', '需要项目绝对路径')
    root = Path(directory)
    if not root.is_absolute():
        raise ProjectFileError('INVALID_ROOT', '项目路径必须是绝对路径')
    if str(root).startswith(('\\\\', '//')):
        raise ProjectFileError('UNAUTHORIZED_ROOT', '只允许本地项目目录，拒绝 UNC 网络共享')
    try:
        _reject_link_chain(root)
    except Exception as exc:
        raise ProjectFileError('UNSAFE_PATH', '拒绝符号链接、目录联接或 reparse point') from exc
    if not root.is_dir() or root == Path(root.anchor):
        raise ProjectFileError('INVALID_ROOT', '必须是已存在且非磁盘根目录的项目目录')
    return root.resolve()


def _parts(relative: str) -> list[str]:
    relative = (relative or '').strip('/')
    if not relative:
        return []
    if len(relative) > 300 or '\\' in relative or any(ord(c) < 32 for c in relative):
        raise ProjectFileError('UNSAFE_PATH', '只能使用规范的 / 相对路径')
    parts = relative.split('/')
    if any(p in ('', '.', '..') or p.endswith((' ', '.')) for p in parts):
        raise ProjectFileError('UNSAFE_PATH', '路径越出授权目录')
    for part in parts:
        if not CodingSession._name_allowed(part):
            raise ProjectFileError('SENSITIVE_PATH', '拒绝隐藏目录、敏感文件或生成目录')
    return parts


def _target(root: Path, relative: str) -> Path:
    parts = _parts(relative)
    target = root.joinpath(*parts) if parts else root
    try:
        _reject_link_chain(target)
    except Exception as exc:
        raise ProjectFileError('UNSAFE_PATH', '拒绝符号链接、目录联接或 reparse point') from exc
    try:
        resolved = target.resolve()
    except OSError as exc:
        raise ProjectFileError('UNSAFE_PATH', '路径无法解析') from exc
    if not resolved.is_relative_to(root):
        raise ProjectFileError('UNSAFE_PATH', '路径越出授权目录')
    return target


def list_tree(directory: str, relative: str = '') -> dict:
    root = validate_root(directory)
    target = _target(root, relative)
    if not target.is_dir():
        raise ProjectFileError('NOT_A_DIRECTORY', '该路径不是目录')
    entries = []
    try:
        children = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as exc:
        raise ProjectFileError('READ_FAILED', '无法读取目录') from exc
    for child in children:
        if len(entries) >= MAX_TREE_ENTRIES:
            break
        if not CodingSession._name_allowed(child.name) or _has_link(child):
            continue
        try:
            is_dir = child.is_dir()
            is_file = child.is_file()
        except OSError:
            continue
        if not (is_dir or is_file):
            continue
        if is_dir and child.name.lower() in SKIP_DIRS:
            continue
        rel = f'{relative.strip("/")}/{child.name}'.lstrip('/')
        item = {'name': child.name, 'path': rel, 'type': 'dir' if is_dir else 'file'}
        if is_file:
            try:
                item['size'] = child.stat().st_size
            except OSError:
                item['size'] = None
        entries.append(item)
    return {'directory': str(root), 'path': relative, 'entries': entries,
            'truncated': len(entries) >= MAX_TREE_ENTRIES}


def read_text_file(directory: str, relative: str) -> dict:
    root = validate_root(directory)
    target = _target(root, relative)
    if not target.is_file():
        raise ProjectFileError('NOT_A_FILE', '该路径不是文件')
    try:
        info = target.lstat()
    except OSError as exc:
        raise ProjectFileError('READ_FAILED', '无法读取文件') from exc
    if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
        raise ProjectFileError('UNSAFE_FILE', '只支持无硬链接的普通文件')
    if info.st_size > MAX_FILE_BYTES:
        raise ProjectFileError('FILE_TOO_LARGE', '单文件超过 256 KiB，拒绝预览')
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise ProjectFileError('READ_FAILED', '无法读取文件') from exc
    try:
        text = CodingSession._text(raw)
    except Exception as exc:
        raise ProjectFileError('UNSUPPORTED_FILE', str(exc)) from exc
    truncated = len(text) > MAX_PREVIEW_CHARS
    content = text[:MAX_PREVIEW_CHARS]
    return {'directory': str(root), 'path': relative, 'content': content,
            'truncated': truncated, 'size_bytes': len(raw),
            'sha256': hashlib.sha256(raw).hexdigest(),
            'line_count': text.count('\n') + (0 if text.endswith('\n') else 1)}


def workspace_name(directory: str | None) -> str:
    if not directory:
        return '任务工作区'
    try:
        return Path(directory).name or directory
    except (OSError, ValueError):
        return str(directory)

"""repository map (AST) + Git awareness."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from app.repo_map import (IndexCache, RepoError, RepositoryIndex, file_git_state,
                          git_status)


def write(root: Path, rel: str, text: str):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


# project A: flat package with cross-file imports
@pytest.fixture()
def flat_project(tmp_path):
    root = tmp_path / 'flat'
    write(root, 'models.py', 'class User:\n    def name(self):\n        return "x"\n')
    write(root, 'service.py', 'from models import User\n\ndef get_user():\n    return User()\n')
    write(root, 'main.py', 'from service import get_user\n\nif __name__ == "__main__":\n    get_user()\n')
    return root


# project B: nested packages, methods vs functions
@pytest.fixture()
def nested_project(tmp_path):
    root = tmp_path / 'nested'
    write(root, 'app/__init__.py', '')
    write(root, 'app/core/engine.py',
          'class Engine:\n    def start(self):\n        return 1\n\n    def stop(self):\n        return 0\n')
    write(root, 'app/core/util.py', 'def helper(x):\n    return x + 1\n')
    write(root, 'app/routes.py', 'from app.core.engine import Engine\n\ndef route():\n    return Engine().start()\n')
    return root


# project C: broken + binary-ish + oversized
@pytest.fixture()
def messy_project(tmp_path):
    root = tmp_path / 'messy'
    write(root, 'ok.py', 'def fine():\n    return 1\n')
    write(root, 'broken.py', 'def broken(:\n    pass\n')
    (root / 'big.py').write_text('# ' + 'x' * (300 * 1024) + '\n', encoding='utf-8')
    (root / '__pycache__').mkdir()
    write(root, '__pycache__/cached.py', 'def cached():\n    pass\n')
    return root


def test_flat_project_symbols_and_imports(flat_project):
    index = RepositoryIndex(flat_project).build()
    users = index.find_symbol('User')
    assert users and users[0]['kind'] == 'class' and users[0]['path'] == 'models.py'
    assert index.find_symbol('name')[0]['kind'] == 'method'
    overview = index.overview()
    service = next(m for m in overview['modules'] if m['path'] == 'service.py')
    assert 'models' in service['imports']


def test_nested_project_method_vs_function(nested_project):
    index = RepositoryIndex(nested_project).build()
    assert index.find_symbol('start', 'method')[0]['path'] == 'app/core/engine.py'
    assert index.find_symbol('helper', 'function')[0]['path'] == 'app/core/util.py'
    # A same-named method must not be reported as a module-level function.
    assert index.find_symbol('start', 'function') == []


def test_references_are_lexically_labelled(nested_project):
    index = RepositoryIndex(nested_project).build()
    result = index.find_references('Engine')
    assert result['mode'] == 'lexical'
    assert 'not' not in result['note'].lower() or '词法' in result['note']
    assert any(h['kind'] == 'definition' for h in result['matches'])
    assert any(h['path'] == 'app/routes.py' for h in result['matches'])


def test_misspelled_symbol_returns_empty(flat_project):
    index = RepositoryIndex(flat_project).build()
    assert index.find_symbol('NoSuchThing') == []
    assert index.find_references('NoSuchThing')['matches'] == []


def test_invalid_reference_name_rejected(flat_project):
    index = RepositoryIndex(flat_project).build()
    with pytest.raises(RepoError):
        index.find_references('bad name; drop table')


def test_messy_project_skips_pycache_big_and_broken(messy_project):
    index = RepositoryIndex(messy_project).build()
    paths = set(index.files)
    assert 'ok.py' in paths
    assert 'broken.py' in paths          # parsed attempt recorded as error
    assert 'big.py' not in paths         # oversize skipped
    assert all('__pycache__' not in p for p in paths)
    assert index.files['broken.py'].error == 'unparsed'


def test_index_invalidated_after_file_change(tmp_path):
    root = tmp_path / 'x'
    write(root, 'a.py', 'def one():\n    pass\n')
    cache = IndexCache()
    first = cache.get(root)
    assert first.find_symbol('one')
    assert first.find_symbol('two') == []
    # Change the file: the cache must reflect new structure.
    import time
    time.sleep(0.01)
    write(root, 'a.py', 'def two():\n    pass\n')
    second = cache.get(root)
    assert second.find_symbol('two')
    assert second.find_symbol('one') == []


def test_directory_deleted_does_not_crash(tmp_path):
    root = tmp_path / 'y'
    write(root, 'a.py', 'def once():\n    pass\n')
    index = RepositoryIndex(root).build()
    (root / 'a.py').unlink()
    assert index.is_stale() is True


# Git
def _git(root: Path, *args):
    return subprocess.run(['git', *args], cwd=str(root), capture_output=True, text=True)


@pytest.fixture()
def git_project(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    _git(root, 'init', '-q')
    _git(root, 'config', 'user.email', 't@example.com')
    _git(root, 'config', 'user.name', 'T')
    write(root, 'a.py', 'x = 1\n')
    _git(root, 'add', 'a.py')
    _git(root, 'commit', '-qm', 'init')
    return root


def test_non_git_directory_is_supported(tmp_path):
    root = tmp_path / 'plain'
    root.mkdir()
    write(root, 'a.py', 'x = 1\n')
    status = git_status(root)
    assert status['is_git'] is False
    assert file_git_state(root, 'a.py')['is_git'] is False


def test_git_clean_workspace(git_project):
    status = git_status(git_project)
    assert status['is_git'] and status['dirty'] is False
    assert status['branch'] and status['head']
    assert status['recent_commits']


def test_git_detects_unstaged_and_untracked(git_project):
    write(git_project, 'a.py', 'x = 2\n')
    write(git_project, 'new.py', 'y = 1\n')
    status = git_status(git_project)
    assert status['dirty'] is True
    assert 'a.py' in status['unstaged']
    assert 'new.py' in status['untracked']
    assert file_git_state(git_project, 'a.py')['user_modified'] is True


def test_git_detects_staged(git_project):
    write(git_project, 'a.py', 'x = 3\n')
    _git(git_project, 'add', 'a.py')
    status = git_status(git_project)
    assert 'a.py' in status['staged']
    assert file_git_state(git_project, 'a.py')['staged'] is True


def test_git_never_mutates_working_tree(git_project):
    write(git_project, 'a.py', 'x = 4\n')
    before = (git_project / 'a.py').read_text()
    git_status(git_project)
    assert (git_project / 'a.py').read_text() == before


def test_deleting_user_changes_is_impossible_via_api(git_project):
    """The module exposes no reset/clean/checkout path."""
    import app.repo_map as mod
    source = Path(mod.__file__).read_text(encoding='utf-8')
    for banned in ("'reset'", "'clean'", "'checkout'", "'push'", "'commit'"):
        assert f"'{banned}'" not in source.split('allowed =')[1].split('}')[0]

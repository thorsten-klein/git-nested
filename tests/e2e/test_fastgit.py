"""fastgit answers exactly what git answers, or leaves the question to git.

Every in-process answer is checked against real git in the same repository.
The suite as a whole covers the shapes git-nested asks most; these cases
cover the rest: the edges where fastgit must hand over to git.
"""

import os
import ssl
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import git_nested
from git_nested import fastgit
from git_nested import git as git_module
from git_nested.git import GitRunner


def git(*args, cwd, check=True):
    # decoded like GitRunner does: git writes UTF-8 whatever the locale (cp1252 on Windows)
    return subprocess.run(
        ['git', *args], cwd=cwd, capture_output=True, text=True, encoding='utf-8', errors='surrogateescape', check=check
    )


def ask(args: list[str], cwd: Path):
    return fastgit.answer(args, {}, cwd)


def assert_like_git(args: list[str], cwd: Path):
    """fastgit has an answer for `args`, and it is git's."""
    answer = ask(args, cwd)
    assert answer is not None, f"no in-process answer for {args}"
    real = git(*args, cwd=cwd, check=False)
    assert answer == (real.returncode, real.stdout), f"{args}: {answer} != {(real.returncode, real.stdout)}"


def assert_left_to_git(args: list[str], cwd: Path):
    assert ask(args, cwd) is None, f"{args} should be left to git"


@pytest.fixture
def repo(env):
    env.workspace.mkdir(exist_ok=True)
    path = env.workspace / 'repo'
    git('init', '-q', str(path), cwd=env.workspace)
    (path / 'dir').mkdir()
    (path / 'dir' / 'file').write_text('one\r\ntwo\n')
    (path / 'top').write_text('top\n')
    git('add', '.', cwd=path)
    git('commit', '-q', '-m', 'first', cwd=path)
    return path


@pytest.mark.parametrize(
    'args',
    [
        ['rev-parse', 'HEAD'],
        ['rev-parse', '--verify', 'HEAD^{tree}'],
        ['rev-parse', '-q', '--verify', 'refs/heads/none'],
        ['rev-parse', '--show-prefix'],
        ['rev-parse', '--git-dir'],
        ['rev-parse', '--git-common-dir'],
        ['ls-tree', 'HEAD'],
        ['ls-tree', '-r', 'HEAD'],
        ['ls-tree', '-r', '--name-only', 'HEAD'],
        ['ls-files'],
        ['ls-files', '-s', '--', 'dir'],
        ['ls-files', '-z', '--', 'dir/'],
        ['cat-file', '-t', 'HEAD'],
        ['cat-file', '-p', 'HEAD:dir/file'],
        ['cat-file', '-e', 'HEAD:none'],
        ['cat-file', '-e', '0' * 40],
        ['show', 'HEAD:top'],
        ['diff', '--cached', '--quiet'],
        ['config', '--get', 'user.name'],
        ['config', '--get', 'none.such'],
    ],
)
def test_answers_like_git(repo, args):
    assert_like_git(args, repo)


def test_answers_like_git_in_a_subdirectory(repo):
    assert_like_git(['rev-parse', '--show-prefix'], repo / 'dir')


@pytest.mark.parametrize(
    'args',
    [
        ['rev-parse', '--short', 'HEAD'],  # the length git picks depends on the repository size
        ['rev-parse', 'refs/heads/none'],  # git prints the name and an error
        ['rev-parse', 'top'],  # a file of that name makes git call it ambiguous
        ['rev-parse', 'HEAD@{0}'],
        ['rev-parse', 'MERGE_HEAD'],
        ['rev-parse', 'HEAD', 'HEAD'],
        ['rev-list', 'HEAD'],
        ['rev-list', 'refs/heads/none', '-1'],
        ['merge-base', 'HEAD', 'HEAD'],
        ['merge-base', '--is-ancestor', 'HEAD', 'refs/heads/none'],
        ['symbolic-ref', 'HEAD'],
        ['cat-file', '-p', 'HEAD'],
        ['cat-file', '-t', 'refs/heads/none'],
        ['cat-file', '-s', 'HEAD'],
        ['cat-file', '-p', 'HEAD', 'extra'],
        ['show', 'HEAD'],
        ['ls-files', '-o'],
        ['ls-files', 'dir'],
        ['ls-files', '--', '*.txt'],
        ['ls-tree', 'HEAD', 'HEAD'],
        ['ls-tree', 'refs/heads/none'],
        ['diff', '--cached'],
        ['diff-index', '--cached', 'HEAD'],
        ['config', 'user.name'],
        ['config', '--type=int', '--get', 'core.bare'],
        ['unknown-command'],
    ],
)
def test_leaves_to_git(repo, args):
    assert_left_to_git(args, repo)


def test_leaves_quoted_paths_to_git(repo):
    (repo / 'späß').write_text('x')
    git('add', '.', cwd=repo)
    git('commit', '-q', '-m', 'quoted', cwd=repo)
    for args in (['ls-files'], ['ls-files', '-s'], ['ls-tree', '-r', 'HEAD']):
        assert_left_to_git(args, repo)
    assert_like_git(['ls-files', '-z'], repo)
    assert_like_git(['ls-tree', '-r', '-z', 'HEAD'], repo)


def test_leaves_listings_from_a_subdirectory_to_git(repo):
    for args in (['ls-files'], ['ls-tree', 'HEAD'], ['rev-parse', '--git-dir']):
        assert_left_to_git(args, repo / 'dir')
    assert_like_git(['ls-tree', '--full-tree', 'HEAD'], repo / 'dir')


def test_leaves_conflicts_and_intent_to_add_to_git(repo):
    (repo / 'new').write_text('x')
    git('add', '--intent-to-add', 'new', cwd=repo)
    assert_like_git(['ls-files'], repo)
    assert_left_to_git(['diff', '--cached', '--quiet'], repo)
    git('rm', '-q', '--cached', 'new', cwd=repo)

    git('checkout', '-q', '-b', 'other', cwd=repo)
    (repo / 'top').write_text('other\n')
    git('commit', '-q', '-am', 'other', cwd=repo)
    git('checkout', '-q', '-', cwd=repo)
    (repo / 'top').write_text('ours\n')
    git('commit', '-q', '-am', 'ours', cwd=repo)
    git('merge', '-q', 'other', cwd=repo, check=False)
    assert_left_to_git(['ls-files', '-s'], repo)


def test_cached_changes(repo):
    (repo / 'top').write_text('changed\n')
    git('add', 'top', cwd=repo)
    assert_like_git(['diff', '--cached', '--quiet'], repo)
    assert_like_git(['diff-index', '--quiet', '--cached', '--ignore-submodules', 'HEAD'], repo)


def test_a_changed_submodule_is_left_to_git(repo):
    commit = git('rev-parse', 'HEAD', cwd=repo).stdout.strip()
    git('update-index', '--add', '--cacheinfo', f'160000,{commit},sub', cwd=repo)
    assert_left_to_git(['diff', '--cached', '--quiet'], repo)


def test_cached_changes_before_the_first_commit(env):
    env.workspace.mkdir(exist_ok=True)
    path = env.workspace / 'empty'
    git('init', '-q', str(path), cwd=env.workspace)
    assert_like_git(['diff', '--cached', '--quiet'], path)
    assert_left_to_git(['diff-index', '--quiet', '--cached', '--ignore-submodules', 'HEAD'], path)


def test_symbolic_ref(repo):
    args = ['symbolic-ref', '--short', '-q', 'HEAD']
    assert_like_git(args, repo)
    # a tag of the same name makes git print heads/<name>
    branch = git('symbolic-ref', '--short', 'HEAD', cwd=repo).stdout.strip()
    git('tag', branch, cwd=repo)
    assert_left_to_git(args, repo)
    git('checkout', '-q', '--detach', cwd=repo)
    assert_like_git(args, repo)
    git('symbolic-ref', 'HEAD', 'refs/remotes/x', cwd=repo)
    assert_left_to_git(args, repo)


def test_fetch_head(repo, env):
    clone = env.workspace / 'clone'
    git('clone', '-q', str(repo), str(clone), cwd=env.workspace)
    assert_like_git(['rev-parse', 'FETCH_HEAD^0'], clone) if (clone / '.git' / 'FETCH_HEAD').exists() else None
    assert ask(['rev-parse', '-q', '--verify', 'FETCH_HEAD'], clone) in ((1, ''), None)
    git('fetch', '-q', 'origin', cwd=clone)
    assert_like_git(['rev-parse', 'FETCH_HEAD^0'], clone)
    (clone / '.git' / 'FETCH_HEAD').write_text('not a commit\n')
    assert_left_to_git(['rev-parse', 'FETCH_HEAD'], clone)


@pytest.mark.parametrize(
    ('value', 'expected'),
    [('yes', 'true'), ('off', 'false'), ('', 'false'), ('2', 'true'), ('0', 'false'), ('maybe', None)],
)
def test_config_bool(repo, value, expected):
    git('config', 'nested.verify', value, cwd=repo)
    answer = ask(['config', '--type=bool', '--get', 'nested.verify'], repo)
    if expected is None:
        assert answer is None
    else:
        assert_like_git(['config', '--type=bool', '--get', 'nested.verify'], repo)


def test_config_with_an_include_is_left_to_git(repo):
    git('config', 'include.path', 'other', cwd=repo)
    assert_left_to_git(['config', '--get', 'user.name'], repo)


def test_config_without_a_known_system_config_is_left_to_git(repo, monkeypatch):
    monkeypatch.delenv('GIT_CONFIG_SYSTEM')
    assert_left_to_git(['config', '--get', 'user.name'], repo)
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    assert_like_git(['config', '--get', 'user.name'], repo)


def test_config_from_home(repo, monkeypatch):
    monkeypatch.delenv('GIT_CONFIG_GLOBAL')
    assert_like_git(['config', '--get', 'user.name'], repo)


@pytest.mark.parametrize('name', ['GIT_DIR', 'GIT_INDEX_FILE', 'GIT_CONFIG_PARAMETERS'])
def test_an_environment_git_reads_disables_it(repo, monkeypatch, name):
    monkeypatch.setenv(name, 'x')
    assert_left_to_git(['rev-parse', 'HEAD'], repo)


def test_git_config_count_disables_it(repo, monkeypatch):
    monkeypatch.setenv('GIT_CONFIG_COUNT', '1')
    assert_left_to_git(['rev-parse', 'HEAD'], repo)


def test_outside_a_repository(env):
    assert_left_to_git(['rev-parse', 'HEAD'], env.tmp)


def test_replace_refs_and_shallow_clones_are_left_to_git(repo, env):
    (repo / 'top').write_text('second\n')
    git('commit', '-q', '-am', 'second', cwd=repo)
    git('replace', 'HEAD~1', 'HEAD', cwd=repo)
    assert_left_to_git(['rev-parse', 'HEAD'], repo)
    git('pack-refs', '--all', cwd=repo)
    assert_left_to_git(['rev-parse', 'HEAD'], repo)
    git('replace', '-d', git('rev-parse', 'HEAD~1', cwd=repo).stdout.strip(), cwd=repo)

    shallow = env.workspace / 'shallow'
    git('clone', '-q', '--depth=1', f'file://{repo.as_posix()}', str(shallow), cwd=env.workspace)
    assert_left_to_git(['rev-parse', 'HEAD'], shallow)


def test_a_linked_worktree(repo, env):
    tree = env.workspace / 'tree'
    git('worktree', 'add', '-q', str(tree), cwd=repo)
    assert_like_git(['rev-parse', 'HEAD'], tree)
    assert_left_to_git(['rev-parse', '--git-dir'], tree)


def test_inside_the_git_dir(repo):
    assert_left_to_git(['rev-parse', '--show-prefix'], repo / '.git')


@pytest.mark.skipif(os.name == 'nt', reason='symlinks need privileges on Windows')
def test_through_a_symlink(repo, env):
    link = env.workspace / 'link'
    link.symlink_to(repo, target_is_directory=True)
    assert_like_git(['rev-parse', '--show-prefix'], link / 'dir')


def test_a_bare_repository(repo, env):
    bare = env.workspace / 'bare.git'
    git('clone', '-q', '--bare', str(repo), str(bare), cwd=env.workspace)
    assert_left_to_git(['rev-parse', '--show-prefix'], bare)
    assert_like_git(['ls-tree', '-r', 'HEAD'], bare)


@pytest.mark.skipif(
    not sys.platform.startswith('linux'),
    reason='libgit2 uses the TLS of the system on macOS and Windows, and pygit2 tolerates that it takes no CA paths',
)
def test_imports_where_python_knows_no_ca_certificates(env):
    """As a binary frozen on one distro does on another: pygit2 alone fails to import there."""
    nowhere = str(env.tmp / 'nowhere')
    environment = {**os.environ, 'SSL_CERT_FILE': nowhere, 'SSL_CERT_DIR': nowhere}
    bare = subprocess.run([sys.executable, '-c', 'import pygit2'], env=environment, capture_output=True, check=False)
    assert bare.returncode != 0
    check = "import os, git_nested.fastgit; assert os.environ['SSL_CERT_DIR'] == os.environ['SSL_CERT_FILE']"
    subprocess.run([sys.executable, '-c', check], env=environment, check=True)


def test_cert_locations_are_restored(monkeypatch):
    # what Python reports when neither CA location exists (its stubs allow no None)
    nothing = SimpleNamespace(cafile=None, capath=None, openssl_capath_env='SSL_CERT_DIR')
    monkeypatch.setattr(ssl, 'get_default_verify_paths', lambda: nothing)
    monkeypatch.delenv('SSL_CERT_DIR', raising=False)
    with fastgit.usable_cert_locations():
        assert Path(os.environ['SSL_CERT_DIR']).is_dir()
    assert 'SSL_CERT_DIR' not in os.environ
    monkeypatch.setenv('SSL_CERT_DIR', 'mine')
    with fastgit.usable_cert_locations():
        pass
    assert os.environ['SSL_CERT_DIR'] == 'mine'


def test_cert_locations_python_knows_are_left_alone(monkeypatch):
    known = SimpleNamespace(cafile=None, capath=str(Path.cwd()), openssl_capath_env='SSL_CERT_DIR')
    monkeypatch.setattr(ssl, 'get_default_verify_paths', lambda: known)
    monkeypatch.delenv('SSL_CERT_DIR', raising=False)
    with fastgit.usable_cert_locations():
        assert 'SSL_CERT_DIR' not in os.environ


def test_git_answers_when_pygit2_cannot_be_loaded(repo, monkeypatch):
    monkeypatch.delattr(git_nested, 'fastgit')
    monkeypatch.setitem(sys.modules, 'git_nested.fastgit', None)
    git_module._fastgit.cache_clear()
    try:
        assert git_module._fastgit() is None
        head = GitRunner().check_output(['rev-parse', 'HEAD'], cwd=repo)
    finally:
        git_module._fastgit.cache_clear()
    assert head == git('rev-parse', 'HEAD', cwd=repo).stdout.strip()

"""catfile answers exactly what git answers, or leaves the question to git.

Every answer is checked against real git in the same repository. The suite as
a whole covers the shapes git-nested asks most; these cases cover the rest.
"""

import subprocess
from pathlib import Path

import pytest
from conftest import remove_tree

from git_nested.catfile import ObjectLookups, release_all
from git_nested.gitfiles import discover


def git(*args, cwd, check=True):
    # decoded like GitRunner does: git writes UTF-8 whatever the locale (cp1252 on Windows)
    return subprocess.run(
        ['git', *args], cwd=cwd, capture_output=True, text=True, encoding='utf-8', errors='surrogateescape', check=check
    )


@pytest.fixture
def lookups():
    objects = ObjectLookups()
    yield objects
    objects.close()


def ask(lookups: ObjectLookups, args: list[str], cwd: Path):
    layout = discover(cwd)
    return lookups.answer(args, cwd, layout.git_dir, layout.common_dir, layout.at_top)


def assert_like_git(lookups, args: list[str], cwd: Path):
    answer = ask(lookups, args, cwd)
    assert answer is not None, f"no answer for {args}"
    real = git(*args, cwd=cwd, check=False)
    assert answer == (real.returncode, real.stdout), f"{args}: {answer} != {(real.returncode, real.stdout)}"


def assert_left_to_git(lookups, args: list[str], cwd: Path):
    assert ask(lookups, args, cwd) is None, f"{args} should be left to git"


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
    git('tag', '-a', '-m', 'tag', 'v1', cwd=path)
    return path


@pytest.mark.parametrize(
    'args',
    [
        ['rev-parse', 'HEAD'],
        ['rev-parse', 'v1'],
        ['rev-parse', '--verify', 'HEAD^{tree}'],
        ['rev-parse', '-q', '--verify', 'HEAD:dir/file'],
        ['rev-parse', 'HEAD@{0}'],
        ['rev-list', 'v1', '-1'],
        ['rev-list', '-1', 'HEAD'],
        ['cat-file', '-p', 'HEAD:dir/file'],
        ['cat-file', '-p', 'HEAD'],
        ['cat-file', '-p', 'v1'],
        ['cat-file', '-t', 'v1'],
        ['cat-file', '-e', 'HEAD:top'],
        ['show', 'HEAD:top'],
        ['ls-tree', 'HEAD'],
        ['ls-tree', '-r', 'HEAD'],
        ['ls-tree', '-r', '-z', '--name-only', 'v1'],
        ['ls-tree', '-r', '--name-only', 'HEAD'],
    ],
)
def test_answers_like_git(lookups, repo, args):
    assert_like_git(lookups, args, repo)


@pytest.mark.parametrize(
    'args',
    [
        ['rev-parse', 'refs/heads/none'],  # missing: git decides
        ['rev-parse', '-q', '--verify', 'refs/heads/none'],
        ['rev-parse', '0' * 40],  # git takes a full id without looking it up
        ['rev-parse', 'top'],  # a file of that name makes git call it ambiguous
        ['rev-parse', '--short', 'HEAD'],
        ['rev-parse', 'HEAD~1..HEAD'],
        ['rev-parse', ':top'],  # the index, which a long-running process would not read again
        ['rev-parse', ' HEAD'],
        ['rev-parse', 'HEAD', 'HEAD'],
        ['rev-list', 'HEAD'],
        ['rev-list', 'HEAD^{tree}', '-1'],
        ['cat-file', '-p', 'HEAD^{tree}'],
        ['cat-file', '-s', 'HEAD'],
        ['cat-file', '-e', 'HEAD:none'],
        ['show', 'HEAD'],
        ['show', 'HEAD:dir'],
        ['ls-tree', 'HEAD', 'HEAD'],
        ['ls-tree', '--long', 'HEAD'],
        ['merge-base', 'HEAD', 'HEAD'],
        [],
    ],
)
def test_leaves_to_git(lookups, repo, args):
    assert_left_to_git(lookups, args, repo)


def test_ls_tree_from_a_subdirectory(lookups, repo):
    assert_left_to_git(lookups, ['ls-tree', 'HEAD'], repo / 'dir')
    assert_like_git(lookups, ['ls-tree', '--full-tree', 'HEAD'], repo / 'dir')


def test_ls_tree_leaves_quoted_paths_to_git(lookups, repo):
    (repo / 'späß').write_text('x')
    git('add', '.', cwd=repo)
    git('commit', '-q', '-m', 'quoted', cwd=repo)
    assert_left_to_git(lookups, ['ls-tree', 'HEAD'], repo)
    assert_like_git(lookups, ['ls-tree', '-z', 'HEAD'], repo)


def test_sees_what_git_writes_meanwhile(lookups, repo):
    """The process lives across git commands that write: refs, new objects and FETCH_HEAD."""
    assert_like_git(lookups, ['rev-parse', 'HEAD'], repo)
    (repo / 'top').write_text('changed\n')
    git('commit', '-q', '-am', 'second', cwd=repo)
    assert_like_git(lookups, ['rev-parse', 'HEAD'], repo)
    assert_like_git(lookups, ['show', 'HEAD:top'], repo)
    git('pack-refs', '--all', cwd=repo)
    git('commit', '-q', '--allow-empty', '-m', 'third', cwd=repo)
    git('gc', '-q', cwd=repo)
    assert_like_git(lookups, ['rev-list', 'HEAD', '-1'], repo)
    git('fetch', '-q', str(repo), 'HEAD', cwd=repo)
    assert_like_git(lookups, ['rev-parse', 'FETCH_HEAD^0'], repo)


def test_a_repository_replaced_at_the_same_path(lookups, repo, env):
    assert_like_git(lookups, ['rev-parse', 'HEAD'], repo)
    # as git-nested does before it deletes a directory: Windows keeps open files
    release_all()
    remove_tree(repo)
    git('init', '-q', str(repo), cwd=env.workspace)
    (repo / 'other').write_text('other\n')
    git('add', '.', cwd=repo)
    git('commit', '-q', '-m', 'other', cwd=repo)
    assert_like_git(lookups, ['rev-parse', 'HEAD'], repo)
    assert_like_git(lookups, ['ls-tree', 'HEAD'], repo)


def test_a_vanished_repository(lookups, repo):
    layout = discover(repo)
    assert_like_git(lookups, ['rev-parse', 'HEAD'], repo)
    gone = repo.parent / 'gone'
    release_all()
    repo.rename(gone)
    assert lookups.answer(['rev-parse', 'HEAD'], repo, layout.git_dir, layout.common_dir, True) is None
    assert lookups.answer(['rev-parse', 'HEAD'], repo, layout.git_dir, layout.common_dir, True) is None


def test_relative_paths_are_left_to_git(lookups, repo):
    """The process runs elsewhere, so it cannot resolve a path relative to the current directory."""
    assert_left_to_git(lookups, ['show', 'HEAD:./top'], repo)
    assert_left_to_git(lookups, ['show', 'HEAD:../top'], repo / 'dir')

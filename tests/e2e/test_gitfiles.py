"""gitfiles answers exactly what git answers, or leaves the question to git.

Every answer is checked against real git in the same directory. The suite as
a whole covers the shapes git-nested asks most; these cases cover the rest:
the layouts in which gitfiles must hand over to git.
"""

import os
import subprocess
from pathlib import Path

import pytest

from git_nested.gitfiles import LocalAnswers


def git(*args, cwd, check=True):
    # decoded like GitRunner does: git writes UTF-8 whatever the locale (cp1252 on Windows)
    return subprocess.run(
        ['git', *args], cwd=cwd, capture_output=True, text=True, encoding='utf-8', errors='surrogateescape', check=check
    )


def ask(args: list[str], cwd: Path, accepted: Path | None = None):
    """Ask in `cwd`, once git has answered something in `accepted` (default: `cwd`)."""
    answers = LocalAnswers()
    answers.accepted(accepted or cwd)
    return answers.answer(args, cwd)


def assert_like_git(args: list[str], cwd: Path):
    answer = ask(args, cwd)
    assert answer is not None, f"no answer for {args}"
    real = git(*args, cwd=cwd, check=False)
    assert answer == (real.returncode, real.stdout), f"{args}: {answer} != {(real.returncode, real.stdout)}"


def assert_left_to_git(args: list[str], cwd: Path, accepted: Path | None = None):
    assert ask(args, cwd, accepted) is None, f"{args} should be left to git"


@pytest.fixture
def repo(env):
    env.workspace.mkdir(exist_ok=True)
    path = env.workspace / 'repo'
    git('init', '-q', str(path), cwd=env.workspace)
    (path / 'dir').mkdir()
    (path / 'dir' / 'file').write_text('x')
    git('add', '.', cwd=path)
    git('commit', '-q', '-m', 'first', cwd=path)
    return path


@pytest.mark.parametrize(
    'args',
    [
        ['rev-parse', '--show-prefix'],
        ['rev-parse', '--git-dir'],
        ['rev-parse', '--git-common-dir'],
        ['rev-parse', '--git-dir', '--is-inside-work-tree'],
        ['rev-parse', '--git-dir', '--git-common-dir'],
        ['symbolic-ref', '--short', '-q', 'HEAD'],
        ['symbolic-ref', '--short', '--quiet', 'HEAD'],
    ],
)
def test_answers_like_git(repo, args):
    assert_like_git(args, repo)


def test_in_a_subdirectory(repo):
    assert_like_git(['rev-parse', '--show-prefix'], repo / 'dir')
    assert_left_to_git(['rev-parse', '--git-dir'], repo / 'dir')


@pytest.mark.parametrize(
    'args',
    [
        ['rev-parse', 'HEAD'],
        ['rev-parse', '--show-toplevel'],
        ['rev-parse', '--git-dir', '--show-toplevel'],
        ['rev-parse'],
        ['symbolic-ref', 'HEAD'],
        ['log'],
        [],
    ],
)
def test_leaves_other_questions_to_git(repo, args):
    assert_left_to_git(args, repo)


def test_only_once_git_accepted_the_repository(repo, env):
    assert_left_to_git(['rev-parse', '--git-dir'], repo, accepted=env.tmp)


def test_symbolic_ref(repo):
    args = ['symbolic-ref', '--short', '-q', 'HEAD']
    branch = git('symbolic-ref', '--short', 'HEAD', cwd=repo).stdout.strip()
    # a tag of the same name makes git print heads/<name>, loose or packed
    git('tag', branch, cwd=repo)
    assert_left_to_git(args, repo)
    git('pack-refs', '--all', cwd=repo)
    assert_left_to_git(args, repo)
    git('tag', '-d', branch, cwd=repo)
    assert_like_git(args, repo)
    git('checkout', '-q', '--detach', cwd=repo)
    assert_like_git(args, repo)
    git('symbolic-ref', 'HEAD', 'refs/remotes/x', cwd=repo)
    assert_left_to_git(args, repo)


def test_a_linked_worktree(repo, env):
    tree = env.workspace / 'tree'
    git('worktree', 'add', '-q', str(tree), cwd=repo)
    assert_like_git(['symbolic-ref', '--short', '-q', 'HEAD'], tree)
    assert_like_git(['rev-parse', '--show-prefix'], tree)
    # the git dir is not ./.git there
    assert_left_to_git(['rev-parse', '--git-dir'], tree)


def test_a_git_dir_elsewhere_is_left_to_git(repo, env):
    tree = env.workspace / 'tree'
    git('worktree', 'add', '-q', str(tree), cwd=repo)
    git_dir = Path(git('rev-parse', '--absolute-git-dir', cwd=tree).stdout.strip())
    moved = env.workspace / 'moved'
    git_dir.rename(moved)
    # git makes the .git file hidden on Windows, which refuses to overwrite a hidden file
    (tree / '.git').unlink()
    (tree / '.git').write_text(f'gitdir: {moved.as_posix()}\n')
    assert_left_to_git(['symbolic-ref', '--short', '-q', 'HEAD'], tree)


def test_a_broken_git_file_is_left_to_git(env):
    env.workspace.mkdir(exist_ok=True)
    (env.workspace / '.git').write_text('nonsense\n')
    assert_left_to_git(['rev-parse', '--show-prefix'], env.workspace)


@pytest.mark.parametrize(
    ('key', 'value'),
    [
        ('core.worktree', '/elsewhere'),
        ('core.bare', 'true'),
        ('include.path', 'other'),
        ('extensions.worktreeConfig', 'true'),
    ],
)
def test_config_that_moves_things_is_left_to_git(repo, key, value):
    git('config', key, value, cwd=repo)
    assert_left_to_git(['rev-parse', '--show-prefix'], repo)


def test_inside_the_git_dir_and_in_a_bare_repository(repo, env):
    assert_left_to_git(['rev-parse', '--show-prefix'], repo / '.git' / 'refs')
    bare = env.workspace / 'bare.git'
    git('clone', '-q', '--bare', str(repo), str(bare), cwd=env.workspace)
    assert_left_to_git(['symbolic-ref', '--short', '-q', 'HEAD'], bare)


def test_outside_any_repository(tmp_path):
    assert_left_to_git(['rev-parse', '--show-prefix'], Path(tmp_path.anchor))


@pytest.mark.parametrize('name', ['GIT_DIR', 'GIT_WORK_TREE', 'GIT_CONFIG_PARAMETERS'])
def test_an_environment_that_moves_things_is_left_to_git(repo, monkeypatch, name):
    monkeypatch.setenv(name, 'x')
    assert_left_to_git(['rev-parse', '--show-prefix'], repo)


def test_git_config_count_is_left_to_git(repo, monkeypatch):
    monkeypatch.setenv('GIT_CONFIG_COUNT', '1')
    assert_left_to_git(['rev-parse', '--show-prefix'], repo)


def test_forget(repo):
    answers = LocalAnswers()
    answers.accepted(repo)
    answers.forget()
    # the repository stays accepted; only the layout is looked up again
    assert answers.answer(['rev-parse', '--git-dir'], repo) == (0, '.git\n')


@pytest.mark.skipif(os.name == 'nt', reason='symlinks need privileges on Windows')
def test_through_a_symlink(repo, env):
    link = env.workspace / 'link'
    link.symlink_to(repo, target_is_directory=True)
    assert_like_git(['rev-parse', '--show-prefix'], link / 'dir')

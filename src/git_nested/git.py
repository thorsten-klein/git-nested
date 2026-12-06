"""Running git as a subprocess."""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path, PurePath
from typing import Any, cast  # kwargs forwarded to subprocess.run, whose own stub types them Any

from . import catfile, gitfiles, output
from .constants import REQUIRED_GIT_VERSION
from .errors import GitNestedError

# The version of each git binary, so it is asked only once per process.
# The test suite runs many commands in one process.
_VERSIONS: dict[str, str] = {}


# Options that make `git ls-files` look at the working tree, not just the index.
_LS_FILES_WORKTREE_OPTIONS = frozenset({
    '-o',
    '--others',
    '-m',
    '--modified',
    '-d',
    '--deleted',
    '-k',
    '--killed',
    '--eol',
    '-t',
    '-v',
    '-f',
})


def _is_read_only(args: list[str]) -> bool:
    """Whether `git <args>` only reads state that git alone changes.

    That is objects, refs, the index and the repository's config -- never the
    working tree, which git-nested also writes to directly. While no other git
    command runs in between, such a command gives the same answer every time.
    """
    command, options = args[0], args[1:]
    if command in ('rev-parse', 'cat-file', 'ls-tree', 'merge-base', 'rev-list', 'show', 'write-tree'):
        return True
    if command == 'symbolic-ref':
        # one operand reads the ref; a second one would set it
        return len([option for option in options if not option.startswith('-')]) == 1
    if command == 'ls-files':
        return not _LS_FILES_WORKTREE_OPTIONS & set(options)
    if command in ('diff', 'diff-index'):
        # without --cached they compare against the working tree
        return '--cached' in options
    if command == 'config':
        # a file other than stdin can be rewritten by git-nested itself
        reads = {'--get', '--get-all', '--get-regexp', '--list', '-l'} & set(options)
        files = [options[i + 1] for i, option in enumerate(options[:-1]) if option in ('-f', '--file')]
        return bool(reads) and all(file == '-' for file in files) and not any(o.startswith('--file=') for o in options)
    return False


class GitRunner:
    """Simplified git command execution."""

    def __init__(self) -> None:
        """Start with nothing cached."""
        # Answers of read-only git commands (see _is_read_only), dropped as
        # soon as any other git command runs. Starting git is the bulk of
        # what git-nested costs -- far more on Windows and macOS than on
        # Linux -- and one command often asks the same question many times.
        self._answers: dict[tuple[object, ...], subprocess.CompletedProcess] = {}
        # Answers that need no git at all, see gitfiles.
        self._local = gitfiles.LocalAnswers()
        # Object lookups through long-running cat-file processes, see catfile.
        self._objects = catfile.ObjectLookups()

    def close(self) -> None:
        """End the cat-file processes this runner started."""
        self._objects.close()

    def forget(self) -> None:
        """Drop all cached answers, for when something besides this runner changed the repository."""
        self._answers.clear()
        self._local.forget()

    def run(self, args: Sequence[str | Path], may_fail: bool = False, **kwargs: Any) -> subprocess.CompletedProcess:  # noqa: ANN401
        """Run git command."""
        # as_posix(): git takes forward slashes on every OS, and a Windows
        # Path would otherwise reach it with backslashes
        cmd = ['git'] + [arg.as_posix() if isinstance(arg, PurePath) else str(arg) for arg in args]
        key = self._cache_key(cmd[1:], kwargs)
        if key is None:
            self.forget()
        elif key in self._answers:
            return self._checked(cmd, self._answers[key], may_fail)
        elif (local := self._answer_locally(cmd, key, may_fail)) is not None:
            return local
        output.trace(' '.join(cmd))
        # git writes paths and messages as UTF-8, whatever the locale (cp1252 on
        # Windows). surrogateescape keeps paths that are not UTF-8 intact.
        # stderr=None lets git's stderr through to the terminal
        kwargs.setdefault('stderr', subprocess.PIPE)
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            errors='surrogateescape',
            check=False,
            **kwargs,
        )
        if key is not None:
            self._answers[key] = result
            if result.returncode == 0:
                self._local.accepted(cast('Path', key[0]))
        return self._checked(cmd, result, may_fail)

    def _answer_locally(
        self, cmd: list[str], key: tuple[object, ...], may_fail: bool
    ) -> subprocess.CompletedProcess | None:
        """The answer of a read-only command without starting git, if gitfiles has one.

        Not for a failure that is not allowed: git runs then, so that its own
        error message reaches the user.
        """
        cwd, _, stdin, env = key
        if stdin is not None or env is not None:
            return None
        answer = self._local.answer(cmd[1:], cast('Path', cwd)) or self._lookup_object(cmd[1:], cast('Path', cwd))
        if answer is None or (answer[0] != 0 and not may_fail):
            return None
        output.trace(f"{' '.join(cmd)} (answered without git)")
        result = subprocess.CompletedProcess(cmd, answer[0], answer[1], '')
        self._answers[key] = result
        return result

    def _lookup_object(self, args: list[str], cwd: Path) -> tuple[int, str] | None:
        """The answer to a question about objects from a cat-file process, in a repository git accepted."""
        layout = self._local.accepted_layout(cwd)
        if layout is None:
            return None
        return self._objects.answer(args, cwd, layout.git_dir, layout.common_dir, layout.at_top)

    @staticmethod
    def _checked(cmd: list[str], result: subprocess.CompletedProcess, may_fail: bool) -> subprocess.CompletedProcess:
        """Return `result`, or raise if the command failed and that is not allowed."""
        if result.returncode != 0 and not may_fail:
            raise GitNestedError(f"command failed: {' '.join(cmd)}\n{result.stderr or ''}")
        return result

    @staticmethod
    def _cache_key(args: list[str], kwargs: dict[str, Any]) -> tuple[object, ...] | None:
        """What identifies the answer of `git <args>`, or None if it must not be cached.

        Everything that can change the answer is part of it: the directory,
        the stdin and the environment (a temporary GIT_INDEX_FILE, say).
        """
        if not args or set(kwargs) - {'cwd', 'input', 'env'} or not _is_read_only(args):
            return None
        cwd = Path(kwargs.get('cwd') or Path.cwd()).absolute()
        env = kwargs.get('env')
        return (cwd, tuple(args), kwargs.get('input'), tuple(sorted(env.items())) if env else None)

    def network(self, args: list[str], what: str, may_fail: bool = False) -> subprocess.CompletedProcess:
        """Run a git command that contacts a remote, saying `what` first.

        In a terminal, fetch and push show git's own progress.
        """
        output.network(what)
        if not (output.interactive() and args[0] in ('fetch', 'push')):
            return self.run(args, may_fail)
        progress = [args[0], '--progress', *(arg for arg in args[1:] if arg != '--quiet')]
        return self.run(progress, may_fail, stderr=None)

    def check_output(self, args: Sequence[str | Path], may_fail: bool = False, **kwargs: Any) -> str:  # noqa: ANN401
        """Run git command and return its stripped stdout."""
        result = self.run(args=args, may_fail=may_fail, **kwargs)
        return result.stdout.strip()

    def cached_output(self, args: Sequence[str]) -> str:
        """check_output, but git is asked only once per directory.

        Only for answers that do not change while a command runs.
        """
        cache: dict[tuple[Path, tuple[str, ...]], str] = self.__dict__.setdefault('_cache', {})
        key = (Path.cwd(), tuple(args))
        if key not in cache:
            cache[key] = self.check_output(args)
        return cache[key]

    def is_tracked(self, path: Path) -> bool:
        """Check if given path is tracked by git.

        'git ls-files' exits 0 regardless of whether it matched anything, so the presence
        of output -- not the exit code -- is what actually answers the question.
        """
        result = self.run(['ls-files', '--', path], may_fail=True)
        return bool(result.stdout.strip())

    def rev_exists(self, rev: str) -> bool:
        """Check if revision exists."""
        result = self.run(['rev-list', rev, '-1'], may_fail=True)
        return result.returncode == 0

    def branch_exists(self, branch: str) -> bool:
        """Check if branch exists."""
        return self.rev_exists(f'refs/heads/{branch}')

    def commit_in_rev_list(self, commit: str, list_head: str) -> bool:
        """Check if commit is in rev-list (i.e., is an ancestor)."""
        result = self.run(['merge-base', '--is-ancestor', commit, list_head], may_fail=True)
        return result.returncode == 0

    def check(self) -> None:
        """Check that environment is suitable."""
        path = shutil.which('git')
        if not path:
            raise GitNestedError("git is not on PATH")
        version = _VERSIONS.get(path) or self.get_version()

        def version_tuple(v: str) -> tuple[int, ...]:
            return tuple(map(int, (v.split("."))))

        if version_tuple(version) < version_tuple(REQUIRED_GIT_VERSION):
            raise GitNestedError(f"git {REQUIRED_GIT_VERSION} or newer is required, but this is {version}")
        _VERSIONS[path] = version

    def get_version(self) -> str:
        """Return the installed git version string (e.g. '2.43.0')."""
        git_version = self.check_output(['--version'])
        # Bounded digit groups (rather than unbounded `\d+`) keep this linear: an
        # unbounded run of digits with no dot would otherwise make re.search()
        # backtrack quadratically while probing every start position.
        m = re.search(r'(\d{1,6}\.\d{1,6}\.\d{1,6})', git_version)
        if not m:
            raise GitNestedError("can't parse the version git reports")
        return m.group(1)

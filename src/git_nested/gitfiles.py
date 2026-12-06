"""Answering where-is-what questions from the repository's files, without starting git.

Starting git costs ~15 ms on Windows and ~6 ms on macOS before git does any
work, and every git-nested command asks a few questions git answers from
nothing but paths and one small file: `rev-parse --show-prefix`,
`rev-parse --git-dir` and its friends, `symbolic-ref --short -q HEAD`. Those
are answered here.

Only in plain layouts, and only where the answer is sure to be git's.
Anything else is left to git: an environment that changes how git finds a
repository (GIT_DIR, GIT_WORK_TREE, ...), a config that moves the working
tree or the refs (core.worktree, core.bare, reftable, includes), a .git file
or a git dir anywhere but where git puts it, and any repository git itself
has not yet accepted during this command -- so git's own checks (ownership,
safe.directory, a broken .git) still decide whether a repository is usable.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

# (exit code, stdout)
Answer = tuple[int, str]

# Any of these changes where git finds the repository or what it reads in it.
_LAYOUT_ENV = (
    'GIT_DIR',
    'GIT_WORK_TREE',
    'GIT_COMMON_DIR',
    'GIT_CEILING_DIRECTORIES',
    'GIT_DISCOVERY_ACROSS_FILESYSTEM',
    'GIT_NAMESPACE',
    'GIT_CONFIG',
    'GIT_CONFIG_PARAMETERS',
)
# Config that moves the working tree, the git dir or the refs, or pulls in
# more config from elsewhere.
_LAYOUT_CONFIG = re.compile(
    r'^\s*(worktree|refstorage|worktreeconfig)\s*=|^\s*bare\s*=\s*(true|yes|on|1)\s*$|^\s*\[\s*include',
    re.IGNORECASE | re.MULTILINE,
)


class _LeaveToGit(Exception):
    """git has to answer this one itself."""


def _require(condition: object) -> None:
    if not condition:
        raise _LeaveToGit


def _enabled() -> bool:
    return not any(name in os.environ for name in _LAYOUT_ENV) and os.environ.get('GIT_CONFIG_COUNT', '0') in ('', '0')


def _is_git_dir(path: Path) -> bool:
    return (path / 'HEAD').is_file() and ((path / 'objects').is_dir() or (path / 'commondir').is_file())


@dataclass(frozen=True)
class Layout:
    """Where git finds things for commands run in `cwd`."""

    cwd: Path
    top: Path
    git_dir: Path
    common_dir: Path

    @property
    def at_top(self) -> bool:
        """Whether git runs in the top directory of a main working tree."""
        return self.cwd == self.top and self.git_dir == self.top / '.git'


def _git_dir_of(dotgit: Path) -> Path:
    """The git dir a .git entry stands for."""
    if dotgit.is_dir():
        return dotgit
    text = dotgit.read_text(encoding='utf-8').strip()
    _require(text.startswith('gitdir: '))
    return Path(os.path.realpath(dotgit.parent / text.removeprefix('gitdir: ')))


def _common_dir_of(git_dir: Path) -> Path:
    """The directory all worktrees share; git puts a linked one's git dir at <it>/worktrees/<name>."""
    if not (git_dir / 'commondir').is_file():
        return git_dir
    _require(git_dir.parent.name == 'worktrees')
    return git_dir.parent.parent


def discover(cwd: Path) -> Layout:
    """Find the repository git would find from `cwd`. Raises _LeaveToGit for anything unusual."""
    real = Path(os.path.realpath(cwd))
    device = real.stat().st_dev
    for directory in (real, *real.parents):
        # git stops at a file system boundary
        _require(directory.stat().st_dev == device)
        dotgit = directory / '.git'
        if dotgit.exists():
            break
        # inside a git dir, or a bare repository
        _require(not _is_git_dir(directory))
    else:
        raise _LeaveToGit
    git_dir = _git_dir_of(dotgit)
    _require(_is_git_dir(git_dir))
    common_dir = _common_dir_of(git_dir)
    config = common_dir / 'config'
    _require(not config.is_file() or not _LAYOUT_CONFIG.search(config.read_text(encoding='utf-8', errors='replace')))
    return Layout(real, directory, git_dir, common_dir)


def _git_dir_queries(layout: Layout, args: list[str]) -> Answer:
    answers = {'--git-dir': '.git', '--git-common-dir': '.git', '--is-inside-work-tree': 'true'}
    _require(layout.at_top and (layout.top / '.git').is_dir() and all(arg in answers for arg in args))
    return 0, ''.join(f'{answers[arg]}\n' for arg in args)


def _show_prefix(layout: Layout) -> Answer:
    if layout.cwd == layout.top:
        return 0, '\n'
    _require(layout.git_dir != layout.cwd and layout.git_dir not in layout.cwd.parents)
    return 0, f'{layout.cwd.relative_to(layout.top).as_posix()}/\n'


def _rev_parse(layout: Layout, args: list[str]) -> Answer:
    if args == ['--show-prefix']:
        return _show_prefix(layout)
    _require(args and args[0] in ('--git-dir', '--git-common-dir'))
    return _git_dir_queries(layout, args)


def _ref_exists(layout: Layout, name: str) -> bool:
    """Whether a ref (or a file git would read as one) of that name exists."""
    if (layout.git_dir / name).exists() or (layout.common_dir / name).exists():
        return True
    packed = layout.common_dir / 'packed-refs'
    return packed.is_file() and f' {name}\n' in packed.read_text(encoding='utf-8', errors='replace')


def _symbolic_ref(layout: Layout, args: list[str]) -> Answer:
    _require(sorted(args) in (sorted(['--short', '-q', 'HEAD']), sorted(['--short', '--quiet', 'HEAD'])))
    head = layout.git_dir / 'HEAD'
    _require(not head.is_symlink())
    text = head.read_text(encoding='utf-8').strip()
    if not text.startswith('ref:'):
        return 1, ''
    target = text.removeprefix('ref:').strip()
    _require(target.startswith('refs/heads/'))
    short = target.removeprefix('refs/heads/')
    # git prints heads/<name> when a ref git looks up first has that name too
    _require(not any(_ref_exists(layout, name) for name in (short, f'refs/{short}', f'refs/tags/{short}')))
    return 0, f'{short}\n'


_HANDLERS: dict[str, Callable[[Layout, list[str]], Answer]] = {
    'rev-parse': _rev_parse,
    'symbolic-ref': _symbolic_ref,
}

_LEAVE = (_LeaveToGit, OSError, ValueError, UnicodeError)


class LocalAnswers:
    """The answers for one git-nested command: what it found, and which repositories git accepted."""

    def __init__(self) -> None:
        """Start knowing nothing."""
        self._layouts: dict[Path, Layout | None] = {}
        self._accepted: set[Path] = set()

    def forget(self) -> None:
        """Forget the layouts found so far: a git command may have created or moved a repository."""
        self._layouts.clear()

    def _layout(self, cwd: Path) -> Layout | None:
        if cwd not in self._layouts:
            try:
                self._layouts[cwd] = discover(cwd) if _enabled() else None
            except _LEAVE:
                self._layouts[cwd] = None
        return self._layouts[cwd]

    def accepted(self, cwd: Path) -> None:
        """Note that git just answered a question about the repository of `cwd`, so it accepts it."""
        layout = self._layout(cwd)
        if layout is not None:
            self._accepted.add(layout.git_dir)

    def accepted_layout(self, cwd: Path) -> Layout | None:
        """The layout of the repository of `cwd`, if git accepted that repository."""
        layout = self._layout(cwd)
        return layout if layout is not None and layout.git_dir in self._accepted else None

    def answer(self, args: list[str], cwd: Path) -> Answer | None:
        """(exit code, stdout) of `git <args>` in `cwd`, or None to run git for it."""
        handler = _HANDLERS.get(args[0]) if args else None
        if handler is None:
            return None
        layout = self.accepted_layout(cwd)
        if layout is None:
            return None
        try:
            return handler(layout, args[1:])
        except _LEAVE:
            return None

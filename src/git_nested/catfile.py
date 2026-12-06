"""Looking up objects through one long-running `git cat-file --batch`.

Most of the read-only questions git-nested asks are about objects: what does
this rev name, what type is it, what is in this blob or tree. Starting git
for each costs ~15 ms on Windows and ~6 ms on macOS before git does any work.
Here one `git cat-file --batch` per repository answers all of them for the
whole git-nested command, so git itself still resolves every name -- reflogs,
replace refs, FETCH_HEAD, all of it -- with exactly git's semantics.

It may live across git commands that write, because what it answers from it
reads afresh: loose refs and FETCH_HEAD on every lookup, packed-refs whenever
the file changed, and a pack git does not know yet on a miss. Two things are
left to the caller to run git for: an object reported missing (it may only
be missing to this process), and every question about a repository that was
replaced at the same path since the process started -- that one is
restarted.
"""

from __future__ import annotations

import os
import string
import subprocess
import tempfile
import weakref
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO, cast

# (exit code, stdout)
Answer = tuple[int, str]

_TREE = 0o040000
_GITLINK = 0o160000
# Characters git prints unquoted in a path when -z is not given.
_PLAIN_PATH = frozenset(string.ascii_letters + string.digits + ' !#$%&\'()*+,-./:;<=>?@[]^_`{|}~')


class _LeaveToGit(Exception):
    """git has to answer this one itself."""


def _require(condition: object) -> None:
    if not condition:
        raise _LeaveToGit


@dataclass(frozen=True)
class Object:
    """An object cat-file found."""

    oid: str
    kind: str
    data: bytes


def _shut_down(process: subprocess.Popen[bytes]) -> None:
    """End a cat-file process: closing its stdin is its signal to exit."""
    for stream in (process.stdin, process.stdout):
        if stream:
            stream.close()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover -- cat-file exits as soon as its stdin closes
        process.kill()
        process.wait()


def _identity(git_dir: Path, common_dir: Path) -> tuple[int, ...]:
    """What changes when a repository is replaced by another one at the same path."""
    stats = [git_dir.stat(), (common_dir / 'objects').stat()]
    return tuple(value for stat in stats for value in (stat.st_dev, stat.st_ino))


# Every running process, so that all can be ended before a directory is deleted.
_RUNNING: weakref.WeakSet[_Batch] = weakref.WeakSet()


def release_all() -> None:
    """End every cat-file process before deleting a directory; they start again on the next lookup.

    On Windows a file a process has open (a pack, say) cannot be deleted.
    """
    for batch in list(_RUNNING):
        batch.close()


class _Batch:
    """One `git cat-file --batch` for the repository of `git_dir`."""

    def __init__(self, git_dir: Path, identity: tuple[int, ...]) -> None:
        self.identity = identity
        # Run outside of every working tree: on Windows a process holds on to
        # its directory, which then cannot be deleted -- and git-nested
        # deletes the temporary worktrees it works in.
        self.process = subprocess.Popen(
            ['git', f'--git-dir={git_dir.as_posix()}', 'cat-file', '--batch'],
            cwd=tempfile.gettempdir(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._finalizer = weakref.finalize(self, _shut_down, self.process)
        _RUNNING.add(self)

    @property
    def alive(self) -> bool:
        return self._finalizer.alive and self.process.poll() is None

    def close(self) -> None:
        self._finalizer()

    def lookup(self, name: str) -> Object | None:
        """The object `name` names, None if cat-file reports it missing."""
        # both are pipes, see __init__
        stdin, stdout = cast('IO[bytes]', self.process.stdin), cast('IO[bytes]', self.process.stdout)
        stdin.write(f'{name}\n'.encode('utf-8', 'surrogateescape'))
        stdin.flush()
        header = stdout.readline().decode('utf-8', 'surrogateescape').rstrip('\n')
        if header == f'{name} missing':
            return None
        # '<name> ambiguous', or no answer at all
        _require(header and header != f'{name} ambiguous')
        oid, kind, size = header.split(' ')
        data = stdout.read(int(size))
        _require(len(data) == int(size) and stdout.read(1) == b'\n')
        return Object(oid, kind, data)


def _usable_name(name: str) -> bool:
    """Whether cat-file reads `name` as the same rev the git command would."""
    return (
        bool(name)
        and name == name.strip()
        and not any(c in name for c in '\n\r\t')
        and not name.startswith(('-', ':'))
        # relative to the current directory, which the process does not share
        and ':./' not in name
        and ':../' not in name
        and '..' not in name
    )


@dataclass
class _Context:
    """What one question is asked about."""

    batch: _Batch
    cwd: Path
    at_top: bool

    def find(self, name: str) -> Object:
        """The object `name` names. Raises _LeaveToGit if it is missing or the name unusual."""
        _require(_usable_name(name))
        found = self.batch.lookup(name)
        # missing may mean missing to this process only: git decides
        _require(found)
        return found  # type: ignore[return-value]

    def is_file_too(self, name: str) -> bool:
        """Whether `name` is also a file name, which git would call ambiguous."""
        try:
            return os.path.lexists(self.cwd / name)
        except (OSError, ValueError):  # pragma: no cover -- names the OS cannot even ask about
            return True


def _paths_text(paths: list[str], lines: list[str], zero: bool) -> str:
    """`lines` joined as git prints them, where each one ends in a path of `paths`."""
    if zero:
        return ''.join(f'{line}\0' for line in lines)
    # without -z git quotes unusual paths
    _require(not any(set(path) - _PLAIN_PATH for path in paths))
    return ''.join(f'{line}\n' for line in lines)


def _split_options(args: list[str], allowed: set[str], operands: int) -> tuple[set[str], list[str]]:
    """Options and operands of `args`. Only options in `allowed`, exactly `operands` operands."""
    options = {arg for arg in args if arg.startswith('-')}
    rest = [arg for arg in args if not arg.startswith('-')]
    _require(not options - allowed and len(rest) == operands)
    return options, rest


def _rev_parse(ctx: _Context, args: list[str]) -> Answer:
    options, (rev,) = _split_options(args, {'--verify', '-q', '--quiet'}, 1)
    # without --verify a file of that name makes git call the name ambiguous
    _require('--verify' in options or not (options or ctx.is_file_too(rev)))
    return 0, f'{ctx.find(rev).oid}\n'


def _rev_list(ctx: _Context, args: list[str]) -> Answer:
    _require('-1' in args)
    _, (rev,) = _split_options(args, {'-1'}, 1)
    _require(not ctx.is_file_too(rev))
    return 0, f'{ctx.find(rev + "^{commit}").oid}\n'


def _content(obj: Object) -> Answer:
    return 0, obj.data.decode('utf-8', 'surrogateescape')


def _cat_file(ctx: _Context, args: list[str]) -> Answer:
    _require(len(args) == 2)
    option, rev = args
    obj = ctx.find(rev)
    if option == '-e':
        return 0, ''
    if option == '-t':
        return 0, f'{obj.kind}\n'
    # -p pretty-prints a tree; blobs, commits and tags it prints as they are
    _require(option == '-p' and obj.kind != 'tree')
    return _content(obj)


def _show(ctx: _Context, args: list[str]) -> Answer:
    # only `git show <rev>:<path>` of a blob, which shows the bare content
    _require(len(args) == 1 and ':' in args[0])
    obj = ctx.find(args[0])
    _require(obj.kind == 'blob')
    return _content(obj)


def _raw_entries(tree: Object) -> Iterator[tuple[str, int, str]]:
    """(name, mode, id) of the entries of a raw tree, in git's order."""
    size = len(tree.oid) // 2
    data, at = tree.data, 0
    while at < len(data):
        space, end = data.index(b' ', at), data.index(b'\0', at)
        yield (
            data[space + 1 : end].decode('utf-8', 'surrogateescape'),
            int(data[at:space], 8),
            data[end + 1 : end + 1 + size].hex(),
        )
        at = end + 1 + size


_KINDS = {_TREE: 'tree', _GITLINK: 'commit'}


def _tree_entries(
    ctx: _Context, tree: Object, recursive: bool, prefix: str = ''
) -> Iterator[tuple[str, int, str, str]]:
    """(path, mode, type, id) of the entries of `tree`, in git's order; with `recursive` those of its subtrees instead."""
    for name, mode, oid in _raw_entries(tree):
        path = prefix + name
        if recursive and mode == _TREE:
            yield from _tree_entries(ctx, ctx.find(oid), True, f'{path}/')
        else:
            yield path, mode, _KINDS.get(mode, 'blob'), oid


def _ls_tree(ctx: _Context, args: list[str]) -> Answer:
    options, (rev,) = _split_options(args, {'-r', '-z', '--name-only', '--full-tree'}, 1)
    # inside a subdirectory ls-tree only lists what is below it
    _require('--full-tree' in options or ctx.at_top)
    entries = list(_tree_entries(ctx, ctx.find(rev + '^{tree}'), '-r' in options))
    paths = [path for path, _, _, _ in entries]
    if '--name-only' in options:
        lines = paths
    else:
        lines = [f'{mode:06o} {kind} {oid}\t{path}' for path, mode, kind, oid in entries]
    return 0, _paths_text(paths, lines, '-z' in options)


_HANDLERS: dict[str, Callable[[_Context, list[str]], Answer]] = {
    'rev-parse': _rev_parse,
    'rev-list': _rev_list,
    'cat-file': _cat_file,
    'show': _show,
    'ls-tree': _ls_tree,
}


class ObjectLookups:
    """The cat-file processes of one git-nested command, one per repository asked about."""

    def __init__(self) -> None:
        """Start without any process."""
        self._batches: dict[Path, _Batch] = {}

    def close(self) -> None:
        """End all processes."""
        for batch in self._batches.values():
            batch.close()
        self._batches.clear()

    def _batch(self, git_dir: Path, identity: tuple[int, ...]) -> _Batch:
        batch = self._batches.get(git_dir)
        # another repository at the same path, or ended by release_all
        if batch is None or batch.identity != identity or not batch.alive:
            if batch is not None:
                batch.close()
            batch = self._batches[git_dir] = _Batch(git_dir, identity)
        return batch

    def answer(self, args: list[str], cwd: Path, git_dir: Path, common_dir: Path, at_top: bool) -> Answer | None:
        """(exit code, stdout) of `git <args>` in `cwd`, or None to run git for it."""
        handler = _HANDLERS.get(args[0]) if args else None
        if handler is None:
            return None
        try:
            batch = self._batch(git_dir, _identity(git_dir, common_dir))
            code, text = handler(_Context(batch, cwd, at_top), args[1:])
        except (_LeaveToGit, ValueError):
            return None
        except OSError:
            # the process (or the repository) is gone; a new one next time
            gone = self._batches.pop(git_dir, None)
            if gone is not None:
                gone.close()
            return None
        # what text=True would have made of git's output
        return code, text.replace('\r\n', '\n').replace('\r', '\n')

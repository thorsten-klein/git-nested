"""Answering read-only git queries in-process, through pygit2.

Starting git is the bulk of what git-nested costs: a few milliseconds on
Linux, but 15 ms on Windows and 6 ms on macOS before git has done anything,
and a single command asks dozens of questions. The most frequent questions
-- what does this rev name, what is in this tree or in the index, is this an
ancestor of that, what is this config value -- are answered here from the
repository files directly, without starting a process.

Only exact, known argument shapes are answered, and only where the answer is
certain to be the one git would give. For anything else `answer` returns
None and the caller runs git as usual. That includes every environment that
changes how git finds or reads a repository, every repository feature
libgit2 does not read the way git does (replace refs, shallow history,
includes in config files), and paths that git would print quoted.
"""

from __future__ import annotations

import contextlib
import os
import re
import ssl
import string
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast


@contextlib.contextmanager
def usable_cert_locations() -> Iterator[None]:
    """Make importing pygit2 work where Python knows no CA certificates.

    On import pygit2 hands Python's default CA file and directory to
    libgit2, which fails if neither exists -- as in a binary frozen on one
    distro and run on another, which keeps its CA files elsewhere. Nothing
    here uses libgit2's TLS (git itself does all network access), so for the
    import any existing directory will do. The environment is restored
    afterwards: git and its children must see the user's own.
    """
    paths = ssl.get_default_verify_paths()
    if paths.cafile or paths.capath:
        yield
        return
    saved = os.environ.get(paths.openssl_capath_env)
    os.environ[paths.openssl_capath_env] = str(Path(__file__).parent)
    try:
        yield
    finally:
        if saved is None:
            del os.environ[paths.openssl_capath_env]
        else:
            os.environ[paths.openssl_capath_env] = saved


with usable_cert_locations():
    import pygit2

# (exit code, stdout)
Answer = tuple[int, str]

# Any of these changes which repository git reads, or how it reads it.
_REPOSITORY_ENV = (
    'GIT_DIR',
    'GIT_WORK_TREE',
    'GIT_INDEX_FILE',
    'GIT_OBJECT_DIRECTORY',
    'GIT_ALTERNATE_OBJECT_DIRECTORIES',
    'GIT_COMMON_DIR',
    'GIT_NAMESPACE',
    'GIT_CEILING_DIRECTORIES',
    'GIT_DISCOVERY_ACROSS_FILESYSTEM',
    'GIT_CONFIG',
    'GIT_CONFIG_PARAMETERS',
    'GIT_REPLACE_REF_BASE',
    'GIT_NO_REPLACE_OBJECTS',
    'GIT_SHALLOW_FILE',
    'GIT_GRAFT_FILE',
    'GIT_ICASE_PATHSPECS',
    'GIT_GLOB_PATHSPECS',
    'GIT_NOGLOB_PATHSPECS',
    'GIT_LITERAL_PATHSPECS',
)

_GITLINK = 0o160000
_TREE = 0o040000
_OBJECT_ID = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')
# Characters git prints unquoted in a path when -z is not given.
_PLAIN_PATH = frozenset(string.ascii_letters + string.digits + ' !#$%&\'()*+,-./:;<=>?@[]^_`{|}~')
# Revision syntax this module leaves to git: ranges, reflogs, @{upstream},
# searches by message, and anything that looks like an option.
_UNSUPPORTED_REV = re.compile(r'\.\.|@|:/|\^\{/|^-|^:')
# Pseudo refs such as MERGE_HEAD, which git reads its own way. FETCH_HEAD
# is read here; ORIG_HEAD is an ordinary ref file.
_PSEUDO_REF = re.compile(r'(?!ORIG_HEAD|FETCH_HEAD)[A-Z_]+_HEAD')


class _LeaveToGit(Exception):
    """git has to answer this one itself."""


def _require(condition: object) -> None:
    if not condition:
        raise _LeaveToGit


def enabled() -> bool:
    """Whether in-process answers are possible at all in this environment."""
    if any(name in os.environ for name in _REPOSITORY_ENV):
        return False
    return os.environ.get('GIT_CONFIG_COUNT', '0') in ('', '0')


def _common_dir(git_dir: Path) -> Path:
    """The directory shared by all worktrees of the repository of `git_dir`.

    git puts the git dir of a linked worktree at <common dir>/worktrees/<name>;
    any other layout is left to git.
    """
    if not (git_dir / 'commondir').is_file():
        return git_dir
    _require(git_dir.parent.name == 'worktrees')
    return git_dir.parent.parent


def _has_replace_refs(common: Path) -> bool:
    replace = common / 'refs' / 'replace'
    packed = common / 'packed-refs'
    return (replace.is_dir() and any(replace.iterdir())) or (
        packed.is_file() and b'refs/replace/' in packed.read_bytes()
    )


class Repo:
    """A repository opened for the questions asked from one directory."""

    def __init__(self, cwd: Path) -> None:
        """Open the repository `cwd` is in. Raises _LeaveToGit if there is none or it is unusual."""
        self.cwd = Path(os.path.realpath(cwd))
        found = pygit2.discover_repository(str(self.cwd))
        _require(found)
        self.repository = pygit2.Repository(found)
        self.git_dir = Path(os.path.realpath(self.repository.path))
        workdir = self.repository.workdir
        self.top = Path(os.path.realpath(workdir)) if workdir else None
        self.common_dir = common = _common_dir(self.git_dir)
        # (a reftable repository libgit2 already refuses to open)
        _require(not self.repository.is_shallow)
        _require(not _has_replace_refs(common))

    @property
    def at_top(self) -> bool:
        """Whether git would run in the top directory of a main working tree."""
        return self.top is not None and self.cwd == self.top and self.git_dir == self.top / '.git'

    def _fetch_head(self, rev: str) -> str:
        """`rev` with a leading FETCH_HEAD replaced by the first commit that file lists."""
        rest = rev.removeprefix('FETCH_HEAD')
        if rest == rev or rest[:1] not in ('', '^', '~', ':'):
            return rev
        # libgit2 cannot read FETCH_HEAD as a ref
        fetch_head = self.git_dir / 'FETCH_HEAD'
        first = (
            fetch_head.read_text(encoding='utf-8').split('\n', 1)[0].split('\t', 1)[0] if fetch_head.is_file() else ''
        )
        _require(_OBJECT_ID.fullmatch(first))
        return first + rest

    def resolve(self, rev: str) -> pygit2.Object | None:
        """The object `rev` names, None if it names none."""
        _require(rev and not _UNSUPPORTED_REV.search(rev) and not _PSEUDO_REF.match(rev))
        try:
            return self.repository.revparse_single(self._fetch_head(rev))
        except KeyError:
            return None

    def peeled(self, rev: str, kind: type) -> pygit2.Object | None:
        """The object `rev` names, peeled to `kind`. Raises if it peels to something else."""
        obj = self.resolve(rev)
        return None if obj is None else cast('pygit2.Object', obj.peel(kind))

    def index_entries(self) -> list[tuple[str, int, str]]:
        """(path, mode, id) of every index entry."""
        path = self.git_dir / 'index'
        if not path.exists():
            return []
        index = pygit2.Index(str(path))
        _require(index.conflicts is None)
        return [(entry.path, entry.mode, str(entry.id)) for entry in index]

    def index_has_extended_flags(self) -> bool:
        """Whether entries may be intent-to-add or skip-worktree, which pygit2 does not show.

        git writes index version 2 unless an entry has such a flag (or a
        version is configured), so only a version 2 index is sure not to.
        """
        index = self.git_dir / 'index'
        if not index.exists():
            return False
        with index.open('rb') as f:
            return f.read(8)[4:8] != (2).to_bytes(4, 'big')

    def tree_entries(self, tree: pygit2.Tree, recursive: bool, prefix: str = '') -> Iterator[tuple[str, int, str, str]]:
        """(path, mode, type, id) of the entries of `tree`, in git's order."""
        for entry in tree:
            path = f'{prefix}{entry.name}'
            if recursive and entry.filemode == _TREE:
                yield from self.tree_entries(cast('pygit2.Tree', self.repository[entry.id]), True, f'{path}/')
            else:
                yield path, entry.filemode, entry.type_str, str(entry.id)

    def head_tree(self) -> pygit2.Tree | None:
        """The tree of HEAD, None before the first commit."""
        return None if self.repository.head_is_unborn else self.repository.head.peel(pygit2.Tree)

    def exists_in_worktree(self, name: str) -> bool:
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


def _git_dir_queries(repo: Repo, args: list[str]) -> Answer:
    """--git-dir and friends, asked in the top directory of a main working tree."""
    answers = {'--git-dir': '.git', '--git-common-dir': '.git', '--is-inside-work-tree': 'true'}
    _require(repo.at_top and all(arg in answers for arg in args))
    return 0, ''.join(f'{answers[arg]}\n' for arg in args)


def _show_prefix(repo: Repo) -> Answer:
    top = repo.top
    if top is None:
        raise _LeaveToGit
    if repo.cwd == top:
        return 0, '\n'
    _require(top in repo.cwd.parents and repo.git_dir != repo.cwd and repo.git_dir not in repo.cwd.parents)
    return 0, f'{repo.cwd.relative_to(top).as_posix()}/\n'


def _rev_parse(repo: Repo, args: list[str]) -> Answer:
    if args == ['--show-prefix']:
        return _show_prefix(repo)
    if (args and args[0] == '--git-dir') or args == ['--git-common-dir']:
        return _git_dir_queries(repo, args)
    options, (rev,) = _split_options(args, {'--verify', '-q', '--quiet'}, 1)
    verify = '--verify' in options
    # without --verify a file of that name makes git call the name ambiguous
    _require(verify or not (options or repo.exists_in_worktree(rev)))
    obj = repo.resolve(rev)
    if obj is not None:
        return 0, f'{obj.id}\n'
    _require(verify and options & {'-q', '--quiet'})
    return 1, ''


def _rev_list(repo: Repo, args: list[str]) -> Answer:
    _require('-1' in args)
    _, (rev,) = _split_options(args, {'-1'}, 1)
    _require(not repo.exists_in_worktree(rev))
    commit = repo.peeled(rev, pygit2.Commit)
    _require(commit)
    return 0, f'{commit.id}\n'  # type: ignore[union-attr]


def _merge_base(repo: Repo, args: list[str]) -> Answer:
    _require(len(args) == 3 and args[0] == '--is-ancestor')
    ancestor, descendant = (repo.peeled(rev, pygit2.Commit) for rev in args[1:])
    _require(ancestor and descendant)
    a, d = ancestor.id, descendant.id  # type: ignore[union-attr]
    return (0, '') if a == d or repo.repository.descendant_of(d, a) else (1, '')


def _symbolic_ref(repo: Repo, args: list[str]) -> Answer:
    _require(sorted(args) in (sorted(['--short', '-q', 'HEAD']), sorted(['--short', '--quiet', 'HEAD'])))
    head = repo.repository.lookup_reference('HEAD')
    if head.type != pygit2.enums.ReferenceType.SYMBOLIC:
        return 1, ''
    target = str(head.target)
    _require(target.startswith('refs/heads/'))
    short = target.removeprefix('refs/heads/')
    # git prints heads/<name> when a ref git would look up first has that name too
    # (a name outside refs/ is a file in the git dir; older pygit2 refuses to look one up)
    _require(not (repo.git_dir / short).exists() and not (repo.common_dir / short).exists())
    _require(not any(name in repo.repository.references for name in (f'refs/{short}', f'refs/tags/{short}')))
    return 0, f'{short}\n'


def _blob_text(repo: Repo, rev: str) -> Answer:
    obj = repo.resolve(rev)
    _require(isinstance(obj, pygit2.Blob))
    return 0, obj.data.decode('utf-8', 'surrogateescape')  # type: ignore[union-attr]


def _object_exists(repo: Repo, rev: str) -> Answer:
    if repo.resolve(rev) is not None:
        return 0, ''
    # a missing object is 1, a name that does not resolve at all 128
    return (1, '') if _OBJECT_ID.fullmatch(rev) else (128, '')


def _object_type(repo: Repo, rev: str) -> Answer:
    obj = repo.resolve(rev)
    _require(obj)
    return 0, f'{obj.type_str}\n'  # type: ignore[union-attr]


_CAT_FILE: dict[str, Callable[[Repo, str], Answer]] = {'-p': _blob_text, '-e': _object_exists, '-t': _object_type}


def _cat_file(repo: Repo, args: list[str]) -> Answer:
    _require(len(args) == 2 and args[0] in _CAT_FILE)
    return _CAT_FILE[args[0]](repo, args[1])


def _show(repo: Repo, args: list[str]) -> Answer:
    # only `git show <rev>:<path>` of a blob, which shows the bare content
    _require(len(args) == 1 and ':' in args[0])
    return _blob_text(repo, args[0])


def _matches(path: str, specs: list[str]) -> bool:
    """Whether a plain pathspec in `specs` (relative to the top) takes in `path`."""
    return not specs or any(
        spec in ('', '.') or path == spec or path.startswith(spec if spec.endswith('/') else f'{spec}/')
        for spec in specs
    )


def _pathspecs(args: list[str]) -> list[str]:
    """The pathspecs after `--`, if none of them needs git's matching (magic, globs)."""
    specs = [spec.removeprefix('./') for spec in args]
    _require(not any(spec.startswith(':') or set(spec) & set('*?[\\') or '/../' in f'/{spec}/' for spec in specs))
    return specs


def _ls_files(repo: Repo, args: list[str]) -> Answer:
    _require(repo.at_top)
    dashes = args.index('--') if '--' in args else len(args)
    options = set(args[:dashes])
    _require(len(options) == dashes and options <= {'-s', '-z'})
    specs = _pathspecs(args[dashes + 1 :])
    entries = [entry for entry in repo.index_entries() if _matches(entry[0], specs)]
    paths = [path for path, _, _ in entries]
    lines = [f'{mode:06o} {oid} 0\t{path}' for path, mode, oid in entries] if '-s' in options else paths
    return 0, _paths_text(paths, lines, '-z' in options)


def _ls_tree(repo: Repo, args: list[str]) -> Answer:
    options, (rev,) = _split_options(args, {'-r', '-z', '--name-only', '--full-tree'}, 1)
    # inside a subdirectory ls-tree only lists what is below it
    _require('--full-tree' in options or repo.at_top or (repo.top is None and repo.cwd == repo.git_dir))
    tree = repo.peeled(rev, pygit2.Tree)
    _require(tree)
    entries = list(repo.tree_entries(tree, '-r' in options))  # type: ignore[arg-type]
    paths = [path for path, _, _, _ in entries]
    if '--name-only' in options:
        lines = paths
    else:
        lines = [f'{mode:06o} {kind} {oid}\t{path}' for path, mode, kind, oid in entries]
    return 0, _paths_text(paths, lines, '-z' in options)


def _cached_changes(repo: Repo, tree: pygit2.Tree | None) -> Answer:
    """Exit code of a --quiet diff of the index against `tree`."""
    # an intent-to-add entry does not count as a change of the index
    _require(not repo.index_has_extended_flags())
    ours = {path: (mode, oid) for path, mode, oid in repo.index_entries()}
    theirs = {path: (mode, oid) for path, mode, _, oid in repo.tree_entries(tree, True)} if tree is not None else {}
    changed = {path for path in ours.keys() | theirs.keys() if ours.get(path) != theirs.get(path)}
    # how a submodule change counts depends on --ignore-submodules and its config
    _require(not any(_GITLINK in (ours.get(path, (0,))[0], theirs.get(path, (0,))[0]) for path in changed))
    return (1 if changed else 0), ''


def _diff(repo: Repo, args: list[str]) -> Answer:
    _require({'--cached', '--quiet'} <= set(args) <= {'--cached', '--quiet', '--ignore-submodules'})
    return _cached_changes(repo, repo.head_tree())


def _diff_index(repo: Repo, args: list[str]) -> Answer:
    _require(sorted(args) == sorted(['--quiet', '--cached', '--ignore-submodules', 'HEAD']))
    tree = repo.head_tree()
    _require(tree)
    return _cached_changes(repo, tree)


def _global_config_files() -> list[Path]:
    global_file = os.environ.get('GIT_CONFIG_GLOBAL')
    if global_file is not None:
        return [Path(global_file)]
    home = os.environ.get('HOME') or os.environ.get('USERPROFILE')
    _require(home)
    xdg = os.environ.get('XDG_CONFIG_HOME') or f'{home}/.config'
    return [Path(xdg, 'git', 'config'), Path(str(home), '.gitconfig')]


def _config_files(repo: Repo) -> list[Path]:
    """The config files git reads, lowest priority first."""
    system = os.environ.get('GIT_CONFIG_SYSTEM')
    if os.environ.get('GIT_CONFIG_NOSYSTEM') not in (None, '', '0', 'false'):
        system = os.devnull
    # where git's own system config is depends on how git was built
    _require(system is not None)
    files = [Path(str(system)), *_global_config_files(), repo.git_dir / 'config']
    return [file for file in files if str(file) != os.devnull and file.is_file()]


def _config_value(repo: Repo, key: str) -> str | None:
    """The value `git config --get key` prints, None if there is none."""
    value = None
    for file in _config_files(repo):
        text = file.read_text(encoding='utf-8', errors='replace').lower()
        _require('include' not in text and 'worktreeconfig' not in text)
        # str values on every pygit2 version, whatever the stubs of older ones say
        values = cast('list[str]', list(pygit2.Config(str(file)).get_multivar(key)))
        value = values[-1] if values else value
    return value


_BOOLEANS = {'true': 'true', 'yes': 'true', 'on': 'true', 'false': 'false', 'no': 'false', 'off': 'false', '': 'false'}


def _config_bool(value: str) -> str:
    lowered = value.strip().lower()
    if lowered in _BOOLEANS:
        return _BOOLEANS[lowered]
    _require(re.fullmatch(r'-?\d+', lowered))
    return 'true' if int(lowered) else 'false'


def _config(repo: Repo, args: list[str]) -> Answer:
    _require(args[:-1] in (['--get'], ['--type=bool', '--get']) and len(args) > 1)
    value = _config_value(repo, args[-1])
    if value is None:
        return 1, ''
    return 0, f'{_config_bool(value) if len(args) == 3 else value}\n'


_HANDLERS: dict[str, Callable[[Repo, list[str]], Answer]] = {
    'rev-parse': _rev_parse,
    'rev-list': _rev_list,
    'merge-base': _merge_base,
    'symbolic-ref': _symbolic_ref,
    'cat-file': _cat_file,
    'show': _show,
    'ls-files': _ls_files,
    'ls-tree': _ls_tree,
    'diff': _diff,
    'diff-index': _diff_index,
    'config': _config,
}

# What pygit2 and the checks above raise for a question to leave to git.
_LEAVE = (_LeaveToGit, OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeError, pygit2.GitError)


def _open(repos: dict[Path, Repo | None], cwd: Path) -> Repo | None:
    if cwd not in repos:
        try:
            repos[cwd] = Repo(cwd)
        except _LEAVE:
            repos[cwd] = None
    return repos[cwd]


def answer(args: list[str], repos: dict[Path, Repo | None], cwd: Path) -> Answer | None:
    """(exit code, stdout) of `git <args>` run in `cwd`, or None to run git for it.

    `repos` keeps the repositories opened so far; the caller empties it
    whenever git may have changed one.
    """
    handler = _HANDLERS.get(args[0]) if args else None
    if handler is None or not enabled():
        return None
    try:
        repo = _open(repos, cwd)
        if repo is None:
            return None
        code, text = handler(repo, args[1:])
    except _LEAVE:
        return None
    # what text=True would have made of git's output
    return code, text.replace('\r\n', '\n').replace('\r', '\n')

"""Submodules in the content of a nested repository."""

from __future__ import annotations

import posixpath
from pathlib import Path

from . import output
from .constants import GITNESTED_FILENAME
from .git import GitRunner
from .models import NestedConfig


def gitlinks(git: GitRunner, subdir: Path) -> list[tuple[str, str]]:
    """The submodules under subdir in the index, as (path, pinned commit)."""
    links = []
    for entry in git.check_output(['ls-files', '-s', '-z', '--', subdir]).split('\0'):
        if entry.startswith('160000 '):
            meta, path = entry.split('\t', 1)
            links.append((path, meta.split()[1]))
    return links


def gitlinks_at(git: GitRunner, tree: str) -> dict[str, str]:
    """The submodules in `tree`, as {path: pinned commit}. Empty if there is no such tree."""
    links = {}
    for line in git.check_output(['ls-tree', '-r', '-z', tree], may_fail=True).split('\0'):
        meta, _, path = line.partition('\t')
        if meta.startswith('160000 '):
            links[path] = meta.split()[2]
    return links


def entry(git: GitRunner, gitmodules: Path, path: str) -> tuple[str, str] | None:
    """The name and url `gitmodules` gives for the submodule at `path`, if any."""
    if not gitmodules.is_file():
        return None
    lines = git.check_output(
        ['config', '-f', gitmodules, '--get-regexp', r'^submodule\..*\.(path|url)$'], may_fail=True
    ).splitlines()
    fields: dict[str, dict[str, str]] = {}
    for line in lines:
        key, _, value = line.partition(' ')
        name, _, field = key.removeprefix('submodule.').rpartition('.')
        fields.setdefault(name, {})[field] = value
    return next(((name, f['url']) for name, f in fields.items() if f.get('path') == path and 'url' in f), None)


def skipped_by_git(git: GitRunner, gitmodules: Path, path: str) -> bool:
    """Whether `gitmodules` says `update = none` for the submodule at `path`. git does not check those out."""
    found = entry(git, gitmodules, path)
    key = f'submodule.{found[0]}.update' if found else ''
    return bool(key) and git.check_output(['config', '-f', gitmodules, '--get', key], may_fail=True) == 'none'


def url_of(git: GitRunner, gitmodules: Path, path: str, base: str) -> str | None:
    """The url `gitmodules` gives for `path`; a relative one is resolved against `base`."""
    found = entry(git, gitmodules, path)
    return resolve(found[1], base) if found else None


def is_relative(url: str) -> bool:
    """Whether `url` is relative ('./x', '../x')."""
    return url.startswith(('./', '../'))


def resolve(url: str, base: str) -> str:
    """`url`, when relative ('./x', '../x'), resolved against `base`, as git does it."""
    if not is_relative(url):
        return url
    scheme, sep, rest = base.rpartition('://')
    if not sep:
        # A local path. On Windows it may have backslashes, which posixpath takes as part of a name.
        rest = rest.replace('\\', '/')
    return f'{scheme}{sep}{posixpath.normpath(posixpath.join(rest, url))}'


def warn_if_any(git: GitRunner, subdir: Path, advice: str = "use --recurse-submodules to nest them") -> None:
    """Say which submodules under subdir stay empty, and what to do about it."""
    paths = [path.removeprefix(f'{subdir.as_posix()}/') for path, _ in gitlinks(git, subdir)]
    if paths:
        output.warn(f"{subdir.as_posix()}: these submodules stay empty: {', '.join(paths)}; {advice}")


# ============================================================================
# Root .gitmodules entries for the submodules inside nested repos
# ============================================================================

_GITMODULES = Path('.gitmodules')


def map_inner(git: GitRunner) -> bool:
    """Give each submodule inside a nested repo an entry in the root .gitmodules, and stage it.

    git submodule needs one for each gitlink. The entries of submodules
    that went away go too. Entries outside nested repos are not touched.
    An empty .gitmodules goes. Returns whether .gitmodules changed.
    """
    links = [path for path, _ in gitlinks(git, Path())]
    wanted = {path: entry for path in links if (entry := _inner_entry(git, path))}
    have = _inner_entries_here(git, set(links))
    changed = {path: fields for path, (_, fields) in have.items()} != wanted
    if changed:
        _write_inner(git, [name for name, _ in have.values()], wanted)
    if _GITMODULES.is_file() and not _GITMODULES.read_text(encoding='utf-8').strip():
        git.run(['rm', '-q', '--cached', '--ignore-unmatch', '--', _GITMODULES])
        _GITMODULES.unlink()
        return True
    if changed:
        git.run(['add', '--', _GITMODULES])
    return changed


def _write_inner(git: GitRunner, old: list[str], wanted: dict[str, dict[str, str]]) -> None:
    """Replace the sections named `old` in .gitmodules by `wanted`, named by their path."""
    for name in old:
        git.run(['config', '-f', _GITMODULES, '--remove-section', f'submodule.{name}'])
    for path, fields in sorted(wanted.items()):
        for key, value in fields.items():
            git.run(['config', '-f', _GITMODULES, f'submodule.{path}.{key}', value])


def _owner(path: str) -> str | None:
    """The nested repo that holds `path`, the deepest one. None if there is none."""
    return next((parent.as_posix() for parent in Path(path).parents if _is_nested(parent)), None)


def _is_nested(path: Path) -> bool:
    return path != Path() and (path / GITNESTED_FILENAME).is_file()


def _inner_entry(git: GitRunner, path: str) -> dict[str, str] | None:
    """What the root .gitmodules says for the submodule at `path`: as its nested repo's .gitmodules says it.

    A relative url is resolved against the nested repo's remote. None if
    `path` is not in a nested repo, or the nested repo's .gitmodules has no url for it.
    """
    owner = _owner(path)
    if owner is None:
        return None
    gitmodules = Path(owner, '.gitmodules')
    relative = path.removeprefix(f'{owner}/')
    found = entry(git, gitmodules, relative)
    if found is None:
        return None
    fields = {'path': path, 'url': resolve(found[1], NestedConfig.from_file(Path(owner, GITNESTED_FILENAME)).remote)}
    update = git.check_output(['config', '-f', gitmodules, '--get', f'submodule.{found[0]}.update'], may_fail=True)
    return {**fields, 'update': update} if update else fields


def _inner_entries_here(git: GitRunner, links: set[str]) -> dict[str, tuple[str, dict[str, str]]]:
    """The entries of the root .gitmodules for paths inside nested repos, as {path: (name, fields)}.

    Also the ones without a gitlink in `links`: the nested repo that had it went away.
    """
    if not _GITMODULES.is_file():
        return {}
    fields: dict[str, dict[str, str]] = {}
    lines = git.check_output(
        ['config', '-f', _GITMODULES, '--get-regexp', r'^submodule\..*\.(path|url|update)$'], may_fail=True
    )
    for line in lines.splitlines():
        key, _, value = line.partition(' ')
        name, _, field = key.removeprefix('submodule.').rpartition('.')
        fields.setdefault(name, {})[field] = value
    return {
        f['path']: (name, f)
        for name, f in fields.items()
        if 'path' in f and (f['path'] not in links or _owner(f['path']))
    }

"""Creating and committing a nested branch, and placing its content."""

from __future__ import annotations

import dataclasses
import os
import tempfile
from pathlib import Path, PurePosixPath
from typing import cast

from . import discovery, filters, gitfile, history, output, patches, refs, submodules, worktree
from .constants import GITNESTED_FILENAME
from .errors import GitNestedError
from .git import GitRunner
from .models import Flags, NestedConfig


def create_nested_branch(
    git: GitRunner,
    flags: Flags,
    config: NestedConfig,
    branch: str,
    subdir: Path,
    gitnested: Path,
    git_tmp: Path,
    subref: str,
    command: str,
    worktree_dir: Path | None = None,
    start: str | None = None,
) -> Path:
    """Create a nested branch, checked out at `worktree_dir` or else in the default place under git_tmp.

    The branch starts at `start` if given. Else it is built from the history of HEAD.

    Returns:
        subdir_worktree
    """
    output.verbose(f"checking whether branch {branch} exists")
    if git.branch_exists(branch):
        return worktree.find_worktree(git, branch) or git_tmp / branch

    # git cannot create nested/lib next to a branch named nested.
    for prefix in PurePosixPath(branch).parents[:-1]:
        if git.branch_exists(prefix.as_posix()):
            raise GitNestedError(
                f"{subdir.as_posix()}: the branch {prefix} is in the way of {branch}; "
                f"rename it, or pick another name with 'git nested branch --name <name> {subdir.as_posix()}'"
            )

    if start:
        git.run(['branch', branch, start])
    else:
        output.verbose(f"nested parent is {config.parent}")
        history.create_branch(git, flags, config, subdir, gitnested, subref, command, branch)

    subdir_worktree = worktree_dir or git_tmp / branch
    # --no-checkout and reset: so the parent's post-checkout hook does not run
    git.run(['worktree', 'add', '--no-checkout', subdir_worktree, branch])
    git.run(['reset', '-q', '--hard'], cwd=subdir_worktree)
    refs.create_nested_ref(git, subref, 'branch', branch)
    return subdir_worktree


def _gitnested_files(gitnested: Path) -> list[Path]:
    """The .gitnested files to update.

    A level file has the regular .gitnested next to it. Both are kept in step,
    so that operating on the nested repo directly still sees current info.
    """
    regular = gitnested.parent / GITNESTED_FILENAME
    return [gitnested] + ([regular] if regular != gitnested and regular.exists() else [])


def commit_nested_branch(
    git: GitRunner,
    flags: Flags,
    config: NestedConfig,
    subdir: Path,
    gitnested: Path,
    nested_commit_ref: str,
    upstream_head_commit: str,
    head_commit: str | None,
    subdir_worktree: Path | None,
    command: str,
) -> None:
    """Replace subdir/ with the content of nested_commit_ref, and commit that with the updated .gitnested."""
    if not git.rev_exists(nested_commit_ref):
        raise GitNestedError(f"no such commit: {nested_commit_ref}")
    if not flags.force and not git.commit_in_rev_list(upstream_head_commit, nested_commit_ref):
        raise GitNestedError(f"can't commit: {nested_commit_ref} does not contain the upstream HEAD")

    local = place_with_patches(git, config, subdir, nested_commit_ref)
    gitfile.create_level_gitnested_files(git, subdir)
    # After the level files: an inner nested repo of our own needs none
    keep_inner_nested(git, flags, config, subdir, head_commit)

    for path in _gitnested_files(gitnested):
        output.verbose(f"writing {path.as_posix()}")
        gitfile.update_gitrepo_file(
            git=git,
            flags=flags,
            config=config,
            gitnested=path,
            upstream_head_commit=upstream_head_commit,
            nested_commit_ref=nested_commit_ref,
            head_commit=head_commit,
            command=command,
        )
    if local is not None:
        patches.write(git, config, subdir, upstream_head_commit, nested_commit_ref, local)

    if git.run(['diff', '--cached', '--quiet'], may_fail=True).returncode == 0:
        output.verbose("nothing to commit for the .gitnested update")
    else:
        msg = flags.message or discovery.build_commit_message(
            git, config, upstream_head_commit, nested_commit_ref, subdir, command
        )
        commit_gitnested_update(git, flags, subdir, msg)

    worktree.remove_worktree(git, subdir_worktree)
    refs.create_nested_ref(git, refs.sanitize_subref(subdir.as_posix()), 'commit', nested_commit_ref)


def place_with_patches(git: GitRunner, config: NestedConfig, subdir: Path, nested_commit_ref: str) -> list[str] | None:
    """Place the content, and keep the inner nested repos if the patches are used.

    Returns:
        the paths the patches leave out, or None if the patches are not in use.
    """
    if not patches.in_use(git, config, subdir):
        _place_content(git, config, subdir, nested_commit_ref)
        return None
    local = patches.local_paths(git, config, subdir)
    added_here = set(history.inner_repos(git, config, subdir)) - set(history.gitlinked_inner(git, config, subdir))
    _place_content(git, config, subdir, nested_commit_ref)
    patches.restore_inner_repos(git, subdir, sorted(added_here))
    patches.restore_ignored(git, config, subdir)
    return local


def keep_inner_nested(git: GitRunner, flags: Flags, config: NestedConfig, subdir: Path, head: str | None) -> None:
    """Do not commit a gitlink where a nested repo belongs.

    An inner nested repo comes back from `head`, with its local changes.
    Not with --force: that takes upstream as it is.
    With --recurse-submodules a new submodule is left out. It is nested next.
    One that git skips, `update = none`, stays a submodule.
    """
    drop_new = flags.recurse_submodules and not (config.filter or config.exclude)
    gitmodules = subdir / _GITMODULES
    for path, _ in submodules.gitlinks(git, subdir):
        relative = path.removeprefix(f'{subdir.as_posix()}/')
        if not flags.force and _was_nested(git, head, path):
            git.run(['update-index', '--force-remove', '--', path])
            git.run(['checkout', cast('str', head), '--', path])
        elif drop_new and not submodules.skipped_by_git(git, gitmodules, relative):
            _drop_gitlink(git, Path(path))


def _was_nested(git: GitRunner, head: str | None, path: str) -> bool:
    return (
        bool(head) and git.run(['cat-file', '-e', f'{head}:{path}/{GITNESTED_FILENAME}'], may_fail=True).returncode == 0
    )


def _drop_gitlink(git: GitRunner, path: Path) -> None:
    git.run(['update-index', '--force-remove', '--', path])
    if path.is_dir() and not any(path.iterdir()):
        path.rmdir()


def nested_tree(config: NestedConfig, subdir: Path) -> str:
    """The tree that subdir got its content from in the last clone, pull or commit."""
    tree = f'refs/nested/{refs.sanitize_subref(subdir.as_posix())}/commit'
    return f'{tree}:{config.path}' if config.path else tree


def _place_content(git: GitRunner, config: NestedConfig, subdir: Path, nested_commit_ref: str) -> None:
    """Replace whatever subdir/ holds with the (filtered) tree of nested_commit_ref."""
    if git.check_output(['ls-files', '--', subdir], may_fail=True):
        output.verbose("removing the old subdir content")
        _remove_keeping_gitmodules(git, subdir)

    output.verbose(f"placing the upstream content in {subdir.as_posix()}/")
    if config.path:
        git.run(['read-tree', f'--prefix={subdir.as_posix()}', '-u', f'{nested_commit_ref}:{config.path}'])
    elif config.filter or config.exclude:
        filters.place_filtered_content(git, subdir, config.filter or [], config.exclude or [], nested_commit_ref)
    else:
        git.run(['read-tree', f'--prefix={subdir.as_posix()}', '-u', nested_commit_ref])


def _remove_keeping_gitmodules(git: GitRunner, subdir: Path) -> None:
    """Remove subdir from the index. The top .gitmodules stays, though git rm drops the gitlinks of subdir from it."""
    # -z: on Windows, a newline on stdin becomes CRLF, and git keeps the CR in the path
    before = git.run(['ls-files', '-s', '-z', '--', _GITMODULES]).stdout
    git.run(['rm', '-r', '--', subdir])
    if before and git.run(['ls-files', '-s', '-z', '--', _GITMODULES]).stdout != before:
        git.run(['update-index', '-z', '--index-info'], input=before)
        git.run(['checkout', '--', _GITMODULES])


def matches_upstream(git: GitRunner, subdir: Path, upstream_commit: str, ignored: tuple[str, ...] = ()) -> bool:
    """Whether subdir at HEAD holds the upstream tree.

    Its top-level .gitnested files don't count, nor the `ignored` paths in it.
    An ignored path ends in '/'. Upstream may have a gitlink there.
    """
    local = git.check_output(['rev-parse', f'HEAD:{subdir.as_posix()}'])
    changed = git.check_output(['diff-tree', '-r', '--name-only', f'{upstream_commit}^{{tree}}', local])
    return all(
        (Path(name).name.startswith(GITNESTED_FILENAME) and '/' not in name) or f'{name}/'.startswith(ignored)
        for name in changed.splitlines()
    )


_GITATTRIBUTES = Path('.gitattributes')
_GITMODULES = Path('.gitmodules')
_KEEP_BYTES_HEADER = "# git-nested: files that stay as upstream has them\n"


def keep_upstream_bytes(git: GitRunner, flags: Flags, subdir: Path) -> None:
    """Stop the parent's .gitattributes from changing files in subdir.

    For a submodule, the parent's attributes do not count. For a nested
    repo they do. A rule like '*.bat text eol=crlf' then shows upstream's
    files as changed, or checks out LF files with CRLF. This adds
    '-text -eol' for them to .gitattributes, in a commit of its own.
    Files whose attributes are the same as in upstream alone get no rule.
    """
    changed = [path for path in git.check_output(['diff', '--name-only', '-z', '--', subdir]).split('\0') if path]
    converted = _converted_on_checkout(git, subdir)
    text = _GITATTRIBUTES.read_text(encoding='utf-8') if _GITATTRIBUTES.is_file() else ''
    candidates = {path for path in changed if _only_attributes_differ(git, path)} | set(converted)
    rules = set(text.splitlines(keepends=True))
    paths = [path for path in _parent_changes(git, subdir, candidates) if _rule(path) not in rules]
    if not paths:
        return
    converted = [path for path in converted if path in paths]
    with _GITATTRIBUTES.open('w', encoding='utf-8', newline='\n') as f:
        f.write(_with_rules(text, paths))
    # Check them out again, now with upstream's bytes
    for path in converted:
        Path(path).unlink()
    if converted:
        git.run(['checkout', '--', *converted])
    git.run(['add', '--', _GITATTRIBUTES, *paths])
    output.say(f"{subdir.as_posix()}: .gitattributes keeps {len(paths)} files as upstream has them")
    message = f"git nested: keep {subdir.as_posix()} files as upstream has them"
    own_message = cast('Flags', dataclasses.replace(flags, message_file=None))
    commit_gitnested_update(git, own_message, subdir, message)


def _with_rules(text: str, paths: list[str]) -> str:
    """`text` of .gitattributes, with the rules for `paths` at the end."""
    if text and not text.endswith('\n'):
        text += '\n'
    # An older git-nested wrote only '-text'. The new rule takes its place.
    old = {_rule(path).replace(' -eol', '') for path in paths}
    text = ''.join(line for line in text.splitlines(keepends=True) if line not in old)
    if _KEEP_BYTES_HEADER not in text:
        text += _KEEP_BYTES_HEADER
    return text + ''.join(_rule(path) for path in paths)


def _rule(path: str) -> str:
    """The line of .gitattributes that keeps `path` as upstream has it.

    Upstream's own .gitattributes win over the parent's. With 'text' there,
    '-text' alone does nothing, so the rule also unsets 'eol'.
    """
    return f"{_attribute_pattern(path)} -text -eol\n"


def _parent_changes(git: GitRunner, subdir: Path, paths: set[str]) -> list[str]:
    """The `paths` in subdir whose 'text' or 'eol' the parent's attributes change."""
    if not paths:
        return []
    here = _text_and_eol(git, sorted(paths))
    prefix = f'{subdir.as_posix()}/'
    with tempfile.TemporaryDirectory() as tmp:
        # An index with only subdir's tree, at the top: the attributes of upstream alone
        env = {**os.environ, 'GIT_INDEX_FILE': str(Path(tmp) / 'index')}
        tree = git.check_output(['write-tree', f'--prefix={prefix}'])
        git.run(['read-tree', tree], env=env)
        alone = _text_and_eol(git, [path[len(prefix) :] for path in sorted(paths)], '--cached', env=env)
    return [path for path in sorted(paths) if here[path] != alone[path[len(prefix) :]]]


def _text_and_eol(
    git: GitRunner, paths: list[str], *options: str, env: dict[str, str] | None = None
) -> dict[str, list[str]]:
    """{path: its 'text' and 'eol' attributes}, as `git check-attr` gives them."""
    out = git.check_output(
        ['check-attr', '-z', '--stdin', *options, 'text', 'eol'], input=''.join(f'{path}\0' for path in paths), env=env
    )
    fields = out.rstrip('\0').split('\0')
    found: dict[str, list[str]] = {}
    for path, value in zip(fields[0::3], fields[2::3], strict=True):
        found.setdefault(path, []).append(value)
    return found


def _converted_on_checkout(git: GitRunner, subdir: Path) -> list[str]:
    """The files in subdir that git checked out with other line endings than their blob has."""
    converted = []
    for entry in git.check_output(['ls-files', '--eol', '-z', '--', subdir]).split('\0'):
        info, _, path = entry.partition('\t')
        ends = info.split()[:2]
        if path and len(ends) == 2 and ends[0][2:] and ends[1][2:] and ends[0][2:] != ends[1][2:]:
            converted.append(path)
    return converted


def split_keep_block(text: str) -> tuple[str, str]:
    """`text` of .gitattributes without git-nested's block, and the block. The block is '' if there is none."""
    lines = text.splitlines(keepends=True)
    if _KEEP_BYTES_HEADER not in lines:
        return text, ''
    start = end = lines.index(_KEEP_BYTES_HEADER)
    while end + 1 < len(lines) and lines[end + 1].rstrip().endswith((' -text', ' -text -eol')):
        end += 1
    return ''.join(lines[:start] + lines[end + 1 :]), ''.join(lines[start : end + 1])


def remove_nested(git: GitRunner, subdir: Path) -> None:
    """Remove subdir, and the rules that keep_upstream_bytes added for its files. Stage it all.

    The block goes when its last rule goes.
    """
    files = [path for path in git.check_output(['ls-files', '-z', '--', subdir]).split('\0') if path]
    # First the files: with the rules gone, git would see them as changed, and refuse
    git.run(['rm', '-r', '-q', '--', subdir])
    if _GITATTRIBUTES.is_file():
        _drop_rules(git, files)


def _drop_rules(git: GitRunner, files: list[str]) -> None:
    """Drop the rules for `files` from git-nested's block in .gitattributes."""
    text = _GITATTRIBUTES.read_text(encoding='utf-8')
    _, block = split_keep_block(text)
    # An older git-nested wrote only '-text'
    gone = {_rule(path) for path in files} | {_rule(path).replace(' -eol', '') for path in files}
    rules = block.splitlines(keepends=True)[1:]
    kept = [line for line in rules if line not in gone]
    if len(kept) == len(rules):
        return
    _write_attributes(git, text.replace(block, ''.join([_KEEP_BYTES_HEADER, *kept]) if kept else '', 1))


def _write_attributes(git: GitRunner, text: str) -> None:
    """Write and stage .gitattributes. Remove it if `text` is empty."""
    if text.strip():
        _GITATTRIBUTES.write_text(text, encoding='utf-8', newline='\n')
        git.run(['add', '--', _GITATTRIBUTES])
    else:
        git.run(['rm', '-q', '--', _GITATTRIBUTES])


def move_upstream_bytes_rules(git: GitRunner, old: str, new: str) -> None:
    """Make the rules that keep_upstream_bytes added for files in `old` name them in `new`, and stage .gitattributes.

    For a nested repo that moved from `old` to `new`. Its files are at `new` already.
    """
    if not _GITATTRIBUTES.is_file():
        return
    text = _GITATTRIBUTES.read_text(encoding='utf-8')
    _, block = split_keep_block(text)
    files = [path for path in git.check_output(['ls-files', '-z', '--', new]).split('\0') if path]
    renamed = {_rule(f'{old}{path[len(new) :]}'): _rule(path) for path in files}
    moved = ''.join(renamed.get(line, line) for line in block.splitlines(keepends=True))
    if moved != block:
        _GITATTRIBUTES.write_text(text.replace(block, moved, 1), encoding='utf-8', newline='\n')
        git.run(['add', '--', _GITATTRIBUTES])


def _only_attributes_differ(git: GitRunner, path: str) -> bool:
    """Whether the file has the bytes of its blob, and git shows it as changed only because of attributes."""
    blob = git.check_output(['ls-files', '-s', '--', path]).split()[1:2]
    return bool(blob) and git.check_output(['hash-object', '--no-filters', '--', path]) == blob[0]


def _attribute_pattern(path: str) -> str:
    """`path` as a .gitattributes pattern for this one file, from the top."""
    escaped = ''.join(f'\\{char}' if char in '*?[\\' else char for char in path)
    if any(char in escaped for char in ' "#') or not escaped.isascii():
        # C-style quotes: a backslash of the pattern is written twice
        return '"/' + escaped.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return f'/{escaped}'


def commit_gitnested_update(git: GitRunner, flags: Flags, subdir: Path, msg: str) -> None:
    """Commit what is staged onto the current branch, with --file's message if given, else `msg`.

    If the commit fails, e.g. a hook rejects it, the staged changes are undone.
    The tree was clean before the command, so nothing else is lost.
    """
    if flags.single_commit:
        output.verbose("staged; it goes into one commit with the others")
        return
    output.verbose("committing the .gitnested update")
    message = ['--file', flags.message_file] if flags.message_file else ['-m', msg]
    # The parent's hooks are for its own changes. `git config nested.verify true` runs them.
    verify = git.check_output(['config', '--type=bool', '--get', 'nested.verify'], may_fail=True) == 'true'
    try:
        signing = [*(['--signoff'] if flags.signoff else []), *(['-S'] if flags.gpg_sign else [])]
        git.run(['commit', *([] if verify else ['--no-verify']), *signing, *message])
    except GitNestedError as e:
        git.run(['reset', '-q', '--hard', 'HEAD'])
        raise GitNestedError(f"{subdir.as_posix()}: the commit failed, so nothing was changed:\n{e.message}") from None


def commit_all(git: GitRunner, flags: Flags, command: str) -> None:
    """Make the one commit --single-commit asks for, listing the nested repositories in it."""
    staged = git.check_output(['diff', '--cached', '--name-only', '-z']).split('\0')
    subdirs = sorted(Path(path).parent.as_posix() for path in staged if Path(path).name == GITNESTED_FILENAME)
    if not subdirs:
        return
    msg = f"git nested {command} --all\n\n" + "\n".join(f"- {subdir}" for subdir in subdirs)
    one_commit = cast('Flags', dataclasses.replace(flags, single_commit=False))
    commit_gitnested_update(git, one_commit, Path(), flags.message or msg)

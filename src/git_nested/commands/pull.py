"""Pulling upstream changes into a nested subdirectory."""

from __future__ import annotations

import os
import shutil
from dataclasses import replace
from pathlib import Path
from typing import cast
from uuid import uuid4

from .. import (
    catfile,
    content,
    discovery,
    filters,
    gitfile,
    history,
    messages,
    output,
    patches,
    refs,
    submodules,
    worktree,
)
from ..cli import setup
from ..constants import GITNESTED_FILENAME
from ..errors import GitNestedError
from ..git import GitRunner
from ..models import CommandContext, Flags, NestedConfig
from . import clone, fetch, patchset


def do_pull(
    git: GitRunner,
    flags: Flags,
    config: NestedConfig,
    subdir: Path,
    gitnested: Path,
    git_tmp: Path,
    subref: str,
) -> tuple[str, Path] | None:
    """Rebuild the nested branch and merge or rebase upstream into it.

    Returns:
        tuple: (branch, subdir_worktree) holding the result, or None if upstream had nothing new.
    """
    upstream_head_commit = fetch.do_fetch(git, config, subref)
    if upstream_head_commit == config.commit and not flags.update:
        return None

    # Only a rebase gets to a pinned commit on another line
    if _jumps(git, flags, config, upstream_head_commit):
        flags = replace(flags, method='rebase')
    branch = refs.nested_branch(git, subref)
    worktree.delete_branch(git, branch, git_tmp)
    if patches.in_use(git, config, subdir):
        return branch, _apply_patches(git, flags, config, subdir, git_tmp, subref, branch)
    output.verbose(f"creating nested branch {branch}")
    subdir_worktree = content.create_nested_branch(
        git=git,
        flags=flags,
        config=config,
        branch=branch,
        subdir=subdir,
        gitnested=gitnested,
        git_tmp=git_tmp,
        subref=subref,
        command='pull',
    )

    merge_target = _merge_target(git, config, subdir_worktree, subref, upstream_head_commit)
    merge_target = _without_ignored(git, flags, config, subdir, subdir_worktree, merge_target)

    # Only a rebase can go back to an older commit.
    method = 'rebase' if _goes_back(git, config, upstream_head_commit) else flags.method or config.method
    cmd = _join_command(method, config, merge_target, branch)
    try:
        git.run(cmd, cwd=subdir_worktree)
    except GitNestedError as e:
        # `git nested commit` finishes the pull, and says so in its message
        worktree.note_stopped(git, subdir_worktree, 'pull')
        help_text = messages.pull_conflict_help(subdir, subdir_worktree, method, flags.message_file, flags.pin, subref)
        # e.message ends with git's own stderr, and so with however many
        # newlines git felt like; rstrip normalises that, and the one added
        # here plus the one help_text opens with leave a blank line between
        # what failed and what to do about it.
        output.error(
            f"{subdir.as_posix()}: the pull is unfinished, git {method} failed:\n{e.message.rstrip()}\n{help_text}"
        )

    refs.create_nested_ref(git, subref, 'branch', branch)
    return branch, subdir_worktree


def _apply_patches(
    git: GitRunner, flags: Flags, config: NestedConfig, subdir: Path, git_tmp: Path, subref: str, branch: str
) -> Path:
    """Build the nested branch as upstream plus the patches.

    Returns:
        the worktree of the branch.
    """
    output.verbose(f"creating nested branch {branch} from upstream and the patches")
    subdir_worktree = git_tmp / branch
    # --no-checkout and reset: so the parent's post-checkout hook does not run
    git.run(['worktree', 'add', '--no-checkout', '-b', branch, subdir_worktree, f'refs/nested/{subref}/fetch'])
    git.run(['reset', '-q', '--hard'], cwd=subdir_worktree)
    refs.create_nested_ref(git, subref, 'branch', branch)
    failed = patches.apply_in_worktree(git, subdir_worktree, patches.files(config, subdir), git_tmp)
    if failed:
        # `git nested commit` finishes the pull, and says so in its message
        worktree.note_stopped(git, subdir_worktree, 'pull')
        help_text = messages.pull_conflict_help(subdir, subdir_worktree, 'am', flags.message_file, flags.pin, subref)
        output.error(f"{subdir.as_posix()}: the pull is unfinished, the patch {failed} does not apply\n{help_text}")
    return subdir_worktree


def _check_patches(git: GitRunner, flags: Flags, config: NestedConfig, subdir: Path, subref: str, tmp: Path) -> None:
    """Refuse a pull with patches that would lose local changes."""
    patches.check(config, subdir, patches.files(config, subdir))
    if not patches.in_use(git, config, subdir):
        return
    if flags.ignore:
        output.usage_error("--ignore does not work with patches yet")
    if flags.no_squash or not config.squash:
        raise GitNestedError(f"{subdir.as_posix()}: patches do not work with --no-squash yet")
    if not flags.force:
        patchset.check_content(git, config, subdir, subref, tmp)


def _goes_back(git: GitRunner, config: NestedConfig, upstream: str) -> bool:
    """Whether `upstream` is older than the recorded commit."""
    return bool(config.commit) and upstream != config.commit and git.commit_in_rev_list(upstream, config.commit)


def _jumps(git: GitRunner, flags: Flags, config: NestedConfig, upstream: str) -> bool:
    """Whether the pull asks for the commit `upstream`, and it is on another line than the recorded commit.

    For example, a superproject pins a submodule on another branch.
    """
    return bool(config.commit) and flags.branch == upstream and not git.commit_in_rev_list(config.commit, upstream)


def _without_ignored(
    git: GitRunner, flags: Flags, config: NestedConfig, subdir: Path, worktree_dir: Path, merge_target: str
) -> str:
    """`merge_target`, but with the --ignore paths from the recorded commit.

    So upstream's changes there do not come in.
    """
    ignored = filters.ignored_paths(flags, subdir)
    if not ignored:
        return merge_target
    prefixed = [f'{config.path}/{path}' if config.path else path for path in ignored]
    return filters.with_paths_from(git, worktree_dir, merge_target, config.commit, prefixed)


def _join_command(method: str, config: NestedConfig, merge_target: str, branch: str) -> list[str]:
    """The git command that joins upstream into the nested branch."""
    if method == 'rebase':
        # --onto: only the local commits move, also onto an upstream whose history was rewritten
        return ['rebase', '--onto', merge_target, config.commit or merge_target, branch]
    # --ff and --no-edit: the user's merge.ff must not apply here.
    # Without a parent the histories are unrelated (nested-in-nested repos).
    return ['merge', '--ff', '--no-edit', merge_target, *([] if config.parent else ['--allow-unrelated-histories'])]


def _merge_target(git: GitRunner, config: NestedConfig, worktree_dir: Path, subref: str, upstream: str) -> str:
    """What the nested branch is merged with: upstream, or the part of it git-nested manages.

    The nested branch only ever held that part. A merge of all of upstream
    would see every file left out as deleted locally, and conflict wherever
    upstream touched one.
    """
    if not (config.filter or config.exclude):
        return f'refs/nested/{subref}/fetch'
    return filters.build_filtered_commit(git, worktree_dir, config.filter or [], config.exclude or [], upstream)


def _prefixed_tree(git: GitRunner, commit: str, subdir: Path, index_env: dict[str, str]) -> str:
    """The tree of `commit`, rewritten under `subdir/`."""
    git.run(['read-tree', '--empty'], env=index_env)
    git.run(['read-tree', f'--prefix={subdir.as_posix()}', f'{commit}^{{tree}}'], env=index_env)
    return git.check_output(['write-tree'], env=index_env)


def _rewrite_history_with_prefix(
    git: GitRunner, flags: Flags, nested_commit_ref: str, subdir: Path, git_tmp: Path, subref: str
) -> str:
    """Replay `nested_commit_ref` as commits whose trees live under `subdir/`."""
    scratch = git_tmp / '.pull-no-squash' / f'{refs.sanitize_subref(subref)}-{uuid4().hex}'
    scratch.mkdir(parents=True, exist_ok=True)
    index_env = {**os.environ, 'GIT_INDEX_FILE': str(scratch / 'index')}
    rewritten: dict[str, str] = {}
    tip = ''
    try:
        for line in git.check_output([
            'rev-list',
            '--reverse',
            '--topo-order',
            '--parents',
            nested_commit_ref,
        ]).splitlines():
            commit, *parents = line.split()
            tree = _prefixed_tree(git, commit, subdir, index_env)
            rewritten[commit] = history._create_chain_commit(
                git, commit, tree, [rewritten[parent] for parent in parents], flags.gpg_sign
            )
            tip = rewritten[commit]
        return tip
    finally:
        catfile.release_all()
        shutil.rmtree(scratch, ignore_errors=True)


def _commit_without_squash(
    git: GitRunner,
    flags: Flags,
    config: NestedConfig,
    subdir: Path,
    gitnested: Path,
    nested_commit_ref: str,
    upstream_head_commit: str,
    head_commit: str,
    subdir_worktree: Path,
    git_tmp: Path,
    subref: str,
) -> None:
    """Commit the pull as a merge commit, keeping the nested history as the second parent."""
    rewritten = _rewrite_history_with_prefix(git, flags, nested_commit_ref, subdir, git_tmp, subref)
    git.run(['merge', '--no-commit', '--no-ff', '-s', 'ours', '--allow-unrelated-histories', rewritten])
    content._place_content(git, config, subdir, nested_commit_ref)
    gitfile.create_level_gitnested_files(git, subdir)
    # After the level files: an inner nested repo of our own needs none
    content.keep_inner_nested(git, flags, config, subdir, head_commit)

    regular = gitnested.parent / '.gitnested'
    for path in [gitnested] + ([regular] if regular != gitnested and regular.exists() else []):
        output.verbose(f"writing {path.as_posix()}")
        gitfile.update_gitrepo_file(
            git=git,
            flags=flags,
            config=config,
            gitnested=path,
            upstream_head_commit=upstream_head_commit,
            nested_commit_ref=nested_commit_ref,
            head_commit=head_commit,
            command='pull',
        )

    msg = flags.message or discovery.build_commit_message(
        git, config, upstream_head_commit, nested_commit_ref, subdir, 'pull'
    )
    content.commit_gitnested_update(git, flags, subdir, msg)
    worktree.remove_worktree(git, subdir_worktree)
    refs.create_nested_ref(git, subref, 'commit', nested_commit_ref)


def _commit_pull(
    ctx: CommandContext,
    config: NestedConfig,
    subdir: Path,
    gitnested: Path,
    subref: str,
    branch: str,
    subdir_worktree: Path,
) -> None:
    """Commit the pulled nested branch: squashed, or with upstream's history kept."""
    upstream_head_commit = ctx.git.check_output(['rev-parse', f'refs/nested/{subref}/fetch'])
    if ctx.flags.no_squash or (not config.squash and upstream_head_commit != config.commit):
        _commit_without_squash(
            git=ctx.git,
            flags=ctx.flags,
            config=config,
            subdir=subdir,
            gitnested=gitnested,
            nested_commit_ref=branch,
            upstream_head_commit=upstream_head_commit,
            head_commit=ctx.head,
            subdir_worktree=subdir_worktree,
            git_tmp=ctx.tmp,
            subref=subref,
        )
    else:
        content.commit_nested_branch(
            git=ctx.git,
            flags=ctx.flags,
            config=config,
            subdir=subdir,
            gitnested=gitnested,
            nested_commit_ref=branch,
            upstream_head_commit=upstream_head_commit,
            head_commit=ctx.head,
            subdir_worktree=subdir_worktree,
            command='pull',
        )


def _check_no_squash(flags: Flags, config: NestedConfig, subdir: Path) -> None:
    """Refuse to keep upstream's history when only a part of upstream is nested.

    Its commits would bring in the files that are left out.
    """
    if (flags.no_squash or not config.squash) and (config.filter or config.exclude or config.path):
        raise GitNestedError(
            f"{subdir.as_posix()}: --no-squash can't keep the history of a part of upstream; "
            "it does not work with --filter, --exclude or --path"
        )


def _check_ignore(flags: Flags, config: NestedConfig, subdir: Path) -> None:
    """Refuse --ignore where it can't work."""
    if not flags.ignore:
        return
    if flags.force:
        output.usage_error("--ignore can't be combined with --force")
    if not config.commit:
        raise GitNestedError(f"{subdir.as_posix()}: --ignore needs the upstream commit in .gitnested")
    filters.ignored_paths(flags, subdir)  # check the paths early


def cmd_pull(ctx: CommandContext) -> None:
    """Pull upstream changes to the nested repo."""
    git, flags = ctx.git, ctx.flags
    subdir, gitnested, subref, config = setup.setup_command(git, 'pull', flags, ctx.subdir, ctx.upstream)
    _check_no_squash(flags, config, subdir)
    _check_ignore(flags, config, subdir)
    _check_patches(git, flags, config, subdir, subref, ctx.tmp)
    if fetch.skip_missing_branch(git, flags, config, subdir):
        return

    if flags.force:
        config, up_to_date = clone.do_clone(git, flags, config, subdir, gitnested, subref, ctx.head)
        verb = "already up to date with" if up_to_date else "pulled from"
        output.say(f"{subdir.as_posix()}: {verb} {config.remote} ({config.branch})")
        return

    pulled = do_pull(git, flags, config, subdir, gitnested, ctx.tmp, subref)
    if pulled is None:
        # An inner nested repo may still lag behind, if an earlier pull stopped there
        follow_inner(ctx, config, subdir)
        output.say(f"{subdir.as_posix()}: already up to date with {config.remote} ({config.branch})")
        return

    branch, subdir_worktree = pulled
    output.verbose(f"committing the new {branch} content")
    _commit_pull(ctx, config, subdir, gitnested, subref, branch, subdir_worktree)
    content.keep_upstream_bytes(git, flags, subdir)
    follow_inner(ctx, config, subdir)
    if flags.recurse_submodules:
        clone.nest_submodules(git, flags, config, subdir)
    elif config.submodules != 'keep':
        submodules.warn_if_any(git, subdir)
    output.say(f"{subdir.as_posix()}: pulled from {config.remote} ({config.branch})")


def follow_inner(ctx: CommandContext, config: NestedConfig, subdir: Path) -> None:
    """Pull each inner nested repo to the commit that upstream pins now. Local changes stay.

    If one stops on conflicts, a new pull of subdir does the rest.
    """
    git = ctx.git
    for relative, pin in sorted(submodules.gitlinks_at(git, content.nested_tree(config, subdir)).items()):
        path = subdir / relative
        if not (path / GITNESTED_FILENAME).is_file():
            continue
        try:
            pull_to(ctx, path, submodules.url_of(git, subdir / '.gitmodules', relative, config.remote), pin)
        except GitNestedError as e:
            raise GitNestedError(
                f"{e.message.rstrip()}\n\nThen run 'git nested pull {subdir.as_posix()}' for the other inner repositories."
            ) from None


def pull_to(ctx: CommandContext, subdir: Path, url: str | None, pin: str) -> None:
    """Pull subdir to `pin`, and from `url` if that is new. Local changes stay.

    New submodules in it are nested, unless its .gitnested says 'keep'.
    """
    current = NestedConfig.from_file(subdir / GITNESTED_FILENAME)
    if current.commit == pin:
        return
    inner = Flags(
        branch=pin,
        remote=url if url and url != current.remote else None,
        update=True,
        recurse_submodules=current.submodules != 'keep',
        gpg_sign=ctx.flags.gpg_sign,
        signoff=ctx.flags.signoff,
        quiet=ctx.flags.quiet,
        verbose=ctx.flags.verbose,
    )
    head = ctx.git.check_output(['rev-parse', 'HEAD'])
    cmd_pull(cast('CommandContext', replace(ctx, flags=inner, subdir=subdir, head_commit=head)))

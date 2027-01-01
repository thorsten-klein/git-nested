"""Finding nested repositories and asking git about the repo."""

from __future__ import annotations

import re
import textwrap
from pathlib import Path

from . import output
from ._version import VERSION
from .constants import GITNESTED_FILENAME
from .errors import GitNestedError
from .git import GitRunner
from .models import Flags, NestedConfig


def find_all_nested_repositories(git: GitRunner, flags: Flags) -> list[Path]:
    """Find all nested repositories in repository; only the outermost ones unless --ALL."""
    # -z: without it git quotes non-ASCII paths, and they would not match.
    tracked_files = git.check_output(['ls-files', '-z']).split('\0')
    paths = sorted(Path(line).parent for line in tracked_files if Path(line).name == GITNESTED_FILENAME)
    if flags.all_deep:
        return paths
    return [p for p in paths if not any(p.is_relative_to(other) for other in paths if p != other)]


def inner_nested(git: GitRunner, subdir: Path) -> tuple[str, ...]:
    """The nested repos inside subdir, relative to it, each with a trailing '/'."""
    return tuple(
        path.relative_to(subdir).as_posix() + '/'
        for path in find_all_nested_repositories(git, Flags(all_deep=True))
        if path != subdir and path.is_relative_to(subdir)
    )


def has_branch(git: GitRunner, remote: str, branch: str) -> bool | None:
    """Whether `remote` has `branch`; None if git could not tell."""
    ref = branch if branch.startswith('refs/') else f'refs/heads/{branch}'
    returncode = git.network(
        ['ls-remote', '--exit-code', remote, ref], f"asking {remote} for {branch}", may_fail=True
    ).returncode
    return {0: True, 2: False}.get(returncode)


def get_upstream_branch(git: GitRunner, config: NestedConfig) -> str:
    """Determine upstream default branch."""
    result = git.network(
        ['ls-remote', '--symref', config.remote], f"asking {config.remote} for its default branch", may_fail=True
    )
    if result.returncode != 0:
        raise GitNestedError(f"can't reach {config.remote}: git ls-remote failed")
    remote_branches = result.stdout.strip()
    if not remote_branches:
        raise GitNestedError(
            f"{config.remote} is empty: it has no branch yet. "
            "To fill it from a directory, use 'git nested init' and then 'git nested push'"
        )
    upstream_branch = re.search(r"^ref:\s+refs/heads/(\S+)\s+HEAD", remote_branches, re.MULTILINE)
    if not upstream_branch:
        raise GitNestedError(f"can't determine the default branch of {config.remote}")
    return upstream_branch.group(1)


def build_commit_message(
    git: GitRunner,
    config: NestedConfig,
    upstream_head_commit: str,
    nested_commit_ref: str,
    subdir: Path,
    command: str,
) -> str:
    """Generate commit message. A pull's lists the upstream commits it brings in."""
    upstream_commit = 'none'
    if upstream_head_commit:
        upstream_commit = git.check_output(['rev-parse', '--short', upstream_head_commit])
    commit = git.check_output(['rev-parse', '--short', nested_commit_ref])
    message = textwrap.dedent(
        f"""\
        git nested {command} {subdir.as_posix()}

        nested:
          subdir:   "{subdir.as_posix()}"
          merged:   "{commit}"
        upstream:
          remote:   "{output.redact(config.remote)}"
          branch:   "{config.branch}"
          commit:   "{upstream_commit}"
        git-nested:
          version:  "{VERSION}"
        """
    )
    if command == 'pull' and config.commit and upstream_head_commit:
        message += _upstream_log(git, config, upstream_head_commit)
    return message


# A pull lists at most this many upstream commits in its message.
_LOG_LIMIT = 20


def _upstream_log(git: GitRunner, config: NestedConfig, upstream_head_commit: str) -> str:
    """The upstream commits a pull brings in, newest first, for its commit message."""
    lines = git.check_output(
        ['log', '--format=%h %s', f'{config.commit}..{upstream_head_commit}'], may_fail=True
    ).splitlines()
    if not lines:
        return ''
    listed = [f"- {line}" for line in lines[:_LOG_LIMIT]]
    if len(lines) > _LOG_LIMIT:
        listed.append(f"- and {len(lines) - _LOG_LIMIT} more")
    return "\nUpstream commits:\n" + "\n".join(listed) + "\n"

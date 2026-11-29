"""Diffing a nested subdirectory against its upstream."""

from __future__ import annotations

from .. import discovery, filters, output
from ..cli import setup
from ..models import CommandContext
from . import fetch


def cmd_diff(ctx: CommandContext) -> None:
    """Show the local diff of a nested repo compared to the freshly fetched upstream."""
    git = ctx.git
    subdir, _, subref, config = setup.setup_command(git, 'diff', ctx.flags, ctx.subdir, ctx.upstream)

    if config.remote == 'none':
        output.say(f"{subdir.as_posix()}: skipped, it has no remote")
        return

    upstream = fetch.do_fetch(git, config, subref)
    upstream = f'{upstream}:{config.path}' if config.path else filters.filtered_view(git, config, upstream)
    local_tree = git.check_output(['rev-parse', f'HEAD:{subdir.as_posix()}'])
    folder = config.patches_inside(subdir)
    # Inner nested repos have their own diff. Upstream has a gitlink there.
    inner = [path.rstrip('/') for path in discovery.inner_nested(git, subdir)]
    skip = [
        ':(exclude,glob)**/.gitnested*',
        *(f':(exclude,literal){path}' for path in [*inner, *([folder] if folder else [])]),
    ]
    diff = git.check_output(['diff', local_tree, upstream, '--', *skip])

    if diff:
        output.payload(diff)
    else:
        output.say(f"{subdir.as_posix()}: no differences from {config.remote} ({config.branch})")

"""Tests for git nested status command"""

import textwrap

from conftest import cmd_git_nested, git_rev_parse


def test_status(foo_bar_cloned):
    """Test nested status command with nested nesteds"""
    env = foo_bar_cloned

    # Clone multiple nesteds, including nested ones
    cmd_git_nested(f'clone {env.upstream.as_posix()}/bar', cwd=env.workspace / 'foo')
    cmd_git_nested(f'clone {env.upstream.as_posix()}/foo bar/foo', cwd=env.workspace / 'foo')
    (env.workspace / 'foo' / 'lib').mkdir()
    cmd_git_nested(f'clone {env.upstream.as_posix()}/bar lib/bar', cwd=env.workspace / 'foo')
    cmd_git_nested(f'clone {env.upstream.as_posix()}/foo lib/bar/foo', cwd=env.workspace / 'foo')

    bar_upstream = git_rev_parse(['--short', 'HEAD'], env.upstream / 'bar')
    foo_upstream = git_rev_parse(['--short', 'HEAD'], env.upstream / 'foo')
    pull_parent1 = git_rev_parse(['--short', 'HEAD~1'], env.workspace / 'foo')
    pull_parent2 = git_rev_parse(['--short', 'HEAD~2'], env.workspace / 'foo')
    pull_parent3 = git_rev_parse(['--short', 'HEAD~3'], env.workspace / 'foo')

    # Test status --all (non-recursive)
    result = cmd_git_nested('status --all', cwd=env.workspace / 'foo')
    assert result.stderr.strip() == ""
    assert result.stdout.strip() == textwrap.dedent(f"""\
        2 nested repositories:
        Git nested repository 'bar':
          Remote URL:      {env.upstream.as_posix()}/bar
          Upstream Ref:    {bar_upstream}
          Tracking Branch: master
          Pulled Commit:   {bar_upstream}
          Pull Parent:     {foo_upstream}
          Local Commits:   0
          Behind Upstream: 0
          Content:         same

        Git nested repository 'lib/bar':
          Remote URL:      {env.upstream.as_posix()}/bar
          Upstream Ref:    {bar_upstream}
          Tracking Branch: master
          Pulled Commit:   {bar_upstream}
          Pull Parent:     {pull_parent2}
          Local Commits:   0
          Behind Upstream: 0
          Content:         same""")

    # Test status --ALL (recursive)
    result = cmd_git_nested('status --ALL', cwd=env.workspace / 'foo')
    assert result.stderr.strip() == ""
    assert result.stdout.strip() == textwrap.dedent(f"""\
        4 nested repositories:
        Git nested repository 'bar':
          Remote URL:      {env.upstream.as_posix()}/bar
          Upstream Ref:    {bar_upstream}
          Tracking Branch: master
          Pulled Commit:   {bar_upstream}
          Pull Parent:     {foo_upstream}
          Local Commits:   0
          Behind Upstream: 0
          Content:         same

        Git nested repository 'bar/foo':
          Remote URL:      {env.upstream.as_posix()}/foo
          Upstream Ref:    {foo_upstream}
          Tracking Branch: master
          Pulled Commit:   {foo_upstream}
          Pull Parent:     {pull_parent3}
          Local Commits:   0
          Behind Upstream: 0
          Content:         same

        Git nested repository 'lib/bar':
          Remote URL:      {env.upstream.as_posix()}/bar
          Upstream Ref:    {bar_upstream}
          Tracking Branch: master
          Pulled Commit:   {bar_upstream}
          Pull Parent:     {pull_parent2}
          Local Commits:   0
          Behind Upstream: 0
          Content:         same

        Git nested repository 'lib/bar/foo':
          Remote URL:      {env.upstream.as_posix()}/foo
          Upstream Ref:    {foo_upstream}
          Tracking Branch: master
          Pulled Commit:   {foo_upstream}
          Pull Parent:     {pull_parent1}
          Local Commits:   0
          Behind Upstream: 0
          Content:         same""")

    # Test status --all again (should be same as first test)
    result = cmd_git_nested('status --all', cwd=env.workspace / 'foo')
    assert result.stderr.strip() == ""
    assert result.stdout.strip() == textwrap.dedent(f"""\
        2 nested repositories:
        Git nested repository 'bar':
          Remote URL:      {env.upstream.as_posix()}/bar
          Upstream Ref:    {bar_upstream}
          Tracking Branch: master
          Pulled Commit:   {bar_upstream}
          Pull Parent:     {foo_upstream}
          Local Commits:   0
          Behind Upstream: 0
          Content:         same

        Git nested repository 'lib/bar':
          Remote URL:      {env.upstream.as_posix()}/bar
          Upstream Ref:    {bar_upstream}
          Tracking Branch: master
          Pulled Commit:   {bar_upstream}
          Pull Parent:     {pull_parent2}
          Local Commits:   0
          Behind Upstream: 0
          Content:         same""")


def test_status_quiet(foo_bar_cloned):
    """Test nested status with --quiet flag"""
    env = foo_bar_cloned

    # Clone a nested
    cmd_git_nested(f'clone {env.upstream.as_posix()}/bar', cwd=env.workspace / 'foo')

    # -q trims the report down to the bare subdir list, but a report is what
    # `status` is for, so it is still printed.
    result = cmd_git_nested('--quiet status', cwd=env.workspace / 'foo')
    assert result.stderr.strip() == ""
    assert result.stdout.strip() == "bar"


def test_status_short_shows_local_work(foo_bar_cloned_and_nested):
    """One line per repository: local commits, upstream commits not pulled, and the content."""
    env = foo_bar_cloned_and_nested
    foo = env.workspace / 'foo'
    env.add_new_files('bar/from-foo', cwd=foo)
    env.add_new_files('Bar2', cwd=env.workspace / 'bar')
    env.run(['git', 'push'], cwd=env.workspace / 'bar')

    result = cmd_git_nested('status --short --fetch', cwd=foo)

    assert result.stdout.strip() == "bar 1 1 changed"


def test_status_ignores_files_only_ending_in_gitnested(foo_bar_cloned):
    """An ordinary file name is not a nested repository's metadata."""
    env = foo_bar_cloned
    foo = env.workspace / 'foo'
    env.add_new_files('docs/example.gitnested', cwd=foo)

    assert cmd_git_nested('status --all', cwd=foo).stdout.strip() == 'No nested repositories.'


def test_suffix_file_does_not_hide_nested_repo_from_all(foo_bar_cloned):
    """A lookalike marker in the parent must not hide the actual nested repo."""
    env = foo_bar_cloned
    foo = env.workspace / 'foo'
    env.add_new_files('libs/example.gitnested', cwd=foo)
    cmd_git_nested(['clone', (env.upstream / 'bar').as_posix(), 'libs/bar'], cwd=foo)

    assert cmd_git_nested('-q status --all', cwd=foo).stdout.strip() == 'libs/bar'
    assert cmd_git_nested('-q status --ALL', cwd=foo).stdout.strip() == 'libs/bar'
    assert 'libs/bar: fetched from' in cmd_git_nested('fetch --all', cwd=foo).output


def test_suffix_file_does_not_hide_nested_local_changes(foo_bar_cloned_and_nested):
    """A lookalike marker must not make changes in an ordinary folder disappear."""
    env = foo_bar_cloned_and_nested
    foo = env.workspace / 'foo'
    env.add_new_files('bar/docs/example.gitnested', 'bar/docs/guide.md', cwd=foo)

    assert cmd_git_nested('status --short', cwd=foo).stdout.strip() == 'bar 1 0 changed'

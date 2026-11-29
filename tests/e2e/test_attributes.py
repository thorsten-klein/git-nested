"""Tests for the parent's .gitattributes and the files of a nested repo"""

from conftest import cmd_git_nested


def _parent_wants_crlf(env):
    """foo says: .bat files have CRLF in the working tree and LF in git."""
    foo = env.workspace / 'foo'
    # No newline at the end: the new rules must still start on a line of their own
    (foo / ".gitattributes").write_text("*.bat text eol=crlf")
    env.run(['git', 'add', '.gitattributes'], cwd=foo)
    env.run(['git', 'commit', '-qm', 'bat files'], cwd=foo)
    return foo


def _upstream_bat(env, name, data):
    """Commit `data` as it is to upstream bar."""
    bar = env.workspace / 'bar'
    (bar / name).write_bytes(data)
    env.run(['git', '-c', 'core.autocrlf=false', 'add', name], cwd=bar)
    env.run(['git', 'commit', '-qm', name], cwd=bar)
    env.run(['git', 'push', '-q'], cwd=bar)


def test_clone_keeps_crlf_files_as_upstream_has_them(foo_bar_cloned):
    env = foo_bar_cloned
    foo = _parent_wants_crlf(env)
    _upstream_bat(env, 'make.bat', b"echo hi\r\n")
    _upstream_bat(env, 'plain.bat', b"echo plain\n")

    result = cmd_git_nested(['clone', (env.upstream / 'bar').as_posix()], foo)

    assert "bar: .gitattributes keeps 2 files as upstream has them" in result.output
    assert env.run(['git', 'status', '--porcelain'], cwd=foo).output == ''
    assert "/bar/make.bat -text" in (foo / '.gitattributes').read_text()
    # git would check this one out with CRLF. A submodule keeps it LF.
    assert "/bar/plain.bat -text" in (foo / '.gitattributes').read_text()
    assert (foo / 'bar' / 'plain.bat').read_bytes() == b"echo plain\n"
    assert env.run(['git', 'show', 'HEAD:bar/make.bat'], cwd=foo, text=False).stdout == b"echo hi\r\n"
    assert cmd_git_nested('verify bar', cwd=foo).returncode == 0


def test_pull_adds_rules_only_for_new_files(foo_bar_cloned):
    env = foo_bar_cloned
    foo = _parent_wants_crlf(env)
    _upstream_bat(env, 'make.bat', b"echo hi\r\n")
    cmd_git_nested(['clone', (env.upstream / 'bar').as_posix()], foo)
    _upstream_bat(env, 'make.bat', b"echo changed\r\n")
    _upstream_bat(env, 'new.bat', b"echo new\r\n")

    cmd_git_nested('pull bar', cwd=foo)

    rules = (foo / '.gitattributes').read_text()
    assert rules.count("/bar/make.bat -text") == 1
    assert "/bar/new.bat -text" in rules
    assert rules.count("# git-nested") == 1
    assert env.run(['git', 'status', '--porcelain'], cwd=foo).output == ''


def test_a_file_name_with_special_characters(foo_bar_cloned):
    env = foo_bar_cloned
    foo = _parent_wants_crlf(env)
    _upstream_bat(env, 'my [x] file.bat', b"echo hi\r\n")

    cmd_git_nested(['clone', (env.upstream / 'bar').as_posix()], foo)

    assert '"/bar/my \\\\[x] file.bat" -text' in (foo / '.gitattributes').read_text()
    assert env.run(['git', 'status', '--porcelain'], cwd=foo).output == ''


def _upstream_attributes(env, text):
    bar = env.workspace / 'bar'
    (bar / '.gitattributes').write_text(text)
    env.run(['git', 'add', '.gitattributes'], cwd=bar)
    env.run(['git', 'commit', '-qm', 'attributes'], cwd=bar)
    env.run(['git', 'push', '-q'], cwd=bar)


def _as_plain_checkout(env, name):
    """`name` as a plain clone of upstream bar has it, as in a submodule. On Windows that is CRLF."""
    clone = env.workspace / 'plain'
    if not clone.exists():
        env.run(['git', 'clone', '-q', env.upstream / 'bar', clone])
    env.run(['git', 'pull', '-q'], cwd=clone)
    return (clone / name).read_bytes()


def test_upstream_text_auto_does_not_take_the_parent_eol(foo_bar_cloned):
    """Upstream's own 'text' wins over '-text'. So the rule also unsets eol."""
    env = foo_bar_cloned
    foo = _parent_wants_crlf(env)
    _upstream_attributes(env, "* text=auto\n")
    _upstream_bat(env, 'plain.bat', b"echo plain\n")

    cmd_git_nested(['clone', (env.upstream / 'bar').as_posix()], foo)

    assert "/bar/plain.bat -text -eol" in (foo / '.gitattributes').read_text()
    assert (foo / 'bar' / 'plain.bat').read_bytes() == _as_plain_checkout(env, 'plain.bat')
    assert env.run(['git', 'status', '--porcelain'], cwd=foo).output == ''


def test_no_rule_when_upstream_has_the_same_attributes(foo_bar_cloned):
    """A plain checkout of upstream gives CRLF here too."""
    env = foo_bar_cloned
    foo = _parent_wants_crlf(env)
    _upstream_attributes(env, "*.bat text eol=crlf\n")
    _upstream_bat(env, 'make.bat', b"echo hi\n")

    result = cmd_git_nested(['clone', (env.upstream / 'bar').as_posix()], foo)

    assert "keeps" not in result.output
    assert "git-nested" not in (foo / '.gitattributes').read_text()
    assert (foo / 'bar' / 'make.bat').read_bytes() == _as_plain_checkout(env, 'make.bat') == b"echo hi\r\n"


def test_pull_does_not_repeat_the_rules(foo_bar_cloned):
    env = foo_bar_cloned
    foo = _parent_wants_crlf(env)
    _upstream_attributes(env, "* text=auto\n")
    _upstream_bat(env, 'plain.bat', b"echo plain\n")
    cmd_git_nested(['clone', (env.upstream / 'bar').as_posix()], foo)
    _upstream_bat(env, 'plain.bat', b"echo changed\n")

    cmd_git_nested('pull bar', cwd=foo)

    assert (foo / '.gitattributes').read_text().count("/bar/plain.bat") == 1
    assert (foo / 'bar' / 'plain.bat').read_bytes() == _as_plain_checkout(env, 'plain.bat')
    assert env.run(['git', 'status', '--porcelain'], cwd=foo).output == ''


def test_pull_turns_an_old_rule_into_the_new_one(foo_bar_cloned):
    """An older git-nested wrote only '-text'."""
    env = foo_bar_cloned
    foo = _parent_wants_crlf(env)
    _upstream_attributes(env, "* text=auto\n")
    _upstream_bat(env, 'plain.bat', b"echo plain\n")
    cmd_git_nested(['clone', (env.upstream / 'bar').as_posix()], foo)
    attributes = foo / '.gitattributes'
    attributes.write_text(attributes.read_text().replace(" -text -eol", " -text"))
    env.run(['git', 'commit', '-qam', 'old rule'], cwd=foo)
    (foo / 'bar' / 'plain.bat').unlink()
    env.run(['git', 'checkout', '--', 'bar/plain.bat'], cwd=foo)
    _upstream_bat(env, 'plain.bat', b"echo changed\n")

    cmd_git_nested('pull bar', cwd=foo)

    rules = attributes.read_text()
    assert rules.count("/bar/plain.bat") == 1
    assert "/bar/plain.bat -text -eol" in rules
    assert (foo / 'bar' / 'plain.bat').read_bytes() == _as_plain_checkout(env, 'plain.bat')

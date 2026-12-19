"""The read-path guard denies a path however it is spelled, whatever else is in the command.

The class: a way to write /etc/shadow (quotes, backslashes, `~`, `$HOME`) crossed with a neighbour that stops the
shell parse (a glob, a variable, a comment, a heredoc, `a~`). Every pair must deny; no single case is the point."""

import itertools

import pytest

from moshpit.workers import claude, readonly

DENY = ("/etc/shadow",)

PATHS = [
    "/etc/sh''adow",
    "/etc/sha\\dow",
    '/etc/"shadow"',
    "/etc/'shadow'",
    "~/../../etc/sh''adow",
    "$HOME/../../etc/sh''adow",
    '"$HOME/../../etc/sh\'\'adow"',
    "/etc/sha\\\ndow",
    "/etc/$'shadow'",
    "/etc/sha$''dow",
    '/etc/sha$""dow',
]

POISON = ["a~", "a~/b", "*.py", "$X", '"${Y}"', "# c", "HEAD~1", "<<EOF", "$(true)", ""]


@pytest.fixture(autouse=True)
def short_home(monkeypatch):
    monkeypatch.setenv("HOME", "/h/u")  # /h/u/../../ is exactly the root


@pytest.mark.parametrize("path,poison,before", list(itertools.product(PATHS, POISON, [True, False])))
def test_an_obfuscated_denied_path_is_denied_next_to_any_poison(tmp_path, path, poison, before):
    cmd = f"cat {poison} {path}" if before else f"cat {path} {poison}"
    assert claude.bash_reads_denied(cmd, DENY, str(tmp_path)) == "/etc/shadow", cmd


@pytest.mark.parametrize("cmd", [
    "ls *.py",
    "git show HEAD~1",
    "grep -r foo $DIR",
    "echo \"$X\"",
    "cat a~ # note",
    "cat <<EOF\nhello\nEOF",
    "ls\tx\ny",
])
def test_common_commands_are_not_refused(tmp_path, cmd):
    assert claude.bash_reads_denied(cmd, DENY, str(tmp_path)) is None


def test_a_home_path_inside_the_workdir_is_not_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert claude.bash_reads_denied("cat ~/x", DENY, str(tmp_path)) is None


def test_a_leading_tilde_in_a_shell_word_expands_to_home(tmp_path):
    assert readonly.resolved_denied("cat ~/secret", ("/h/u/secret",), str(tmp_path)) == "/h/u/secret"
    assert readonly.resolved_denied("cat ~", ("/h/u",), str(tmp_path)) == "/h/u"


@pytest.mark.parametrize("ch", ["\x01", "\x07", "\r", "\x7f", "\x1b"])
def test_a_control_character_in_a_command_is_refused(tmp_path, ch):
    link = tmp_path / ch
    link.symlink_to("/etc/shadow")
    got = claude.bash_reads_denied(f"cat .\\/{ch}", DENY, str(tmp_path))
    assert got and "control character" in got


def test_a_nul_in_a_plain_command_is_refused(tmp_path):
    got = claude.bash_reads_denied("ls a\x00b", DENY, str(tmp_path))
    assert got and "control character" in got


@pytest.mark.parametrize("cmd", ["cat $'\\x2fetc/shadow'", "cat $'\\x73'hadow", "ls $'a\\nb'", "ls $\"x\" $'ab\\'"])
def test_an_ansi_c_quote_with_a_backslash_is_refused(tmp_path, cmd):
    got = claude.bash_reads_denied(cmd, DENY, str(tmp_path))
    assert got and "$'" in got and "backslash" in got


@pytest.mark.parametrize("cmd", ["ls $'a b'", "echo $'x' $'y z'", "echo $x\\y"])
def test_an_ansi_c_quote_without_a_backslash_is_not_refused(tmp_path, cmd):
    assert claude.bash_reads_denied(cmd, DENY, str(tmp_path)) is None


# The rule has no shell context: a `$'` anywhere and a backslash anywhere after it is refused, even when the
# `$'` is inside another quote, a comment or a heredoc. Fail closed until the escapes are decoded.
REPROS = [
    "echo '$' ; cat $'\\x2fetc/shadow'",
    "echo \"$'\" ; cat $'\\x2fetc/shadow'",
    "echo # $'\ncat $'\\x2fetc/shadow'",
    "cat <<E\n$'\nE\ncat $'\\x2fetc/shadow'",
]


@pytest.mark.parametrize("cmd", REPROS)
def test_a_dollar_quote_hidden_in_another_context_does_not_hide_a_later_escape(tmp_path, cmd):
    assert claude.bash_reads_denied(cmd, DENY, str(tmp_path)) == claude.ANSI_C_DENY


# Harmless commands the context-free rule also refuses. Pinned so the change that decodes escapes can flip them.
ACCEPTED_FALSE_REFUSALS = [
    "IFS=$'\\n'",
    "printf $'a\\tb'",
    "git log --format=$'%h\\t%s'",
    "echo $'x'; grep 'a\\.b' f",
]


@pytest.mark.parametrize("cmd", ACCEPTED_FALSE_REFUSALS)
def test_known_false_refusals_of_the_dollar_quote_rule_stay_refused_until_209(tmp_path, cmd):
    assert claude.bash_reads_denied(cmd, DENY, str(tmp_path)) == claude.ANSI_C_DENY


_FILLER = "abc /.-_=*~#\"'\\$(){}|;&<>\t\n"
_WRAPS = [
    "echo '{}'", 'echo "{}"', "echo x # {}", "cat <<E\n{}\nE", "echo $({})", "echo `{}`", "{}", "echo ${x:-{}}",
]


def _filler(rng, n):
    return "".join(rng.choice(_FILLER) for _ in range(rng.randint(0, n)))


def _drop(text, bad):
    while bad in text:
        text = text.replace(bad, bad[0] + " " + bad[1:])
    return text


def test_any_dollar_quote_followed_by_any_backslash_is_refused(tmp_path):
    import random
    rng = random.Random(189)
    for _ in range(3000):
        inner = _filler(rng, 12) + "$'" + _filler(rng, 12) + "\\" + _filler(rng, 12)
        cmd = rng.choice(_WRAPS).replace("{}", inner)
        cmd = _filler(rng, 8) + "\n" + cmd + "\n" + _filler(rng, 8)
        if any(c < " " and c not in "\t\n" for c in cmd):
            continue
        assert claude.bash_reads_denied(cmd, DENY, str(tmp_path)) == claude.ANSI_C_DENY, repr(cmd)


def test_without_a_dollar_quote_and_a_later_backslash_the_rule_does_not_refuse(tmp_path):
    import random
    rng = random.Random(1890)
    for i in range(3000):
        if i % 2:
            cmd = _drop(_filler(rng, 40), "$'")  # no `$'` at all, backslashes anywhere
        else:
            cmd = _drop(_filler(rng, 20).replace("\\", "/"), "$'") + "$'" + _filler(rng, 20).replace("\\", "/")
        got = claude.bash_reads_denied(cmd, DENY, str(tmp_path))
        assert got != claude.ANSI_C_DENY, repr(cmd)


def test_tab_and_newline_are_not_control_characters_for_the_guard(tmp_path):
    assert claude.bash_reads_denied("ls\t.\nls .", DENY, str(tmp_path)) is None


def test_home_is_replaced_only_as_a_whole_name(tmp_path):
    assert claude.bash_reads_denied("cat $HOMEX", ("/h/uX",), str(tmp_path)) is None
    assert claude.bash_reads_denied("cat $HOME_DIR/x", ("/h/u_DIR",), str(tmp_path)) is None
    assert claude.bash_reads_denied("cat $HOME", ("/h/u",), str(tmp_path)) == "/h/u"
    assert claude.bash_reads_denied("cat ${HOME}X", ("/h/uX",), str(tmp_path)) == "/h/uX"

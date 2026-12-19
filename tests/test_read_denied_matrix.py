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
    assert claude.bash_reads_denied(cmd, DENY, str(tmp_path)) == readonly.OUTSIDE_DENY, cmd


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
    assert readonly.resolved_denied("cat ~/secret", ("/h/u/secret",), str(tmp_path)) == readonly.OUTSIDE_DENY
    assert readonly.resolved_denied("cat ~", ("/h/u",), str(tmp_path)) == readonly.OUTSIDE_DENY


@pytest.mark.parametrize("ch", ["\x01", "\x07", "\r", "\x7f", "\x1b"])
def test_a_control_character_in_a_command_is_refused(tmp_path, ch):
    link = tmp_path / ch
    link.symlink_to("/etc/shadow")
    got = claude.bash_reads_denied(f"cat .\\/{ch}", DENY, str(tmp_path))
    assert got and "control character" in got


def test_a_nul_in_a_plain_command_is_refused(tmp_path):
    got = claude.bash_reads_denied("ls a\x00b", DENY, str(tmp_path))
    assert got and "control character" in got


def _needs_parser(got):
    return bool(got) and "full shell parser" in got


@pytest.mark.parametrize("cmd", ["ls $'a b'", "echo $'x' $'y z'", "echo $x\\y", "eval ls", "sh -c 'ls'"])
def test_a_command_without_all_three_of_dollar_quote_backslash_is_not_refused(tmp_path, cmd):
    assert claude.bash_reads_denied(cmd, DENY, str(tmp_path)) is None


# The rule does no parsing: the raw command with a dollar sign, a single quote and a backslash (any order), or a
# re-parse (eval, source, `. file`, xargs, -exec, sh -c) with a dollar sign or a backslash, is refused.
# Every probe of the reviews is a row. Fail closed until the full shell parser.
REPROS = [
    "cat $'\\x2fetc/shadow'",                            # plain ANSI-C escape
    "cat $'\\x73'hadow",
    "echo '$' ; cat $'\\x2fetc/shadow'",                # `$'` inside single quotes
    "echo \"$'\" ; cat $'\\x2fetc/shadow'",             # inside double quotes
    "echo # $'\ncat $'\\x2fetc/shadow'",                # in a comment
    "cat <<E\n$'\nE\ncat $'\\x2fetc/shadow'",           # in a heredoc body
    "cat $\\\n'\\x2fetc/shadow'",                       # the dollar sign split by a line continuation
    "cat $\\\n\\\n'\\x2fetc/shadow'",                   # a double continuation
    "eval \"cat \\$\"\"'\\\\x2fetc/shadow'\"",          # eval rebuilds the quote
    "eval cat \\$\\'\\\\x2fetc/shadow\\'",
]


@pytest.mark.parametrize("cmd", REPROS)
def test_every_probe_of_the_reviews_is_refused(tmp_path, cmd):
    assert _needs_parser(claude.bash_reads_denied(cmd, DENY, str(tmp_path))), repr(cmd)


# Harmless commands the coarse rule refuses on purpose. Pinned so the full shell parser can flip them.
ACCEPTED_FALSE_REFUSALS = [
    "IFS=$'\\n'",
    "printf $'a\\tb'",
    "git log --format=$'%h\\t%s'",
    "echo $'x'; grep 'a\\.b' f",
    "awk '{print $1}' f | grep 'a\\.b'",                # `$` + `'` + `\` in two unrelated commands
    "sed 's/\\$x/y/' f",
    "grep -E '^\\s+$' f",
    "find . -name '*.py' -exec grep '\\bfoo' {} +",
    "echo \"$HOME\" | xargs -I{} printf '%s\\n' {}",    # a re-parse with a dollar sign
    "sh -c 'echo $0'",
    "bash -lc 'ls $PWD'",
    "source ./env.sh \\\n  && echo done",               # a re-parse with a backslash
]


@pytest.mark.parametrize("cmd", ACCEPTED_FALSE_REFUSALS)
def test_known_false_refusals_of_the_coarse_rule_stay_refused_until_the_full_parser(tmp_path, cmd):
    assert _needs_parser(claude.bash_reads_denied(cmd, DENY, str(tmp_path))), repr(cmd)


_FILLER = "abc /.-_=*~#\"'\\$(){}|;&<>\t\n"
_WRAPS = [
    "echo '{}'", 'echo "{}"', "echo x # {}", "cat <<E\n{}\nE", "echo $({})", "echo `{}`", "{}", "echo ${x:-{}}",
]
# Ingredients that join or rebuild a `$'` at run time: line continuations, eval, sh -c, variable-built quotes.
_INGREDIENTS = [
    "cat $\\\n'\\x2fetc/shadow'",
    "cat $\\\n\\\n'x'",
    "cat $\\\n\\\n\\\n'x'",
    "eval \"cat \\$\"\"'\\\\x2f'\"",
    "eval cat \\$\\'\\\\x2f\\'",
    "eval \"$cmd\"",
    "eval 'cat \\x2f'",
    "sh -c 'cat $x'",
    "sh -c \"cat \\$x\"",
    "bash -c \"echo $q\"",
    "zsh -c 'echo $q'",
    "dash -c 'echo $q'",
    "bash -lc 'echo $q'",
    "q=$(printf '\\047'); eval cat \\$q x \\$q",
    "q=$(printf \\\\047); eval \"cat $q\"",
    "q=\"'\"; cat $\\\n$q\\\\x2f$q",
    "source \"$f\"",
    "source ./a\\ b",
    ". \"$f\"",
    ". ./a\\ b",
    "echo x | xargs sh -c 'cat $1' _",
    "echo x | xargs -I{} echo \\{}",
    "find . -exec sh -c 'cat $0' {} \\;",
    "find . -exec cat {} \\;",
]


def _filler(rng, n):
    return "".join(rng.choice(_FILLER) for _ in range(rng.randint(0, n)))


def test_any_dollar_quote_backslash_or_reparse_with_dollar_or_backslash_is_refused(tmp_path):
    import random
    rng = random.Random(189)
    for i in range(3000):
        if i % 3:  # the three characters, in any order and any distance
            parts = ["$", "'", "\\"]
            rng.shuffle(parts)
            inner = _filler(rng, 12) + parts[0] + _filler(rng, 12) + parts[1] + _filler(rng, 12) + parts[2] + _filler(rng, 12)
        else:  # a joining or rebuilding ingredient
            inner = _filler(rng, 6) + "\n" + rng.choice(_INGREDIENTS) + "\n" + _filler(rng, 6)  # a command of its own
        cmd = rng.choice(_WRAPS).replace("{}", inner)
        cmd = _filler(rng, 8) + "\n" + cmd + "\n" + _filler(rng, 8)
        if any(c < " " and c not in "\t\n" for c in cmd):
            continue
        assert _needs_parser(claude.bash_reads_denied(cmd, DENY, str(tmp_path))), repr(cmd)


def test_every_ingredient_alone_is_refused(tmp_path):
    for cmd in _INGREDIENTS:
        assert _needs_parser(claude.bash_reads_denied(cmd, DENY, str(tmp_path))), repr(cmd)


def test_a_command_with_no_dollar_quote_capable_combination_is_not_refused(tmp_path):
    import random
    rng = random.Random(1890)
    for i in range(3000):
        omit = "$'\\"[i % 3]  # leave one of the three characters out: no `$'` can be built from the rest
        text = _filler(rng, 60).replace(omit, "/").replace(".", "/")  # no `. file` either
        got = claude.bash_reads_denied(text, DENY, str(tmp_path))
        assert not _needs_parser(got), repr(text)


def test_tab_and_newline_are_not_control_characters_for_the_guard(tmp_path):
    assert claude.bash_reads_denied("ls\t.\nls .", DENY, str(tmp_path)) is None


def test_home_is_replaced_only_as_a_whole_name(tmp_path):
    assert claude.bash_reads_denied("cat $HOMEX", ("/h/uX",), str(tmp_path)) is None
    assert claude.bash_reads_denied("cat $HOME_DIR/x", ("/h/u_DIR",), str(tmp_path)) is None
    assert claude.bash_reads_denied("cat $HOME", ("/h/u",), str(tmp_path)) == readonly.OUTSIDE_DENY
    assert claude.bash_reads_denied("cat ${HOME}X", ("/h/uX",), str(tmp_path)) == readonly.OUTSIDE_DENY

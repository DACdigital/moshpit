"""The PreToolUse hook .claude/hooks/no_heredoc_edits.py is a best-effort tripwire against file edits made through
the shell (worker brief, section 1). These tests pin what it must refuse and what it must leave alone.

The deny side is a generated matrix: program x option position x quoting x redirect operator x target form. The
allow side is a control list of reads and look-alikes that an over-eager hook would block: the hook loads for every
session in the repo, so a blocked read is a bug. Malformed payloads must fail closed.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
from itertools import product
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / ".claude" / "hooks" / "no_heredoc_edits.py"
SETTINGS = REPO / ".claude" / "settings.json"

_spec = importlib.util.spec_from_file_location("no_heredoc_edits_hook", HOOK)
assert _spec and _spec.loader
hook = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = hook  # dataclasses look the module up by name
_spec.loader.exec_module(hook)

ROOT = str(REPO)
SCRATCH = "/tmp/hook-matrix-scratch"
# HOME is the repo, so `~/x` lands inside it; SCR is a known scratch dir outside it; UNSET is deliberately absent.
ENV = {"HOME": ROOT, "SCR": SCRATCH, "PATH": os.environ.get("PATH", "")}
OUTSIDE_REL = os.path.relpath("/tmp/hook-matrix-rel", ROOT)  # ../../../../tmp/hook-matrix-rel


def verdict(command: str, cwd: str | None = ROOT) -> str | None:
    return hook.decide(command, cwd, ROOT, ENV)


def quote_variants(word: str) -> list[tuple[str, str]]:
    """The same word under bash quote removal: plain, single, double, empty-quote split, backslash."""
    return [
        ("plain", word),
        ("single", f"'{word}'"),
        ("double", f'"{word}"'),
        ("split", word[:1] + "''" + word[1:]),
        ("backslash", word[:1] + "\\" + word[1:]),
    ]


# --- deny matrix 1: in-place editors, option position and quoting -----------------------------------------------

INPLACE = {
    "sed": (["-i", "-i.bak", "--in-place", "-ni", "-Ei", "--in-place=.bak"],
            ["{p} {o} 's/a/b/' f.txt", "{p} 's/a/b/' {o} f.txt", "{p} 's/a/b/' f.txt {o}"]),
    "perl": (["-i", "-pi", "-pie", "-i.bak", "-ni"],
             ["{p} {o} -e 's/a/b/' f.txt", "{p} -e 's/a/b/' {o} f.txt", "{p} -e 's/a/b/' f.txt {o}"]),
    "ruby": (["-i", "-pi", "-i.bak"],
             ["{p} {o} -e 'puts 1' f.txt", "{p} -e 'puts 1' {o} f.txt", "{p} -e 'puts 1' f.txt {o}"]),
    "awk": (["-i inplace", "-iinplace"],
            ["{p} {o} '{{print}}' f.txt", "{p} '{{print}}' {o} f.txt", "{p} '{{print}}' f.txt {o}"]),
}


def _inplace_cases() -> list[tuple[str, str]]:
    cases = []
    for prog, (opts, templates) in INPLACE.items():
        for opt, (ti, template), (pq, p), (oq, _) in product(opts, enumerate(templates), quote_variants(prog),
                                                              quote_variants("-i")):
            o = opt if " " in opt or oq == "plain" else _requote_option(opt, oq)
            cases.append((f"{prog} {opt} pos{ti} prog-{pq} opt-{oq}", template.format(p=p, o=o)))
    return cases


def _requote_option(opt: str, how: str) -> str:
    if how == "single":
        return f"'{opt}'"
    if how == "double":
        return f'"{opt}"'
    if how == "split":
        return opt[:2] + "''" + opt[2:]
    return opt[:1] + "\\" + opt[1:]


INPLACE_CASES = _inplace_cases()


@pytest.mark.parametrize("what,command", INPLACE_CASES, ids=[w for w, _ in INPLACE_CASES])
def test_in_place_editing_is_denied_wherever_the_option_sits(what, command):
    assert verdict(command), command


# --- deny matrix 2: programs that write to a path, by target form ------------------------------------------------

PATH_PROGRAMS = {
    "tee": "echo hi | {p} {t}",
    "cp": "{p} /tmp/a {t}",
    "mv": "{p} /tmp/a {t}",
    "rm": "{p} -rf {t}",
    "install": "{p} -m 644 /tmp/a {t}",
    "ln": "{p} -s /tmp/a {t}",
    "truncate": "{p} -s 0 {t}",
    "touch": "{p} {t}",
    "mkdir": "{p} -p {t}",
    "dd": "{p} if=/dev/zero of={t}",
}
REPO_NAME = REPO.name
INSIDE_TARGETS = {
    "relative": "src/app.py",
    "dot-relative": "./notes.md",
    "bare": "a.py",
    "absolute": f"{ROOT}/src/app.py",
    "pwd": "$PWD/x",
    "braced-pwd": "${PWD}/x",
    "tilde": "~/x",
    "dotdot": f"../{REPO_NAME}/x",
    "dotdot-up-down": f"/tmp/../{ROOT.lstrip('/')}/x",
    "glob": "src/*",
    "glob-root": "*.md",
    "brace": "{a,b}.txt",
    "brace-escape": "{/tmp/ok,src}/x",
    "unset-variable": "$UNSET_DIR/x",
    "substitution": "$(echo x)",
    "backticks": "`echo x`",
    "quoted-relative": '"src/app.py"',
    "ui": "ui/src/x.ts",
    "scripts": "scripts/x.sh",
    "claude-settings": ".claude/settings.json",
}


def _path_program_cases() -> list[tuple[str, str]]:
    cases = []
    for prog, template in PATH_PROGRAMS.items():
        for (pq, shown), (tname, target) in product(quote_variants(prog), INSIDE_TARGETS.items()):
            cases.append((f"{prog} prog-{pq} target-{tname}", template.format(p=shown, t=target)))
    return cases


PATH_CASES = _path_program_cases()


@pytest.mark.parametrize("what,command", PATH_CASES, ids=[w for w, _ in PATH_CASES])
def test_a_write_program_aimed_into_the_repo_or_at_an_unresolvable_path_is_denied(what, command):
    assert verdict(command), command


OUTSIDE_TARGETS = ["/tmp/x", "/tmp/a/../b", "$SCR/x", "${SCR}/x", "/tmp/*.log", "/tmp/{a,b}.txt", OUTSIDE_REL + "/x",
                   '"/tmp/quoted"', "/dev/null"]


@pytest.mark.parametrize("prog,target", list(product(PATH_PROGRAMS, OUTSIDE_TARGETS)))
def test_a_write_program_aimed_at_scratch_outside_the_repo_is_allowed(prog, target):
    assert verdict(PATH_PROGRAMS[prog].format(p=prog, t=target)) is None


def test_a_symlink_into_the_repo_does_not_hide_the_target(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(REPO)
    for command in (f"echo hi > {link}/x", f"cp /tmp/a {link}/x", f"rm {link}/x", f"tee {link}/src/a.py"):
        assert verdict(command), command
    assert verdict(f"echo hi > {tmp_path}/plain.txt") is None


# --- deny matrix 3: redirects, operator x target form x position ----------------------------------------------

REDIRECT_OPS = [">", ">>", ">|", "1>", "2>", "&>", "&>>", "<>", "3<>", "2>>"]
REDIRECT_CONTEXTS = {
    "plain": "echo hi {r}",
    "after-and": "true && echo hi {r}",
    "in-subshell-text": 'echo "$(echo hi {r})"',
    "before-command": "{r} echo hi",
}
REDIRECT_TARGETS = {k: v for k, v in INSIDE_TARGETS.items() if k not in ("claude-settings",)}
REDIRECT_TARGETS["claude-settings"] = ".claude/settings.json"
REDIRECT_TARGETS["no-space"] = "src/a.py"


def _redirect_cases() -> list[tuple[str, str]]:
    cases = []
    for op, (cname, context), (tname, target) in product(REDIRECT_OPS, REDIRECT_CONTEXTS.items(),
                                                         REDIRECT_TARGETS.items()):
        glue = "" if tname == "no-space" else " "
        cases.append((f"{op} {cname} {tname}", context.format(r=f"{op}{glue}{target}")))
    return cases


REDIRECT_CASES = _redirect_cases()


@pytest.mark.parametrize("what,command", REDIRECT_CASES, ids=[w for w, _ in REDIRECT_CASES])
def test_a_redirect_into_the_repo_or_to_an_unresolvable_target_is_denied(what, command):
    assert verdict(command), command


REDIRECT_OUTSIDE = ["/dev/null", "/tmp/x", "$SCR/x", "${SCR}/x", "/tmp/*.log", "/tmp/{a,b}", OUTSIDE_REL + "/x",
                    '"/tmp/with space"', "/dev/stderr"]


@pytest.mark.parametrize("op,context,target", list(product(REDIRECT_OPS, REDIRECT_CONTEXTS, REDIRECT_OUTSIDE)))
def test_a_redirect_to_a_path_outside_the_repo_is_allowed(op, context, target):
    assert verdict(REDIRECT_CONTEXTS[context].format(r=f"{op} {target}")) is None


def test_a_relative_redirect_follows_cd():
    assert verdict("cd /tmp && echo hi > f") is None
    assert verdict("cd /tmp && echo hi > src/f") is None
    assert verdict(f"cd {ROOT}/src && echo hi > f")
    assert verdict("cd src && echo hi > f")
    assert verdict("cd $UNSET && echo hi > f")
    assert verdict("(cd /tmp; true); echo hi > src/f")  # the subshell's cd does not outlive it


def test_a_relative_redirect_is_judged_against_the_payload_cwd():
    assert verdict("echo hi > src/app.py", cwd="/tmp") is None  # /tmp/src/app.py is not in the repo
    assert verdict("echo hi > src/app.py", cwd=f"{ROOT}/tests")
    assert verdict("echo hi > x", cwd=None)  # unknown cwd: cannot prove it is outside


def test_descriptor_duplication_is_not_a_file_write():
    assert verdict("python3 tools/x.py 2>&1 | head") is None
    assert verdict("echo hi >&2") is None
    assert verdict("echo hi 2>&1 >/dev/null") is None


# --- deny matrix 4: interpreter one-liners and stdin scripts -------------------------------------------------

PY_WRITES = ["open('f','w')", "open('f', 'a')", "open('f','r+')", "open('f','x')", "open('f', mode='wb')",
             "p.write_text('x')", "p.write_bytes(b'x')", "p.unlink()", "os.remove('f')", "os.rename('a','b')",
             "os.replace('a','b')", "f.truncate()", "os.system('ls')", "subprocess.run(['ls'])",
             "shutil.copy('a','b')", "f.write('x')"]
PY_FLAGS = ["-c", "-Ic", "-Bc", "-sIc", "-OOc"]
NODE_WRITES = ["fs.writeFileSync('f','x')", "fs.appendFileSync('f','x')", "fs.copyFileSync('a','b')",
               "fs.unlinkSync('f')", "fs.rmSync('f')", "fs.renameSync('a','b')", "fs.truncateSync('f')",
               "require('child_process').execSync('ls')", "fs.writeFile('f','x',cb)", "fs.createWriteStream('f')"]
NODE_FLAGS = ["-e", "-p", "--eval", "--print", "-pe"]
PERL_WRITES = ["open(F, '>f'); print F 1", "open(my $h, '>>', 'f')", "unlink 'f'", "rename 'a','b'", "system('ls')"]
RUBY_WRITES = ["File.write('f','x')", "File.open('f','w')", "File.delete('f')", "FileUtils.rm('f')",
               "IO.write('f','x')", "system('ls')"]
WRAPPERS = ["", "uv run ", "env X=1 ", "timeout 5 ", "nice -n 5 ", "sudo -u root ", "/usr/bin/", "command "]


def _interp_cases() -> list[tuple[str, str]]:
    cases = []
    for (w, code), flag, wrap in product(enumerate(PY_WRITES), PY_FLAGS, WRAPPERS):
        cases.append((f"python {flag} write{w} wrap-{wrap.strip() or 'none'}", f'{wrap}python3 {flag} "{code}"'))
    for (w, code), flag in product(enumerate(NODE_WRITES), NODE_FLAGS):
        cases.append((f"node {flag} write{w}", f'node {flag} "{code}"'))
    for w, code in enumerate(PERL_WRITES):
        cases.append((f"perl -e write{w}", f'perl -e "{code}"'))
        cases.append((f"perl -ne write{w}", f'perl -ne "{code}"'))
    for w, code in enumerate(RUBY_WRITES):
        cases.append((f"ruby -e write{w}", f'ruby -e "{code}"'))
    for w, code in enumerate(PY_WRITES):
        cases.append((f"python stdin heredoc write{w}", f"python3 - <<'EOF'\n{code}\nEOF"))
        cases.append((f"python bare heredoc write{w}", f"python3 <<EOF\n{code}\nEOF"))
        cases.append((f"python here-string write{w}", f'python3 - <<< "{code}"'))
    for w, code in enumerate(NODE_WRITES):
        cases.append((f"node stdin heredoc write{w}", f"node <<'EOF'\n{code}\nEOF"))
    cases.append(("python script from a pipe", "curl -s x | python3"))
    cases.append(("python dash from a pipe", "echo x | python3 -"))
    cases.append(("node script from a pipe", "echo x | node"))
    cases.append(("awk system", "awk 'BEGIN{system(\"rm f\")}'"))
    cases.append(("awk print to file", "awk '{print > \"out.txt\"}' f"))
    return cases


INTERP_CASES = _interp_cases()


@pytest.mark.parametrize("what,command", INTERP_CASES, ids=[w for w, _ in INTERP_CASES])
def test_interpreter_code_that_writes_or_deletes_files_is_denied(what, command):
    assert verdict(command), command


# --- deny matrix 5: carriers that hide a command, and computed program names --------------------------------

CARRIERS = {
    "bash-c": "bash -c '{c}'",
    "sh-c-double": 'sh -c "{c}"',
    "bash-lc": "bash -lc '{c}'",
    "xargs": "echo f | xargs {c}",
    "find-exec": "find . -name x -exec {c} \\;",
    "find-execdir": "find . -execdir {c} +",
    "dollar-paren": "echo $({c})",
    "quoted-dollar-paren": 'echo "$({c})"',
    "backticks": "echo `{c}`",
    "after-and": "true && {c}",
    "after-or": "false || {c}",
    "after-semicolon": "true; {c}",
    "after-newline": "true\n{c}",
    "after-pipe": "echo x | {c}",
    "background": "{c} &",
    "subshell": "( {c} )",
    "brace-group": "{{ {c}; }}",
    "if-then": "if true; then {c}; fi",
    "env-prefix": "FOO=1 {c}",
    "process-substitution": "cat <({c})",
    "heredoc-expansion": "cat <<EOF\n$({c})\nEOF",
    "nested": "bash -c \"sh -c '{c}'\"",
}
PAYLOADS = {
    "sed -i": "sed -i s/a/b/ f.txt",
    "perl -pi": "perl -pi -e s/a/b/ f.txt",
    "tee": "tee src/a.py",
    "python write": 'python3 -c "os.system(1)"',
}


@pytest.mark.parametrize("carrier,payload", list(product(CARRIERS, PAYLOADS)),
                         ids=[f"{c} / {p}" for c, p in product(CARRIERS, PAYLOADS)])
def test_a_denied_command_stays_denied_inside_a_carrier(carrier, payload):
    command = CARRIERS[carrier].replace("{{", "\x00").replace("}}", "\x01").format(c=PAYLOADS[payload]) \
        .replace("\x00", "{").replace("\x01", "}")
    assert verdict(command), command


def _nested(command: str, levels: int) -> str:
    for _ in range(levels):
        command = "bash -c " + shlex.quote(command)
    return command


OTHER_DENY = [
    ("ed", "printf 'a\\nb\\n.\\nw\\n' | ed f.txt"),
    ("ex", "ex -sc 'wq' f.txt"),
    ("vim -c", "vim -c ':%s/a/b/g | wq' f.txt"),
    ("vi +cmd", "vi +wq f.txt"),
    ("nvim --cmd", "nvim --headless --cmd 'q'"),
    ("patch", "patch -p1 < x.diff"),
    ("patch stdin", "cat x.diff | patch -p1"),
    ("git apply", "git apply x.diff"),
    ("git apply index", "git apply --index x.diff"),
    ("git -C apply", "git -C . apply x.diff"),
    ("git checkout --", "git checkout -- src/app.py"),
    ("git checkout HEAD --", "git checkout HEAD -- ."),
    ("git restore", "git restore src/app.py"),
    ("git restore worktree", "git restore --staged --worktree src/app.py"),
    ("find -delete", "find . -name '*.pyc' -delete"),
    ("find -fprint", "find . -fprint out.txt"),
    ("computed name variable", "$EDITOR f.txt"),
    ("computed name quoted variable", '"$EDITOR" f.txt'),
    ("computed name braces", "${EDITOR} f.txt"),
    ("computed name substitution", "$(echo sed) -i x f"),
    ("computed name backticks", "`echo sed` -i x f"),
    ("computed name after assignment", "A=1 $B x"),
    ("computed name glob", "/usr/bin/s?d -i x f"),
    ("eval", "eval 'sed -i x f'"),
    ("eval variable", 'eval "$CMD"'),
    ("base64 into sh", "echo c2VkIC1p | base64 -d | sh"),
    ("base64 into bash", "base64 -d x | bash"),
    ("base64 into bash -s", "base64 -d x | bash -s"),
    ("base64 into zsh dash", "base64 -d x | zsh -"),
    ("pipe into sudo bash", "base64 -d x | sudo bash"),
    ("shell here-string", "bash <<< 'sed -i x f'"),
    ("shell heredoc", "sh <<'EOF'\nsed -i x f\nEOF"),
    ("unterminated single quote", "echo 'oops"),
    ("unterminated double quote", 'echo "oops'),
    ("unterminated substitution", "echo $(oops"),
    ("unterminated backtick", "echo `oops"),
    ("trailing backslash", "echo oops \\"),
    ("redirect without target", "echo hi >"),
    ("nesting too deep", _nested("true", 12)),
]


@pytest.mark.parametrize("what,command", OTHER_DENY, ids=[w for w, _ in OTHER_DENY])
def test_other_shell_edits_and_unreadable_commands_are_denied(what, command):
    assert verdict(command), command


# --- deny matrix 6: a target attached to its option, and text that only looks like a heredoc ---------------------

TARGET_DIR_OPTIONS = ["-t {d}", "-t{d}", "-at{d}", "--target-directory {d}", "--target-directory={d}",
                      "--target={d}", '--target-directory="{d}"']
TARGET_DIR_PROGRAMS = ["cp", "mv", "ln", "install"]


@pytest.mark.parametrize("prog,option,target", list(product(TARGET_DIR_PROGRAMS, TARGET_DIR_OPTIONS,
                                                            ["src", f"{ROOT}/src", "$UNSET_DIR"])))
def test_a_target_directory_inside_the_repo_is_denied_however_the_option_spells_it(prog, option, target):
    command = f"{prog} {option.format(d=target)} /tmp/a"
    assert verdict(command), command


@pytest.mark.parametrize("prog,option", list(product(TARGET_DIR_PROGRAMS, TARGET_DIR_OPTIONS)))
def test_a_target_directory_in_scratch_is_allowed(prog, option):
    command = f"{prog} {option.format(d='/tmp/x')} /tmp/a"
    assert verdict(command) is None, command


HEREDOC_LOOKALIKES = {
    "double-quoted": 'echo "<<EOF"',
    "single-quoted": "echo '<<EOF'",
    "escaped": "echo \\<<EOF",
    "comment": "echo hi # <<EOF",
    "comment-after-separator": "true;# <<EOF",
    "quoted-after-substitution": 'echo "$(date) <<EOF"',
}


@pytest.mark.parametrize("lookalike,payload", list(product(HEREDOC_LOOKALIKES, PAYLOADS)))
def test_text_that_only_looks_like_a_heredoc_does_not_hide_the_next_lines(lookalike, payload):
    command = f"{HEREDOC_LOOKALIKES[lookalike]}\n{PAYLOADS[payload]}\nEOF"
    assert verdict(command), command


def test_a_real_heredoc_body_with_unbalanced_quotes_is_still_not_judged():
    for command in ("git commit -m \"$(cat <<'EOF'\ndon't use sed -i ) here\nEOF\n)\"",
                    "cat <<'A' <<\"B\" > /tmp/n\nit's\nA\n(\nB",
                    "x=$(cat <<EOF\nsay \"no\nEOF\n); echo ok"):
        assert verdict(command) is None, command


# --- no over-denial: the control list ---------------------------------------------------------------------------

ALLOW = [
    ("grep for sed -i", 'grep "sed -i" docs/worker-brief-template.md'),
    ("grep -r for sed -i", "grep -rn 'sed -i' ."),
    ("git log --grep", "git log --grep='sed -i' --oneline"),
    ("git log --grep split", "git log --grep 'perl -pi' -n 5"),
    ("git commit message mentioning sed -i", 'git commit -m "Refuse sed -i and tee in the hook"'),
    ("git commit heredoc message", "git commit -m \"$(cat <<'EOF'\nStop sed -i and python heredocs\nEOF\n)\""),
    ("git commit heredoc with python text", "git commit -m \"$(cat <<'EOF'\nopen('f','w') is refused\nEOF\n)\""),
    ("echo mentioning sed -i", "echo 'use sed -i'"),
    ("echo mentioning a redirect", "echo 'x > src/app.py'"),
    ("printf mentioning tee", "printf '%s\\n' \"run tee src/a.py\""),
    ("python stdout.write", "python3 -c \"import sys; sys.stdout.write('x')\""),
    ("python stderr.write", "python3 -c \"import sys; sys.stderr.write('x')\""),
    ("python -Ic stdout.write", "python3 -Ic \"import sys; sys.stdout.write('x')\""),
    ("node stdout.write", "node -e \"process.stdout.write('x')\""),
    ("node console.log", "node -p \"1 + 1\""),
    ("python print", 'python3 -c "print(1 + 1)"'),
    ("python reading a file", "python3 -c \"print(open('src/app.py').read())\""),
    ("python open with r", "python3 -c \"print(open('f', 'r').read())\""),
    ("python open with rb", "python3 -c \"print(open('f', 'rb').read())\""),
    ("python -m module", "python3 -m json.tool x.json"),
    ("python with a -c after the script", "python3 tools/x.py -c conf.toml"),
    ("python script", "python3 tools/check_schema_versions.py --base origin/main"),
    ("python read-only heredoc", "python3 - <<'EOF'\nprint('hi')\nEOF"),
    ("python read-only here-string", "python3 - <<< \"print('hi')\""),
    ("perl filter", "perl -ne 'print if /x/' src/app.py"),
    ("perl -e print", "perl -e 'print 1'"),
    ("ruby -e puts", "ruby -e 'puts 1'"),
    ("sed without -i", "sed -n 's/x/y/p' src/app.py"),
    ("sed -e expressions", "sed -e 's/a/b/' -e 's/c/d/' src/app.py"),
    ("sed -E", "sed -E 's/(a)/\\1/' src/app.py"),
    ("sed pattern containing -i", "sed -n '/-i/p' src/app.py"),
    ("awk print", "awk '{print $1}' f.txt"),
    ("awk comparison", "awk '$1 > 5 {print}' f.txt"),
    ("read-only heredoc to scratch outside the repo", f"cat <<'EOF' > {SCRATCH}/note.txt\nsed -i x f\nEOF"),
    ("read-only heredoc to scratch variable", "cat <<'EOF' > $SCR/note.txt\nplain text\nEOF"),
    ("redirect to /dev/null", "scripts/check-tracker-ids.sh > /dev/null"),
    ("redirect both to /dev/null", "git fetch >/dev/null 2>&1"),
    ("redirect to tmp", "echo x > /tmp/out.txt"),
    ("redirect stderr into stdout", "python3 tools/x.py 2>&1 | head"),
    ("input redirect from a repo file", "wc -l < src/app.py"),
    ("input redirect with heredoc", "wc -l <<'EOF'\na\nb\nEOF"),
    ("git status", "git status"),
    ("git status short", "git status --short"),
    ("git diff", "git diff origin/main --stat"),
    ("git add and commit", "git add -A && git commit -m 'One line'"),
    ("git checkout a branch", "git checkout main"),
    ("git checkout -b", "git checkout -b develop/new"),
    ("git restore --staged", "git restore --staged src/app.py"),
    ("git apply --check", "git apply --check x.diff"),
    ("git push", "git push origin HEAD:develop/x"),
    ("git fetch", "git fetch origin"),
    ("git merge", "git merge origin/main"),
    ("git -C status", "git -C . status"),
    ("test entry point", "scripts/test.sh tests/test_x.py -q"),
    ("test entry point with basetemp", "scripts/test.sh tests/test_x.py --basetemp=/tmp/bt -q"),
    ("check scripts", "scripts/check-tracker-ids.sh && scripts/check-git-config.sh"),
    ("ruff", "uv run ruff check ."),
    ("mypy", "uv run mypy src"),
    ("gh pr edit", "gh pr edit 99 --body-file /tmp/body.md"),
    ("gh api with jq", "gh api repos/o/r/pulls/1/reviews --jq '.[-1].body'"),
    ("ls and cat", "ls -la src | head && cat README.md"),
    ("find without exec", "find . -name '*.py' -newer x"),
    ("find -exec grep", "find src -name '*.py' -exec grep -l x {} +"),
    ("xargs grep", "git ls-files | xargs grep -n foo"),
    ("bash -c harmless", "bash -c 'echo hi'"),
    ("bash script file", "bash scripts/test.sh"),
    ("env then read", "env FOO=1 git status"),
    ("cd then read", "cd src && ls"),
    ("cd then scratch write", "cd /tmp && echo x > f"),
    ("test command with brackets", "[ -f x ] && echo y"),
    ("for loop reading", "for f in a b; do echo $f; done"),
    ("quoted glob argument", "ls 'src/*'"),
    ("subshell reading", "(cd src; ls)"),
    ("substitution in args", "echo $(git rev-parse HEAD)"),
    ("variable in args", "echo $HOME"),
    ("comment mentioning sed -i", "echo hi # sed -i x f"),
    ("empty command", ""),
    ("cp scratch to scratch", "cp /tmp/a /tmp/b"),
    ("rm scratch", "rm -rf /tmp/hook-matrix-scratch"),
    ("mkdir scratch variable", "mkdir -p $SCR/sub"),
    ("tee to scratch", "echo x | tee /tmp/log.txt"),
    ("tee to dev null", "echo x | tee /dev/null"),
    ("truncate scratch", "truncate -s 0 /tmp/x"),
    ("install scratch", "install -m 644 /tmp/a /tmp/b"),
    ("dd to scratch", "dd if=/dev/zero of=/tmp/x bs=1 count=1"),
    ("dd to stdout", "dd if=src/app.py"),
    ("patch dry run", "patch --dry-run -p1 < x.diff"),
    ("vim without commands", "vim --version"),
    ("process substitution reading", "diff <(git show a:f) <(git show b:f)"),
]


@pytest.mark.parametrize("what,command", ALLOW, ids=[w or "empty" for w, _ in ALLOW])
def test_a_command_that_does_not_write_files_through_the_shell_passes(what, command):
    assert verdict(command) is None, command


# --- the hook protocol ------------------------------------------------------------------------------------------

def payload(command, **extra) -> str:
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": ROOT,
                       "tool_input": {"command": command}, **extra})


def denied(out) -> bool:
    return bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_a_deny_names_the_brief_section_and_the_two_tools_and_echoes_no_path():
    for command in ("sed -i x src/app.py", f"echo hi > {ROOT}/src/app.py", "cp a /home/someone/x/y",
                    "tee secret/path", "python3 -c \"open('/etc/passwd','w')\""):
        out = hook.run(payload(command), root=ROOT, env=ENV)
        assert denied(out), command
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        assert "section 1" in reason and "Edit" in reason and "Write" in reason, reason
        assert ROOT not in reason and "/home" not in reason and "/etc" not in reason and "secret" not in reason, reason


MALFORMED = [
    ("empty input", ""),
    ("not json", "not json at all"),
    ("truncated json", '{"tool_name": "Bash", "tool_in'),
    ("json list", "[]"),
    ("json string", '"sed -i x f"'),
    ("json number", "42"),
    ("json null", "null"),
    ("json true", "true"),
    ("empty object", "{}"),
    ("no tool name", json.dumps({"tool_input": {"command": "ls"}})),
    ("tool name not a string", json.dumps({"tool_name": 7, "tool_input": {"command": "ls"}})),
    ("no tool input", json.dumps({"tool_name": "Bash"})),
    ("tool input null", json.dumps({"tool_name": "Bash", "tool_input": None})),
    ("tool input a string", json.dumps({"tool_name": "Bash", "tool_input": "ls"})),
    ("tool input a list", json.dumps({"tool_name": "Bash", "tool_input": ["ls"]})),
    ("no command", json.dumps({"tool_name": "Bash", "tool_input": {}})),
    ("command null", json.dumps({"tool_name": "Bash", "tool_input": {"command": None}})),
    ("command a number", json.dumps({"tool_name": "Bash", "tool_input": {"command": 5}})),
    ("command a list", json.dumps({"tool_name": "Bash", "tool_input": {"command": ["ls"]}})),
    ("command an object", json.dumps({"tool_name": "Bash", "tool_input": {"command": {"a": 1}}})),
]


@pytest.mark.parametrize("what,raw", MALFORMED, ids=[w for w, _ in MALFORMED])
def test_a_malformed_payload_fails_closed(what, raw):
    assert denied(hook.run(raw, root=ROOT, env=ENV))


def test_bad_input_on_the_real_entry_point_prints_a_deny_and_exits_zero():
    for raw in ("not json", "[]", json.dumps({"tool_name": "Bash", "tool_input": {"command": 5}})):
        r = subprocess.run([sys.executable, str(HOOK)], input=raw, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny", raw


def test_an_internal_error_fails_closed(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(hook, "decide", boom)
    assert denied(hook.run(payload("ls"), root=ROOT, env=ENV))


def test_main_denies_when_the_run_itself_blows_up(monkeypatch, capsys):
    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(hook, "run", boom)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(payload("ls")))
    assert hook.main() == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_an_allowed_command_prints_nothing_on_the_real_entry_point():
    r = subprocess.run([sys.executable, str(HOOK)], input=payload("git status"), capture_output=True, text=True,
                       timeout=30)
    assert r.returncode == 0 and not r.stdout.strip(), r.stderr


def test_a_non_bash_tool_is_not_checked():
    raw = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Write",
                      "tool_input": {"file_path": "/x/src/app.py", "content": "sed -i"}})
    assert hook.run(raw, root=ROOT, env=ENV) is None


def test_another_hook_event_is_not_checked():
    raw = json.dumps({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "sed -i x f"}})
    assert hook.run(raw, root=ROOT, env=ENV) is None


def test_the_settings_register_the_hook_for_the_bash_tool():
    s = json.loads(SETTINGS.read_text())
    entries = s["hooks"]["PreToolUse"]
    assert any(e["matcher"] == "Bash" and any("no_heredoc_edits.py" in h.get("command", "")
                                              for h in e["hooks"]) for e in entries)


def test_the_brief_calls_the_hook_a_best_effort_tripwire():
    brief = (REPO / "docs" / "worker-brief-template.md").read_text()
    assert "best-effort tripwire" in brief and "enforces" not in brief

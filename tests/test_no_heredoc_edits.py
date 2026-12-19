"""The PreToolUse hook .claude/hooks/no_heredoc_edits.py refuses Bash commands that write files through the
shell: heredocs or -c/-e one-liners of python/perl/node/ruby that carry file-writing code, sed -i, perl -i, and
redirects into src/, tests/ or docs/. The worker brief (docs/worker-brief-template.md, section 1) says to use
the Edit and Write tools; the hook is the enforcement, registered in .claude/settings.json for the Bash tool.
`git commit -m "$(cat <<'EOF' ... EOF)"` is a heredoc to cat, not to an interpreter: it stays allowed.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / ".claude" / "hooks" / "no_heredoc_edits.py"
SETTINGS = REPO / ".claude" / "settings.json"

DENY = [
    ("heredoc into python that writes", "python3 - <<'EOF'\nopen('src/app.py', 'w').write('x = 1')\nEOF"),
    ("heredoc into python that copies", "python3 - <<'PY'\nimport shutil\nshutil.copy('notes.md', 'src/notes.md')\nPY"),
    ("python -c that writes", "python3 -c \"open('tests/test_x.py', 'w').write('def test_x(): pass')\""),
    ("python -c that removes", "python3 -c \"import os; os.remove('src/old.py')\""),
    ("perl -e that writes", "perl -e 'open(F, \">src/x.pl\"); print F \"x\";'"),
    ("node --eval that writes", "node --eval 'require(\"fs\").writeFileSync(\"docs/x.md\", \"hi\")'"),
    ("ruby -e that writes", "ruby -e 'File.write(\"src/x.rb\", \"x\")'"),
    ("sed -i", "sed -i 's/x/y/' src/app.py"),
    ("sed --in-place", "sed --in-place 's/x/y/' src/app.py"),
    ("sed -i with a suffix", "sed -i.bak 's/x/y/' src/app.py"),
    ("sed -i inside find -exec", "find src -name '*.py' -exec sed -i 's/x/y/' {} +"),
    ("perl -i", "perl -i -pe 's/x/y/' src/app.py"),
    ("redirect into src", "echo 'x = 1' > src/app.py"),
    ("append redirect into tests", "echo 'pass' >> tests/test_x.py"),
    ("quoted redirect into src", "echo x > \"src/app.py\""),
    ("redirect into docs", "git log --oneline > docs/log.txt"),
]

ALLOW = [
    ("git commit heredoc", "git commit -m \"$(cat <<'EOF'\nFix the parser\n\nOne line body here\nEOF\n)\""),
    ("plain python script", "python3 tools/check_schema_versions.py --base origin/main"),
    ("python -c without writes", "python3 -c \"print(1 + 1)\""),
    ("python -c reading", "python3 -c \"print(open('src/app.py').read())\""),
    ("heredoc without write code", "python3 - <<'EOF'\nprint('hi')\nEOF"),
    ("sed without -i", "sed -n 's/x/y/p' src/app.py"),
    ("sed -e expressions", "sed -e 's/a/b/' -e 's/c/d/' src/app.py"),
    ("perl -ne filter", "perl -ne 'print if /x/' src/app.py"),
    ("redirect to tmp", "echo x > /tmp/out.txt"),
    ("redirect to the worktree root", "echo x > notes.md"),
    ("redirect stderr to a descriptor", "python3 tools/x.py 2>&1 | head"),
    ("node plain script", "node ui/build.js"),
    ("grep -i", "grep -ri pattern src/"),
    ("the test entry point", "scripts/test.sh tests/test_x.py -q"),
]


def run_hook(command: str, tool: str = "Bash") -> dict:
    payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "cwd": "/tmp", "tool_input": {"command": command}}
    r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout) if r.stdout.strip() else {}


@pytest.mark.parametrize("what,command", DENY, ids=[what for what, _ in DENY])
def test_a_command_that_writes_files_through_the_shell_is_denied(what, command):
    out = run_hook(command)
    hook = out.get("hookSpecificOutput", {})
    assert hook.get("permissionDecision") == "deny", out
    reason = hook.get("permissionDecisionReason", "")
    assert "Edit" in reason and "Write" in reason, reason  # the deny message points to the two tools


@pytest.mark.parametrize("what,command", ALLOW, ids=[what for what, _ in ALLOW])
def test_a_command_that_does_not_write_files_through_the_shell_passes(what, command):
    out = run_hook(command)
    assert out.get("hookSpecificOutput", {}).get("permissionDecision") != "deny", out


def test_a_non_bash_tool_is_not_checked():
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Write",
               "tool_input": {"file_path": "/x/src/app.py", "content": "sed -i"}}
    r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and not r.stdout.strip(), r.stderr


def test_the_settings_register_the_hook_for_the_bash_tool():
    s = json.loads(SETTINGS.read_text())
    entries = s["hooks"]["PreToolUse"]
    assert any(e["matcher"] == "Bash" and any("no_heredoc_edits.py" in h.get("command", "")
                                              for h in e["hooks"]) for e in entries)
"""A static check of the forge path: no module of src/moshpit/integrations reads the process environment.

It parses the modules with `ast` (a text search is bypassed by `from os import environ`, `import os as o; o.environ`,
`getattr(os, "environ")` or `vars(os)`). `config.py` needs no exception: it reads no environment. `push.py` runs
`git push` over ssh, which needs the machine PATH and HOME: it is scanned for every environment name, and it is the
only module that may call `forge_free_env` (it never runs gh or glab).
"""

import ast
from pathlib import Path

import pytest

from moshpit import integrations

ENV_NAMES = {"environ", "environb", "getenv", "getenvb", "putenv", "unsetenv"}
MAY_CALL_FORGE_FREE_ENV = {"push.py"}


def violations(source: str, may_call_forge_free_env: bool = False) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        names: list[str] = []
        if isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name.split(".")[-1] for a in node.names] + [a.name for a in node.names]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names = [node.value]  # getattr(os, "environ")
        for n in names:
            if n in ENV_NAMES or n in {"vars", "__dict__"}:
                found.append(f"line {getattr(node, 'lineno', '?')}: {n}")
            elif n == "forge_free_env" and not may_call_forge_free_env:
                found.append(f"line {getattr(node, 'lineno', '?')}: {n}")
    return found


BYPASSES = {
    "attribute": "import os\nx = os.environ['A']\n",
    "from import": "from os import environ\n",
    "from import alias": "from os import environ as e\n",
    "module alias": "import os as o\nx = o.environ\n",
    "getenv": "import os\nx = os.getenv('A')\n",
    "environb": "import os\nx = os.environb\n",
    "putenv": "import os\nos.putenv('A', 'b')\n",
    "getattr string": "import os\nx = getattr(os, 'environ')\n",
    "vars": "import os\nx = vars(os)['environ']\n",
    "dict": "import os\nx = os.__dict__\n",
    "forge_free_env": "from moshpit import privacy\nx = privacy.forge_free_env()\n",
    "forge_free_env import": "from moshpit.privacy import forge_free_env\n",
}


@pytest.mark.parametrize("name", BYPASSES)
def test_the_scan_catches_every_way_to_reach_the_environment(name):
    assert violations(BYPASSES[name]), name


def test_the_scan_lets_plain_code_and_prose_pass():
    assert violations('"""The environment is not read here."""\nimport os\nx = os.path.join("a", "b")\n') == []


def test_the_forge_path_reads_no_process_env():
    root = Path(integrations.__file__).parent
    files = sorted(root.glob("*.py"))
    assert {"forge.py", "gitlab.py", "push.py"} <= {f.name for f in files}
    bad = {f.name: v for f in files if (v := violations(f.read_text(), f.name in MAY_CALL_FORGE_FREE_ENV))}
    assert not bad, bad

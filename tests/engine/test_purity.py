import ast
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[2] / "src" / "duckets" / "engine"


def test_engine_imports_only_stdlib():
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    for path in ENGINE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # relative import inside the package
                    continue
                names = [node.module or ""]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                assert top in allowed or name.startswith("duckets.engine"), f"{path.name}: {name}"

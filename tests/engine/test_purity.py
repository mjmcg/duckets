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


PUBLIC = {
    "run",
    "EngineResult",
    "AccountResult",
    "Keyframe",
    "PositionView",
    "LotRecord",
    "LotDisposal",
    "DailyValuation",
    "Diagnostic",
    "EngineError",
    "RawFacts",
    "Policy",
    "RawAccount",
    "RawAsset",
    "RawActivity",
    "RawLotAssignment",
    "RawQuote",
    "RawObservedSnapshot",
    "RawObservedPosition",
    "RawOpeningState",
    "RawOpeningLot",
}
NOT_PORTED = {"__init__.py", "facts.py", "results.py", "errors.py", "run.py"}
ROOT = Path(__file__).resolve().parents[2]
CREDITS = ROOT / "CREDITS.md"
# Tests that port Wealthfolio's own Rust tests carry the same header.
PORTED_TESTS = [
    ROOT / "tests" / "engine" / name
    for name in ("test_normalize.py", "test_compile.py", "test_resolve.py")
]


def test_public_surface():
    import duckets.engine

    assert len(duckets.engine.__all__) == len(set(duckets.engine.__all__))
    assert set(duckets.engine.__all__) == PUBLIC
    for name in PUBLIC:
        assert hasattr(duckets.engine, name), name


def _header(path: Path) -> str:
    lines = []
    for line in path.read_text().splitlines():
        if not line.startswith("#"):
            break
        lines.append(line.lstrip("#").strip())
    return " ".join(lines)


def test_ported_files_carry_the_header():
    credits = CREDITS.read_text()
    ported = sorted(p for p in ENGINE.glob("*.py") if p.name not in NOT_PORTED)
    assert ported
    for path in [*ported, *PORTED_TESTS]:
        header = _header(path)
        assert header.startswith(
            "Ported from Wealthfolio (https://github.com/afadil/wealthfolio), "
            "crates/portfolio-engine/"
        ), path.name
        assert "at commit b756a98, AGPL-3.0. Copyright the Wealthfolio contributors." in header, (
            path.name
        )
        assert "Modified for Duckets:" in header, path.name
        assert str(path.relative_to(ROOT)) in credits, path.name

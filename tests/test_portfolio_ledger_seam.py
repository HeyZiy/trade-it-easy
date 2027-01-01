"""Guard the Portfolio Ledger seam against private internal imports and raw-state leakage."""

import ast
from pathlib import Path

from src.portfolio_ledger import LedgerSnapshot, PortfolioValuation

REPO_ROOT = Path(__file__).resolve().parent.parent


def _production_python_files() -> list[Path]:
    files = list(REPO_ROOT.glob("*.py"))
    files.extend(REPO_ROOT.glob("deploy/*.py"))
    files.extend(
        path
        for path in (REPO_ROOT / "src").rglob("*.py")
        if "portfolio_ledger" not in path.parts
    )
    return sorted(files)


def test_no_production_code_imports_private_portfolio_ledger_modules():
    offenders: list[str] = []
    for path in _production_python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith("src.portfolio_ledger._"):
                    offenders.append(f"{rel}:{node.lineno}: from {node.module} import ...")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("src.portfolio_ledger._"):
                        offenders.append(f"{rel}:{node.lineno}: import {alias.name}")
    assert not offenders, "Private portfolio_ledger imports leaked:\n" + "\n".join(offenders)


def test_no_production_code_reads_private_ledger_object_fields():
    offenders: list[str] = []
    for path in _production_python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "_config_snap":
                offenders.append(f"{rel}:{node.lineno}: .{node.attr}")
    assert not offenders, "Private ledger fields leaked:\n" + "\n".join(offenders)


def test_snapshot_and_valuation_do_not_expose_getattr_passthrough():
    assert "__getattr__" not in LedgerSnapshot.__dict__
    assert "__getattr__" not in PortfolioValuation.__dict__

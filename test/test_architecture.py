"""架构约束的自动化守卫。

把 CONVENTIONS §2.1 的分层规则变成可执行断言（规则只写在文档里，早晚漂移）：

- ``engines/`` 不得依赖 CLI / Rich / 上层（允许 loguru 日志）；
- ``core/`` 不得依赖 Rich / Typer / 上层；
- ``models/`` 不得依赖任何上层；
- 包内模块 import 图必须无环。
"""

from __future__ import annotations

import ast
from pathlib import Path

PKG_ROOT = Path(__file__).resolve().parent.parent / "mineru_parser"
PKG = "mineru_parser"


def _module_name(path: Path) -> str:
    rel = path.relative_to(PKG_ROOT.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _imports(path: Path) -> set[str]:
    """模块的顶层 import 目标（绝对导入，展开 ``from x import y`` 为 x）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
    return found


def _modules() -> dict[str, set[str]]:
    return {_module_name(p): _imports(p) for p in sorted(PKG_ROOT.rglob("*.py"))}


def _violations(prefix: str, forbidden_third_party: set[str]) -> list[str]:
    bad: list[str] = []
    for mod, imports in _modules().items():
        if not mod.startswith(prefix):
            continue
        for imp in imports:
            root = imp.split(".")[0]
            if imp.startswith(f"{PKG}."):
                rel = imp[len(PKG) + 1 :]
                if any(
                    rel == up or rel.startswith(up + ".")
                    for up in ("commands", "console", "main")
                ) or (prefix == f"{PKG}.engines" and rel.startswith("core")):
                    bad.append(f"{mod} -> {imp}")
            elif root in forbidden_third_party:
                bad.append(f"{mod} -> {imp}")
    return bad


def test_engines_do_not_depend_on_cli_or_upper_layers() -> None:
    bad = _violations(f"{PKG}.engines", {"rich", "typer"})
    assert not bad, f"engines 层越界: {bad}"


def test_core_does_not_depend_on_rich_or_typer() -> None:
    bad = _violations(f"{PKG}.core", {"rich", "typer"})
    assert not bad, f"core 层越界: {bad}"


def test_models_do_not_depend_on_upper_layers() -> None:
    bad = _violations(f"{PKG}.models", {"rich", "typer"})
    assert not bad, f"models 层越界: {bad}"


def test_import_graph_is_acyclic() -> None:
    graph = _modules()
    # 只保留包内边，并把被导入的包前缀补成节点
    edges: dict[str, set[str]] = {m: set() for m in graph}
    for mod, imports in graph.items():
        for imp in imports:
            if not imp.startswith(PKG):
                continue
            target = imp
            # 对齐到实际存在的模块（from pkg.sub import name 可能是模块或符号）
            while target and target not in edges:
                target = target.rpartition(".")[0]
            if target and target != mod:
                edges[mod].add(target)

    color: dict[str, int] = {}

    def visit(node: str, stack: list[str]) -> None:
        color[node] = 1
        stack.append(node)
        for nxt in sorted(edges.get(node, ())):
            if color.get(nxt) == 1:
                cycle = stack[stack.index(nxt) :] + [nxt]
                raise AssertionError(f"循环依赖: {' -> '.join(cycle)}")
            if color.get(nxt, 0) == 0:
                visit(nxt, stack)
        stack.pop()
        color[node] = 2

    for node in sorted(edges):
        if color.get(node, 0) == 0:
            visit(node, [])


def test_no_duplicate_version_literal() -> None:
    """版本号只在 _version.py 定义，其他模块必须引用。"""
    offenders: list[str] = []
    for path in PKG_ROOT.rglob("*.py"):
        if path.name == "_version.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets
            ):
                offenders.append(str(path.relative_to(PKG_ROOT.parent)))
    assert not offenders, f"版本号出现多处定义: {offenders}"

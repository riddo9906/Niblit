from __future__ import annotations

import ast
import inspect

import modules.trading_control_api as api


def test_core_trading_control_exposes_only_local_approval_and_executor_dispatch():
    routes = {
        (route.path.removeprefix(api.router.prefix), frozenset(route.methods or ()))
        for route in api.router.routes
    }
    assert routes == {
        ("/approval", frozenset({"POST"})),
        ("/dispatch", frozenset({"POST"})),
    }


def test_core_to_cloud_call_exists_only_on_executor_dispatch_path():
    tree = ast.parse(inspect.getsource(api))
    owners: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id == "_forward"
                for child in ast.walk(node)
            ):
                owners.add(node.name)
    assert owners == {"governed_dispatch"}

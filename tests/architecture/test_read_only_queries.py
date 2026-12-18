"""HTTP GET routes cannot acquire operational writers or cross-thread read locks."""

import ast
from pathlib import Path


def test_get_routes_never_depend_on_a_writer_or_yield_a_read_transaction():
    server = Path(__file__).parents[2] / "src/aigineering/server/app.py"
    tree = ast.parse(server.read_text())
    for function in tree.body:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            for node in function.decorator_list
        ):
            continue
        names = {n.id for n in ast.walk(function) if isinstance(n, ast.Name)}
        assert names.isdisjoint({"_request_store", "_persistent_store"}), function.name
        # FastAPI may run a sync dependency and endpoint on different threads.
        for node in ast.walk(function):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "Depends"
            ):
                assert not any(
                    isinstance(arg, ast.Name)
                    and arg.id in {"_request_reader", "query_store"}
                    for arg in node.args
                ), function.name

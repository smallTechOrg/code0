"""R2-C — the route inventory gate: a route or MCP tool that is not in the isolation matrix fails the
suite by name (so a new endpoint cannot ship without a cross-tenant case)."""

from __future__ import annotations

from pathlib import Path

from fastapi.routing import APIRoute
from starlette.routing import Mount

from code0.zer0.tools import TOOL_SPECS

HERE = Path(__file__).resolve().parent
PREFIXES = ("/api/", "/internal/")


def walk(routes, prefix: str = ""):
    for r in routes:
        if isinstance(r, APIRoute):
            yield r, prefix
        elif hasattr(r, "original_router"):                     # an included router
            yield from walk(r.original_router.routes, prefix + r.include_context.prefix)
        elif hasattr(r, "routes"):                              # a Mount: its own path prefix counts
            yield from walk(r.routes, prefix + (r.path if isinstance(r, Mount) else ""))


def app_routes(app) -> set[str]:
    out = set()
    for route, prefix in walk(app.routes):
        path = prefix + route.path
        if path.startswith(PREFIXES):
            out |= {f"{m} {path}" for m in route.methods if m not in ("HEAD", "OPTIONS")}
    return out


def test_every_api_and_internal_route_is_in_the_matrix(app, matrix):
    routes = app_routes(app)
    assert len(routes) >= 38, sorted(routes)                  # the walk found the whole API
    missing = sorted(routes - set(matrix))
    assert not missing, f"routes without a cross-tenant case in CROSS_TENANT_MATRIX: {missing}"


def test_every_mcp_tool_is_in_the_matrix(matrix):
    missing = sorted(f"mcp:{name}" for name in TOOL_SPECS if f"mcp:{name}" not in matrix)
    assert not missing, f"MCP tools without a cross-tenant case in CROSS_TENANT_MATRIX: {missing}"


def test_the_matrix_has_no_stale_entries(app, matrix):
    known = app_routes(app) | {f"mcp:{name}" for name in TOOL_SPECS}
    assert not sorted(set(matrix) - known), sorted(set(matrix) - known)


def test_every_matrix_case_is_a_real_test(matrix):
    for key, case in matrix.items():
        source = (HERE / case.file).read_text()
        assert (f"def {case.test}(" in source), f"{key}: {case.file}::{case.test} does not exist"


def test_no_tenant_data_needs_a_reason_and_is_only_for_blob_tick_demos(matrix):
    marked = {k for k, c in matrix.items() if c.no_tenant_data is not None}
    assert marked == {"GET /internal/blob/{key:path}", "PUT /internal/blob/{key:path}",
                      "POST /internal/tick", "GET /internal/demos/{build_id}"}
    for key in marked:
        assert len(matrix[key].no_tenant_data.strip()) >= 20, key   # a real reason, not a stub


def test_the_walk_includes_a_mounts_own_path_prefix():
    from fastapi import APIRouter, FastAPI

    inner = APIRouter()

    @inner.get("/ping")
    def ping():
        return {}

    app = FastAPI()
    app.router.routes.append(Mount("/api/sub", routes=inner.routes))
    assert app_routes(app) == {"GET /api/sub/ping"}

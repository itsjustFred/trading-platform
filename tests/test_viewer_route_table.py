"""Route-table and OpenAPI snapshot for the viewer router split (S07 part 3).

``viewer/main.py`` was split into ``viewer/routers/*.py`` modules. FastAPI
matches routes in registration order, so the split must not reorder,
rename or drop a single route. This test pins the exact route table
(path, methods, endpoint name, route class) and the generated OpenAPI
schema against goldens captured on the pre-split ``main``.

If a viewer request/response model legitimately changes, regenerate the
goldens deliberately (never to silence an accidental diff):

    uv run python -m tests.test_viewer_route_table

(The module form is required: ``python tests/test_viewer_route_table.py``
puts ``tests/`` on ``sys.path`` and its ``live_runner/`` test package shadows
the real one. Regenerated JSON key order can differ between runs - the
tests compare parsed JSON, so only semantic diffs matter.)
"""

from __future__ import annotations

import json
from pathlib import Path

import viewer.main as viewer_app_module  # noqa: E402

_GOLDEN_DIR = Path(__file__).parent / "fixtures" / "viewer_route_table"


def _iter_effective_routes(routes: object) -> object:
    """Flatten FastAPI's lazy ``_IncludedRouter`` wrappers in match order.

    FastAPI >= 0.141 defers ``include_router`` work into ``_IncludedRouter``
    entries inside ``app.routes``; ``effective_candidates()`` yields the real
    match order (``_EffectiveRouteContext`` wrappers or nested includes).
    """
    for route in routes:  # type: ignore[attr-defined]
        effective_candidates = getattr(route, "effective_candidates", None)
        if effective_candidates is not None:
            for candidate in effective_candidates():
                original_route = getattr(candidate, "original_route", None)
                if original_route is not None:
                    yield original_route
                else:
                    yield from _iter_effective_routes([candidate])
        else:
            yield route


def _route_table() -> list[list[object]]:
    return [
        [
            route.path,
            sorted(getattr(route, "methods", None) or []),
            route.name,
            type(route).__name__,
        ]
        for route in _iter_effective_routes(viewer_app_module.app.routes)
    ]


def test_route_table_matches_pre_split_snapshot() -> None:
    golden = json.loads((_GOLDEN_DIR / "routes.json").read_text(encoding="utf-8"))
    assert _route_table() == golden


def test_openapi_schema_matches_pre_split_snapshot() -> None:
    golden = json.loads((_GOLDEN_DIR / "openapi.json").read_text(encoding="utf-8"))
    assert viewer_app_module.app.openapi() == golden


if __name__ == "__main__":
    (_GOLDEN_DIR / "routes.json").write_text(
        json.dumps(_route_table(), indent=1), encoding="utf-8"
    )
    (_GOLDEN_DIR / "openapi.json").write_text(
        json.dumps(viewer_app_module.app.openapi(), indent=1), encoding="utf-8"
    )

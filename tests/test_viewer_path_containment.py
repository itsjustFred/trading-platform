"""Security regression tests for Cleanup 18-A (viewer CORS + path containment).

These tests document the agreed behavior of the viewer backend:

- CORS must not reflect arbitrary client origins and must never send
  credentials along a wildcard origin.
- Strategy identifiers are resolved through the strategy registry, never
  through arbitrary filesystem paths handed to a subprocess.
- Data file deletion is contained to the resolved OHLCV data tree with a
  parquet-only extension whitelist.
- Bulk-delete endpoints never turn a client id into an unlink path.
- CSV signal replay and resample subprocesses only accept paths inside the
  OHLCV data tree.
"""

from __future__ import annotations

import json
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import shared.backtest_store
import viewer.core
import viewer.http_helpers
import viewer.routers.backtests
import viewer.routers.optimizations
import viewer.routers.portfolios


def _make_parquet(path: Path) -> None:
    """Write a tiny OHLCV parquet file, as the catalog tooling would."""
    path.parent.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01T00:00:00Z", periods=4, freq="1h"),
            "open": [1.0, 1.0, 1.0, 1.0],
            "high": [1.1, 1.1, 1.1, 1.1],
            "low": [0.9, 0.9, 0.9, 0.9],
            "close": [1.05, 1.05, 1.05, 1.05],
            "volume": [10, 10, 10, 10],
        }
    )
    frame.to_parquet(path, index=False)


def _write_store_ohlcv(
    data_dir: Path,
    source: str,
    symbol: str,
    timeframe: str = "1h",
    *,
    asset_class: str = "forex",
    frame: pd.DataFrame | None = None,
    segment: str = "",
) -> Path:
    """Write ``frame`` (or the tiny default) as a manifest-store dataset."""
    from shared import ohlcv_store

    if frame is None:
        path = ohlcv_store.data_path(data_dir, source, symbol, timeframe, segment=segment)
        _make_parquet(path)
    else:
        path = ohlcv_store.data_path(data_dir, source, symbol, timeframe, segment=segment)
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(path, index=False)
    ohlcv_store.register_file(
        data_dir, source, symbol, timeframe, path,
        asset_class=asset_class, segment=segment,
    )
    return path


@pytest.fixture
def security_client(monkeypatch, tmp_path) -> TestClient:
    """Viewer client with DATA_DIR pointed at an isolated tmp tree."""
    import viewer.http_helpers
    import viewer.main as viewer_app_module
    import viewer.state as state_module
    from tests.conftest import patch_viewer_dir_constants

    patch_viewer_dir_constants(monkeypatch, tmp_path)

    viewer.http_helpers.DATA_TASKS.clear()
    state_module._COALESCED_CLEANUP_PENDING.clear()
    return TestClient(viewer_app_module.app)


# ---------------------------------------------------------------------------
# Seams 1 + 2: CORS
# ---------------------------------------------------------------------------


def test_cors_does_not_reflect_arbitrary_origins(security_client):
    response = security_client.get(
        "/api/backtests", headers={"Origin": "http://evil.example"}
    )
    assert response.status_code == 200
    allow_origin = response.headers.get("access-control-allow-origin")
    assert allow_origin is None or allow_origin == "*"


def test_cors_never_sends_credentials(security_client):
    response = security_client.options(
        "/api/backtests",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert response.headers.get("access-control-allow-credentials") != "true"
    allow_origin = response.headers.get("access-control-allow-origin")
    assert allow_origin is None or allow_origin == "*"


# ---------------------------------------------------------------------------
# Seam 3: strategy resolution registry allowlist
# ---------------------------------------------------------------------------


def test_backtest_run_rejects_strategy_path_outside_strategies_dir(
    security_client, tmp_path, monkeypatch
):

    launched: list[list[str]] = []

    def fake_popen(cmd, *args, **kwargs):  # pragma: no cover - must not run
        if "runner.cli" in [str(part) for part in cmd]:
            launched.append(cmd)
        raise AssertionError("subprocess must not be started for escaped paths")

    monkeypatch.setattr(viewer.http_helpers.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(viewer.http_helpers, "_dolthub_pull", lambda: None)

    outside = tmp_path / "outside" / "evil.py"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("raise SystemExit('pwned')\n", encoding="utf-8")

    response = security_client.post(
        "/api/backtests/run",
        json={"strategy": str(outside), "symbols": ["AAPL"]},
    )

    assert response.status_code == 404
    assert launched == []


def test_backtest_run_resolves_registry_identifier(
    security_client, tmp_path, monkeypatch
):
    from shared.strategy_registry import StrategyEntry

    strategies_dir = tmp_path / "strategies" / "demo_strategy"
    strategies_dir.mkdir(parents=True, exist_ok=True)
    strategy_file = strategies_dir / "demo_strategy.py"
    strategy_file.write_text("STRATEGY_META = {'name': 'Demo'}\n", encoding="utf-8")

    entry = StrategyEntry(
        slug="demo_strategy",
        file_path=strategy_file,
        relative_file="demo_strategy/demo_strategy.py",
        directory=strategies_dir,
        documentation_path=None,
        meta={"name": "Demo"},
    )
    monkeypatch.setattr(
        viewer.core, "_strategy_entries", lambda: [entry]
    )
    monkeypatch.setattr(
        viewer.http_helpers, "_ensure_backtest_data_availability", lambda **kwargs: []
    )
    monkeypatch.setattr(viewer.http_helpers, "_dolthub_pull", lambda: None)

    class _FakeProc:
        def __init__(self, lines):
            self.stdout = iter(lines)
            self.pid = 1234

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return None

        def kill(self):
            return None

    def fake_popen(cmd, *args, **kwargs):
        return _FakeProc(["PROGRESS:100.00:Completed - 0 trades found\n"])

    monkeypatch.setattr(viewer.http_helpers.subprocess, "Popen", fake_popen)

    response = security_client.post(
        "/api/backtests/run",
        json={"strategy": "demo_strategy", "symbols": ["AAPL"]},
    )

    assert response.status_code == 202
    task_id = response.json()["task_id"]
    record = viewer.http_helpers.DATA_TASKS[task_id]
    command = record["command"]
    strategy_arguments = [
        str(command[index + 1])
        for index, part in enumerate(command)
        if str(part) == "--strategy"
    ]
    assert strategy_arguments == [str(strategy_file)]


# ---------------------------------------------------------------------------
# Seam 4: data file deletion containment
# ---------------------------------------------------------------------------


def test_delete_symbol_data_rejects_path_outside_data_dir(
    security_client, tmp_path
):
    outside = Path(tempfile.mkdtemp()) / "notes.txt"
    outside.write_text("keep me", encoding="utf-8")

    response = security_client.delete(f"/api/data/symbol?path={outside}")

    assert response.status_code == 403
    assert outside.exists()


def test_delete_symbol_data_rejects_non_parquet_suffix_inside_data_dir(
    security_client, tmp_path
):
    target = tmp_path / "ohlcv" / "dukascopy" / "forex" / "EURUSD" / "1h.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{}", encoding="utf-8")

    response = security_client.delete(f"/api/data/symbol?path={target}")

    assert response.status_code in {400, 403}
    assert target.exists()


def test_delete_symbol_data_removes_contained_parquet(
    security_client, tmp_path, monkeypatch
):

    target = tmp_path / "ohlcv" / "dukascopy" / "forex" / "EURUSD" / "1h.parquet"
    _make_parquet(target)
    monkeypatch.setattr(viewer.http_helpers, "_refresh_catalog", lambda: None)
    monkeypatch.setattr(viewer.http_helpers.cache_manager, "invalidate_cache", lambda *a, **k: None)
    monkeypatch.setattr(viewer.http_helpers, "_invalidate_data_views_cache", lambda: None)

    response = security_client.delete(f"/api/data/symbol?path={target}")

    assert response.status_code == 200
    assert not target.exists()


def test_delete_symbol_data_manifest_write_precedes_unlink(
    security_client, tmp_path, monkeypatch
):
    """A failed manifest update must not leave a declared-but-missing file.

    The endpoint updates ``manifest.json`` under the source lock BEFORE
    unlinking the parquet, so a crash or error in the manifest write leaves
    the file on disk still declared — recoverable — instead of a manifest
    entry pointing at nothing, which makes every store reader fail loudly.
    """
    from shared import ohlcv_store

    target = _write_store_ohlcv(tmp_path, "dukascopy", "EURUSD", "1h")
    monkeypatch.setattr(viewer.http_helpers, "_refresh_catalog", lambda: None)
    monkeypatch.setattr(
        viewer.http_helpers.cache_manager, "invalidate_cache", lambda *a, **k: None
    )
    monkeypatch.setattr(viewer.http_helpers, "_invalidate_data_views_cache", lambda: None)

    def _boom(*args, **kwargs):
        raise OSError("manifest write failed")

    monkeypatch.setattr(ohlcv_store, "write_manifest", _boom)

    response = security_client.delete(f"/api/data/symbol?path={target}")

    assert response.status_code == 500
    # The parquet survives and the manifest still declares it: consistent.
    assert target.exists()
    manifest = ohlcv_store.read_manifest(tmp_path, "dukascopy")
    assert "EURUSD" in manifest


def test_delete_symbol_data_restores_manifest_when_unlink_fails(
    security_client, tmp_path, monkeypatch
):
    """A failed unlink must not strand an undeclared orphan parquet.

    The endpoint rewrites the manifest BEFORE unlinking; if the unlink then
    fails, the manifest entry is rolled back so the dataset on disk stays
    resolvable instead of silently disappearing from every reader.
    """
    from shared import ohlcv_store

    target = _write_store_ohlcv(tmp_path, "dukascopy", "EURUSD", "1h")
    monkeypatch.setattr(viewer.http_helpers, "_refresh_catalog", lambda: None)
    monkeypatch.setattr(
        viewer.http_helpers.cache_manager, "invalidate_cache", lambda *a, **k: None
    )
    monkeypatch.setattr(viewer.http_helpers, "_invalidate_data_views_cache", lambda: None)

    def _boom_unlink(self, *args, **kwargs):
        raise OSError("unlink failed")

    monkeypatch.setattr(Path, "unlink", _boom_unlink)

    response = security_client.delete(f"/api/data/symbol?path={target}")

    assert response.status_code == 500
    assert target.exists()
    manifest = ohlcv_store.read_manifest(tmp_path, "dukascopy")
    assert "EURUSD" in manifest
    entry = ohlcv_store.find_dataset(tmp_path, "EURUSD", "1h")
    assert entry is not None


def test_asset_class_categories_cover_canonical_spellings():
    """Every canonical equity/index spelling must have a viewer category.

    ``_ASSET_CLASS_CATEGORIES`` is a parallel spelling set; without this pin
    a new spelling added to ``shared.venue_calendar`` (or this map) silently
    falls back to path-based categorisation in the overview.
    """
    from shared import venue_calendar

    canonical = (
        venue_calendar.US_EQUITY_ASSET_CLASSES | venue_calendar.INDEX_ASSET_CLASSES
    )
    missing = canonical - set(viewer.http_helpers._ASSET_CLASS_CATEGORIES)
    assert not missing, f"asset-class spellings without a viewer category: {missing}"


# ---------------------------------------------------------------------------
# Seam 5: bulk-delete id containment
# ---------------------------------------------------------------------------


def test_backtest_bulk_delete_ignores_path_traversal_ids(security_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    secret = backtests_dir / "secret.trades.json"
    secret.write_text("{}", encoding="utf-8")

    response = security_client.post(
        "/api/backtests/delete-bulk",
        json={"ids": ["../backtests/secret"]},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted"] == 0
    assert payload["items"][0]["status"] == "not_found"
    assert secret.exists()


def test_portfolio_bulk_delete_ignores_path_traversal_ids(security_client, tmp_path):
    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    secret = portfolios_dir / "secret.json"
    secret.write_text("{}", encoding="utf-8")

    response = security_client.post(
        "/api/portfolios/delete-bulk",
        json={"ids": ["../portfolios/secret"]},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted"] == 0
    assert payload["items"][0]["status"] == "not_found"
    assert secret.exists()


def test_portfolio_delete_rejects_path_traversal_id(security_client, tmp_path):
    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    secret = portfolios_dir / "secret.json"
    secret.write_text("{}", encoding="utf-8")

    response = security_client.delete("/api/portfolios/..%2Fportfolios%2Fsecret")

    assert response.status_code in {404, 422}
    assert secret.exists()


def test_optimization_get_encoded_slash_never_reaches_handler(
    security_client, tmp_path
):
    """Routing smoke test: %2F decodes to '/' and the router 404s first.

    The handler-level regression coverage lives in
    test_optimization_get_handler_rejects_traversal_id below.
    """
    secret = tmp_path / "secret.json"
    secret.write_text(
        json.dumps({"id": "secret", "secret_marker": "LEAKED"}), encoding="utf-8"
    )

    response = security_client.get("/api/optimizations/..%2Fsecret")

    assert response.status_code in {404, 422}
    assert "LEAKED" not in response.text
    assert secret.exists()


def test_optimization_get_handler_rejects_traversal_id(security_client, tmp_path):
    """Handler-level containment: '../secret' must not read tmp/secret.json."""
    import asyncio


    secret = tmp_path / "secret.json"
    secret.write_text(
        json.dumps({"id": "secret", "secret_marker": "LEAKED"}), encoding="utf-8"
    )

    with pytest.raises(viewer.http_helpers.HTTPException) as exc_info:
        asyncio.run(viewer.routers.optimizations.get_optimization("../secret"))
    assert exc_info.value.status_code == 404
    assert secret.exists()


def test_portfolio_get_encoded_slash_never_reaches_handler(
    security_client, tmp_path
):
    """Routing smoke test: %2F decodes to '/' and the router 404s first.

    The handler-level regression coverage lives in
    test_portfolio_get_handler_rejects_traversal_id below.
    """
    secret = tmp_path / "secret.json"
    secret.write_text(
        json.dumps({"id": "secret", "name": "LEAKED"}), encoding="utf-8"
    )

    response = security_client.get("/api/portfolios/..%2Fsecret")

    assert response.status_code in {404, 422}
    assert "LEAKED" not in response.text
    assert secret.exists()


def test_portfolio_get_handler_rejects_traversal_id(security_client, tmp_path):
    """Handler-level containment: '../secret' must not read tmp/secret.json."""
    import asyncio


    secret = tmp_path / "secret.json"
    secret.write_text(
        json.dumps({"id": "secret", "name": "LEAKED"}), encoding="utf-8"
    )

    with pytest.raises(viewer.http_helpers.HTTPException) as exc_info:
        asyncio.run(viewer.routers.portfolios.get_portfolio("../secret"))
    assert exc_info.value.status_code == 404
    assert secret.exists()


def test_portfolio_compare_rejects_query_string_traversal(security_client, tmp_path):
    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    secret = tmp_path / "secret.json"
    secret.write_text(
        json.dumps({"id": "secret", "name": "LEAKED"}), encoding="utf-8"
    )

    response = security_client.get("/api/portfolios/compare", params={"ids": "../secret"})

    assert response.status_code == 200
    assert "LEAKED" not in response.text
    assert secret.exists()


def test_optimization_loader_rejects_path_traversal_id(security_client, tmp_path):
    from viewer import core as legacy_viewer

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    optimizations_dir = tmp_path / "optimizations"
    optimizations_dir.mkdir(parents=True, exist_ok=True)
    secret = tmp_path / "secret.json"
    secret.write_text(
        json.dumps({"id": "secret", "secret_marker": "LEAKED"}), encoding="utf-8"
    )

    assert legacy_viewer._load_optimization_payload("../secret") is None
    assert legacy_viewer._load_optimization_payload("..\\secret") is None


def test_portfolio_payload_loader_rejects_path_traversal_id(security_client, tmp_path):
    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    secret = tmp_path / "secret.json"
    secret.write_text(
        json.dumps({"id": "secret", "name": "LEAKED"}), encoding="utf-8"
    )

    with pytest.raises(viewer.http_helpers.HTTPException) as exc_info:
        viewer.routers.portfolios._load_portfolio_payload("../secret")
    assert exc_info.value.status_code == 404
    with pytest.raises(viewer.http_helpers.HTTPException):
        viewer.routers.portfolios._load_portfolio_payload("..\\secret")


def test_portfolio_rename_encoded_slash_never_reaches_handler(
    security_client, tmp_path
):
    """Routing smoke test: %2F decodes to '/' and the router 404s first.

    The handler-level regression coverage lives in
    test_portfolio_rename_handler_rejects_traversal_id below.
    """
    secret = tmp_path / "secret.json"
    original = json.dumps({"id": "secret", "name": "original"})
    secret.write_text(original, encoding="utf-8")

    response = security_client.patch(
        "/api/portfolios/..%2Fsecret",
        json={"name": "pwned"},
    )

    assert response.status_code in {404, 422}
    assert secret.read_text(encoding="utf-8") == original


def test_portfolio_rename_handler_rejects_traversal_id(security_client, tmp_path):
    """Handler-level containment: '../secret' must not rewrite tmp/secret.json."""
    import asyncio


    secret = tmp_path / "secret.json"
    original = json.dumps({"id": "secret", "name": "original"})
    secret.write_text(original, encoding="utf-8")

    with pytest.raises(viewer.http_helpers.HTTPException) as exc_info:
        asyncio.run(
            viewer.routers.portfolios.rename_portfolio(
                "../secret",
                viewer.http_helpers.NameUpdateRequest(name="pwned"),
            )
        )
    assert exc_info.value.status_code == 404
    assert secret.read_text(encoding="utf-8") == original


def test_portfolio_rename_missing_id_returns_404_and_creates_no_file(
    security_client, tmp_path
):
    """Rename of an id with no portfolio file or DB record 404s and writes nothing."""
    import asyncio


    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    missing_id = f"missing-{uuid.uuid4().hex}"

    with pytest.raises(viewer.http_helpers.HTTPException) as exc_info:
        asyncio.run(
            viewer.routers.portfolios.rename_portfolio(
                missing_id,
                viewer.http_helpers.NameUpdateRequest(name="new-name"),
            )
        )
    assert exc_info.value.status_code == 404
    assert list(portfolios_dir.glob("*.json")) == []


def test_portfolio_rename_updates_enumerated_portfolio_file(
    security_client, tmp_path, monkeypatch
):
    """The rename write target comes from the directory listing, and the
    updated JSON is persisted under the same enumerated path."""
    import asyncio


    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    portfolio_id = f"pf-{uuid.uuid4().hex[:12]}"
    target = portfolios_dir / f"{portfolio_id}.json"
    target.write_text(
        json.dumps({"id": portfolio_id, "name": "old-name", "components": []}),
        encoding="utf-8",
    )
    saved: list[object] = []
    monkeypatch.setattr(
        viewer.routers.portfolios, "save_portfolio_record", saved.append
    )

    result = asyncio.run(
        viewer.routers.portfolios.rename_portfolio(
            portfolio_id,
            viewer.http_helpers.NameUpdateRequest(name="new-name"),
        )
    )

    assert result == {"id": portfolio_id, "name": "new-name", "status": "updated"}
    assert len(saved) == 1
    rewritten = json.loads(target.read_text(encoding="utf-8"))
    assert rewritten["name"] == "new-name"
    assert rewritten["id"] == portfolio_id


def test_portfolio_rename_db_only_portfolio_skips_file_write(
    security_client, tmp_path, monkeypatch
):
    """A portfolio that exists only as a DB record still renames: the record
    save persists it and no new JSON file is created for it."""
    import asyncio


    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    portfolio_id = f"dbonly-{uuid.uuid4().hex[:12]}"
    record_payload = {
        "id": portfolio_id,
        "name": "db-name",
        "created_at": "2024-01-01T00:00:00+00:00",
        "account_capital": 100000.0,
        "components": [],
        "combined_stats": {},
        "combined_equity": [],
        "trades": [],
    }
    monkeypatch.setattr(
        viewer.routers.portfolios, "load_portfolio_record", lambda _id: record_payload
    )
    saved: list[object] = []
    monkeypatch.setattr(
        viewer.routers.portfolios, "save_portfolio_record", saved.append
    )

    result = asyncio.run(
        viewer.routers.portfolios.rename_portfolio(
            portfolio_id,
            viewer.http_helpers.NameUpdateRequest(name="renamed"),
        )
    )

    assert result["status"] == "updated"
    assert len(saved) == 1
    assert list(portfolios_dir.glob("*.json")) == []


def test_portfolio_rename_failed_dump_leaves_original_file_intact(
    security_client, tmp_path, monkeypatch
):
    """A json.dump failure mid-write must not truncate the portfolio JSON.

    The write used to stream into ``open("w")``, so a non-serialisable value
    raised *after* the truncate and left a permanently unreadable file -
    ``_load_portfolio_payload`` has no DB fallback once the JSON is corrupt.
    The rename now serialises into a temp file and ``os.replace``s it, so the
    original survives any dump failure and no ``.tmp`` file is left behind.
    """
    import asyncio

    import viewer.main as viewer_app_module

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    portfolio_id = f"pf-{uuid.uuid4().hex[:12]}"
    target = portfolios_dir / f"{portfolio_id}.json"
    original_text = json.dumps(
        {"id": portfolio_id, "name": "old-name", "components": []}
    )
    target.write_text(original_text, encoding="utf-8")

    def failing_dump(obj, fp, *args, **kwargs):
        fp.write('{"name": "truncated')
        raise TypeError("Object of type int64 is not JSON serializable")

    monkeypatch.setattr(viewer_app_module.json, "dump", failing_dump)
    saved: list[object] = []
    monkeypatch.setattr(
        viewer.routers.portfolios, "save_portfolio_record", saved.append
    )

    with pytest.raises(viewer.http_helpers.HTTPException) as exc_info:
        asyncio.run(
            viewer.routers.portfolios.rename_portfolio(
                portfolio_id,
                viewer.http_helpers.NameUpdateRequest(name="new-name"),
            )
        )

    assert exc_info.value.status_code == 500
    assert target.read_text(encoding="utf-8") == original_text
    leftovers = list(portfolios_dir.glob("*.tmp")) + list(
        portfolios_dir.glob(".*.tmp")
    )
    assert leftovers == []


def test_portfolio_rename_skips_symlinked_json_entry(
    security_client, tmp_path, monkeypatch
):
    """A symlinked ``{id}.json`` must not become the rename's write target.

    Without the ``is_symlink`` guard, ``a.json -> b.json`` inside
    PORTFOLIOS_DIR plus a DB record for ``a`` would let renaming ``a``
    overwrite ``b.json`` through the resolved path. The read side already
    refuses symlinks, so the write side must skip them too: the rename then
    persists only the DB record and ``b.json`` stays byte-identical.
    """
    import asyncio


    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    victim = portfolios_dir / "victim.json"
    victim_text = json.dumps({"id": "victim", "name": "do-not-touch"})
    victim.write_text(victim_text, encoding="utf-8")
    link = portfolios_dir / "linked.json"
    try:
        link.symlink_to(victim.name)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")

    record_payload = {
        "id": "linked",
        "name": "linked-name",
        "created_at": "2024-01-01T00:00:00+00:00",
        "account_capital": 100000.0,
        "components": [],
        "combined_stats": {},
        "combined_equity": [],
        "trades": [],
    }
    monkeypatch.setattr(
        viewer.routers.portfolios,
        "load_portfolio_record",
        lambda _id: record_payload if _id == "linked" else None,
    )
    saved: list[object] = []
    monkeypatch.setattr(
        viewer.routers.portfolios, "save_portfolio_record", saved.append
    )

    result = asyncio.run(
        viewer.routers.portfolios.rename_portfolio(
            "linked",
            viewer.http_helpers.NameUpdateRequest(name="renamed"),
        )
    )

    assert result["status"] == "updated"
    assert len(saved) == 1
    assert victim.read_text(encoding="utf-8") == victim_text


def test_portfolio_rename_unsafe_id_with_db_record_returns_404(
    security_client, tmp_path, monkeypatch
):
    """An id that cannot name a file inside PORTFOLIOS_DIR 404s before the DB
    write, even when a record exists: the safe-id guard is what keeps a
    legacy unsafe-id record from being written back under a path-unsafe name.
    """
    import asyncio


    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    record_payload = {
        "id": "../evil",
        "name": "evil-name",
        "created_at": "2024-01-01T00:00:00+00:00",
        "account_capital": 100000.0,
        "components": [],
        "combined_stats": {},
        "combined_equity": [],
        "trades": [],
    }
    monkeypatch.setattr(
        viewer.routers.portfolios, "load_portfolio_record", lambda _id: record_payload
    )
    saved: list[object] = []
    monkeypatch.setattr(
        viewer.routers.portfolios, "save_portfolio_record", saved.append
    )

    with pytest.raises(viewer.http_helpers.HTTPException) as exc_info:
        asyncio.run(
            viewer.routers.portfolios.rename_portfolio(
                "../evil",
                viewer.http_helpers.NameUpdateRequest(name="pwned"),
            )
        )

    assert exc_info.value.status_code == 404
    assert saved == []


# ---------------------------------------------------------------------------
# Seam 6: CSV signal replay containment
# ---------------------------------------------------------------------------


def test_signal_replay_rejects_csv_outside_data_dir(security_client, tmp_path):
    outside = Path(tempfile.mkdtemp()) / "signals.csv"
    outside.write_text("Symbol;Action\nAAPL;buy\n", encoding="utf-8")

    response = security_client.post(
        "/api/backtests/run-from-signals",
        json={
            "signal_source": "csv",
            "filepath": str(outside),
            "start_date": "2024-01-01",
            "end_date": "2024-01-31",
        },
    )

    assert response.status_code == 403


def test_signal_replay_accepts_csv_inside_data_dir(
    security_client, tmp_path, monkeypatch
):

    csv_path = tmp_path / "signals" / "signals_demo.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text(
        "Symbol;Signal Price;Datum;Zeit;Signal Type\n"
        "AAPL;173,79;2026-02-23;09:32:00-05:00;BUY\n"
        "AAPL;175,10;2026-02-23;10:07:00-05:00;SELL\n",
        encoding="utf-8",
    )

    captured: dict[str, object] = {}

    class _FakeAdapter:
        def __init__(self, **kwargs):
            captured["adapter_kwargs"] = kwargs

        def run(self, **kwargs):
            from shared.models import (
                BacktestMeta,
                BacktestResult,
                EquityPoint,
            )

            meta = BacktestMeta(
                id=f"replay-{uuid.uuid4().hex[:8]}",
                created_at="2026-03-11T10:00:00Z",
                engine="native",
                strategies=["CSV signals"],
                backtest_start="2024-01-01",
                backtest_end="2024-01-31",
                initial_capital=100000.0,
                duration_days=30,
                data={"symbols": ["AAPL"], "timeframes": ["1h"]},
            )
            result = BacktestResult(
                meta=meta,
                trades=[],
                equity_curve=[EquityPoint(time="2024-01-02T00:00:00Z", equity=100000.0)],
            )
            captured["run_kwargs"] = kwargs
            return result

    monkeypatch.setattr(viewer.routers.backtests, "SignalReplayAdapter", _FakeAdapter)
    monkeypatch.setattr(shared.backtest_store, "save_result_to_sqlite", lambda _r: None)
    monkeypatch.setattr(viewer.http_helpers, "_upsert_backtest_meta_cache", lambda _i: None)
    monkeypatch.setattr(
        viewer.http_helpers,
        "legacy_viewer",
        SimpleNamespace(
            _load_ohlcv_df=lambda symbol, timeframe, **_kwargs: pd.DataFrame(
                {
                    "timestamp": pd.date_range("2024-01-01T00:00:00Z", periods=4, freq="1h"),
                    "open": [1.0] * 4,
                    "high": [1.1] * 4,
                    "low": [0.9] * 4,
                    "close": [1.05] * 4,
                    "volume": [10] * 4,
                }
            ),
            BARS_BEFORE=60,
            BARS_AFTER=25,
        ),
    )

    response = security_client.post(
        "/api/backtests/run-from-signals",
        json={
            "signal_source": "csv",
            "filepath": str(csv_path),
            "start_date": "2026-02-23",
            "end_date": "2026-02-24",
            "fees_zero": True,
        },
    )

    assert response.status_code == 202, response.text


# ---------------------------------------------------------------------------
# Seam 7: resample containment
# ---------------------------------------------------------------------------


def test_resample_rejects_source_path_outside_data_dir(security_client, tmp_path):

    outside = Path(tempfile.mkdtemp()) / "1h.parquet"
    _make_parquet(outside)

    response = security_client.post(
        "/api/data/resample",
        json={"source_path": str(outside), "target_timeframes": "1d"},
    )

    assert response.status_code == 400
    assert viewer.http_helpers.DATA_TASKS == {}
    assert not list(outside.parent.glob("*1d.parquet"))


def test_resample_accepts_source_path_inside_data_dir(
    security_client, tmp_path, monkeypatch
):

    source = tmp_path / "ohlcv" / "dukascopy" / "forex" / "EURUSD" / "1h.parquet"
    _make_parquet(source)

    started: dict[str, object] = {}

    def fake_start(task_id, cmd, **kwargs):
        started["task_id"] = task_id
        started["cmd"] = list(cmd)
        return {"task_id": task_id, "status": "starting"}

    monkeypatch.setattr(viewer.http_helpers, "_LEGACY_START_DATA_TASK", fake_start)

    response = security_client.post(
        "/api/data/resample",
        json={"source_path": str(source), "target_timeframes": "1d"},
    )

    assert response.status_code == 200
    command = started["cmd"]
    source_arguments = [
        str(command[index + 1])
        for index, part in enumerate(command)
        if str(part) == "--source"
    ]
    assert source_arguments == [str(source.resolve())]


# ---------------------------------------------------------------------------
# Pre-mortem hardening (PR #50 review pipeline)
# Pin the containment helper contracts and the middleware configuration as
# CI-enforced invariants, so a future refactor cannot quietly weaken them.
# ---------------------------------------------------------------------------


def test_safe_asset_id_rejects_traversal_and_separators():

    for raw in ("..", ".", "", "  ", "a/b", "a\\b", "../secret", "id/../x", "a\nb"):
        assert viewer.http_helpers._safe_asset_id(raw) == "", f"{raw!r} must be rejected"
    assert viewer.http_helpers._safe_asset_id(" valid-id_1.2 ") == "valid-id_1.2"


def test_contained_asset_path_never_leaves_base_dir(security_client, tmp_path):

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    secret = backtests_dir.parent / "secret.trades.json"
    secret.write_text("{}", encoding="utf-8")

    contained = viewer.http_helpers._contained_asset_path(
        backtests_dir, "abc123", viewer.http_helpers.BACKTEST_TRADES_SUFFIX
    )
    assert contained == (backtests_dir / "abc123.trades.json").resolve()
    assert contained.parent == backtests_dir.resolve()

    for raw in ("../secret", "..%2Fsecret", "a/b", "", None, "sub/dir/id"):
        assert (
            viewer.http_helpers._contained_asset_path(backtests_dir, raw, ".json") is None
        ), f"{raw!r} must not resolve to an unlink path"
    assert secret.exists()


def test_contained_client_data_file_rejects_escape_via_dotdot(
    monkeypatch, tmp_path
):

    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", tmp_path)
    data_root = tmp_path / "signals"
    data_root.mkdir(parents=True, exist_ok=True)
    outside = Path(tempfile.mkdtemp()) / "outside.csv"
    outside.write_text("x", encoding="utf-8")

    (data_root / "sub").mkdir(parents=True, exist_ok=True)
    real = data_root / "sub" / "file.csv"
    real.write_text("x", encoding="utf-8")
    resolved = viewer.http_helpers._contained_client_data_file(
        str(real), allowed_suffix=".csv"
    )
    assert resolved == real.resolve()

    for raw in (
        str(outside),
        str(data_root / "sub" / ".." / ".." / ".." / "outside.csv"),
        str(data_root / "sub" / "file.csv" / ".." / ".." / ".." / ".." / "outside.csv"),
        str(data_root / "sub" / "file.parquet"),
        "",
        None,
    ):
        assert (
            viewer.http_helpers._contained_client_data_file(
                raw, allowed_suffix=".csv"
            )
            is None
        ), f"{raw!r} must not pass containment"
    assert outside.exists()


def test_cors_middleware_disallows_wildcard_origins_and_credentials():
    """The CORS decision must stay CI-enforced, not just documented in prose."""
    import viewer.main as viewer_app_module

    cors = next(
        m
        for m in viewer_app_module.app.user_middleware
        if m.cls.__name__ == "CORSMiddleware"
    )
    kwargs = cors.kwargs
    assert kwargs["allow_origins"] == []
    assert kwargs["allow_credentials"] is False


def test_strategy_path_resolves_only_regular_files_inside_strategies_dir(
    monkeypatch, tmp_path
):
    """CodeRabbit hardening: the registry fallback must stay file-only and contained.

    An absolute identifier must not resolve (pathlib drops the base when
    joining an absolute path), and directories must not resolve even when
    they exist, because the value is handed to a subprocess as a code file.
    """
    from viewer import core as legacy_module

    strategies_dir = tmp_path / "strategies"
    strategies_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(legacy_module, "STRATEGIES_DIR", strategies_dir)
    monkeypatch.setattr(viewer.http_helpers, "STRATEGIES_DIR", legacy_module.STRATEGIES_DIR)

    (strategies_dir / "demo.py").write_text("STRATEGY_META = {'name': 'D'}\n")
    nested = strategies_dir / "nested"
    nested.mkdir()

    assert legacy_module._strategy_path("demo.py") == (strategies_dir / "demo.py").resolve()
    # absolute identifier must not resolve even though /etc/hosts exists
    assert legacy_module._strategy_path("/etc/hosts") is None
    # directories must not resolve
    assert legacy_module._strategy_path("nested") is None
    # blank identifier must not resolve
    assert legacy_module._strategy_path("   ") is None
    # missing identifier must not resolve
    assert legacy_module._strategy_path("missing.py") is None


def test_contained_client_data_file_accepts_signals_dir_and_widened_trees(
    monkeypatch, tmp_path
):
    """The default containment base is the whole DATA_DIR: production keeps
    signal CSVs under DATA_DIR / "signals" (server_planning/01_current_state.md,
    frontend placeholder /home/ubuntu/data/signals/...), which is NOT inside
    DATA_DIR / "ohlcv". Callers that manage a single subtree narrow via
    base_dir — the resample and symbol-delete seams do exactly that.
    """

    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", tmp_path)
    signals_csv = tmp_path / "signals" / "signals_demo.csv"
    signals_csv.parent.mkdir(parents=True, exist_ok=True)
    signals_csv.write_text("Symbol;Action\nAAPL;buy\n", encoding="utf-8")
    outside = tmp_path.parent / "outside.csv"
    outside.write_text("x", encoding="utf-8")

    # Default base: the whole DATA_DIR tree, so the signals directory works.
    assert viewer.http_helpers._contained_client_data_file(
        str(signals_csv), allowed_suffix=".csv"
    ) == signals_csv.resolve()
    # Narrowed base (resample / symbol-delete seam): ohlcv only.
    assert (
        viewer.http_helpers._contained_client_data_file(
            str(signals_csv), allowed_suffix=".csv", base_dir=tmp_path / "ohlcv"
        )
        is None
    )
    # Anything outside DATA_DIR is still rejected under the default base.
    assert (
        viewer.http_helpers._contained_client_data_file(
            str(outside), allowed_suffix=".csv"
        )
        is None
    )
    assert outside.exists()


def test_viewer_ohlcv_loader_rejects_wildcard_identity_and_match_budget(monkeypatch, tmp_path):
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    core._OHLCV_DF_CACHE.clear()
    _write_store_ohlcv(tmp_path, "dukascopy", "EURUSD", asset_class="forex")

    assert core._load_ohlcv_df("*", "1h") is None
    assert core._load_ohlcv_df("EURUSD", "*") is None

    _write_store_ohlcv(tmp_path, "yfinance", "EURUSD", asset_class="forex")
    candidates = core._ohlcv_candidates(
        (tmp_path / "ohlcv").resolve(),
        "EURUSD",
        "1h",
    )
    assert candidates
    assert all("dukascopy" in str(path) for path in candidates)

    _write_store_ohlcv(
        tmp_path, "dukascopy", "EURUSD", asset_class="forex", segment="extra"
    )
    monkeypatch.setattr(core, "_OHLCV_MAX_MATCHES", 1)

    assert core._load_ohlcv_df("EURUSD", "1h") is None
    core._OHLCV_DF_CACHE.clear()


def test_viewer_ohlcv_candidates_use_the_store_dataset_ranking(
    monkeypatch, tmp_path
):
    """The viewer must display the same source the engines select: the
    store's dataset ranking (asset-class plausibility, then source
    priority), not a private table — a huggingface copy outranks dukascopy
    for ``find_dataset``, so the chart must show huggingface too."""
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    core._OHLCV_DF_CACHE.clear()
    _write_store_ohlcv(tmp_path, "dukascopy", "EURUSD", asset_class="forex")
    _write_store_ohlcv(tmp_path, "huggingface", "EURUSD", asset_class="forex")

    candidates = core._ohlcv_candidates(
        (tmp_path / "ohlcv").resolve(),
        "EURUSD",
        "1h",
    )
    assert candidates
    assert all("huggingface" in str(path) for path in candidates)
    core._OHLCV_DF_CACHE.clear()


def test_viewer_ohlcv_loader_enforces_byte_budget(monkeypatch, tmp_path):
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    monkeypatch.setattr(core, "_OHLCV_MAX_BYTES", 1)
    core._OHLCV_DF_CACHE.clear()
    _write_store_ohlcv(tmp_path, "dukascopy", "EURUSD", asset_class="forex")

    assert core._load_ohlcv_df("EURUSD", "1h") is None
    core._OHLCV_DF_CACHE.clear()


def test_viewer_ohlcv_loader_reads_only_canonical_columns(monkeypatch, tmp_path):
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    core._OHLCV_DF_CACHE.clear()
    _write_store_ohlcv(
        tmp_path,
        "dukascopy",
        "EURUSD",
        asset_class="forex",
        frame=pd.DataFrame(
            {
                "timestamp": pd.date_range("2024-01-01", periods=2, freq="h", tz="UTC"),
                "open": [1.0, 1.1],
                "high": [1.2, 1.3],
                "low": [0.9, 1.0],
                "close": [1.1, 1.2],
                "volume": [2, 3],
                "untrusted_extra": ["x" * 1000, "y" * 1000],
            }
        ),
    )
    observed: dict[str, object] = {}
    original = core.pq.ParquetFile.iter_batches

    def tracked_iter_batches(self, *args, **kwargs):
        observed["columns"] = kwargs.get("columns")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(core.pq.ParquetFile, "iter_batches", tracked_iter_batches)

    loaded = core._load_ohlcv_df("EURUSD", "1h")

    assert loaded is not None
    assert observed["columns"] == core._OHLCV_COLUMNS
    assert "untrusted_extra" not in loaded.columns
    core._OHLCV_DF_CACHE.clear()


def test_viewer_ohlcv_loader_rejects_noncanonical_schema_before_read(monkeypatch, tmp_path):
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    core._OHLCV_DF_CACHE.clear()
    _write_store_ohlcv(
        tmp_path,
        "dukascopy",
        "BAD",
        asset_class="forex",
        frame=pd.DataFrame(
            {
                "timestamp": pd.date_range("2024-01-01", periods=2, freq="h", tz="UTC"),
                "open": [1.0, 1.1],
                "high": [1.2, 1.3],
                "low": [0.9, 1.0],
                "close": [1.1, 1.2],
                "untrusted_extra": ["x" * 1000, "y" * 1000],
            }
        ),
    )

    def fail_iter_batches(*_args, **_kwargs):
        raise AssertionError("noncanonical parquet must be rejected before batching")

    monkeypatch.setattr(core.pq.ParquetFile, "iter_batches", fail_iter_batches)

    assert core._load_ohlcv_df("BAD", "1h") is None
    core._OHLCV_DF_CACHE.clear()


def test_viewer_ohlcv_loader_maps_mixed_case_columns_to_canonical_names(monkeypatch, tmp_path):
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    core._OHLCV_DF_CACHE.clear()
    _write_store_ohlcv(
        tmp_path,
        "dukascopy",
        "EURUSD",
        asset_class="forex",
        frame=pd.DataFrame(
            {
                "Timestamp": pd.date_range("2024-01-01", periods=2, freq="h", tz="UTC"),
                "Open": [1.0, 1.1],
                "HIGH": [1.2, 1.3],
                "low": [0.9, 1.0],
                "Close": [1.1, 1.2],
                "Volume": [2, 3],
                "untrusted_extra": ["x", "y"],
            }
        ),
    )
    observed: dict[str, object] = {}
    original = core.pq.ParquetFile.iter_batches

    def tracked_iter_batches(self, *args, **kwargs):
        observed["columns"] = kwargs.get("columns")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(core.pq.ParquetFile, "iter_batches", tracked_iter_batches)

    loaded = core._load_ohlcv_df("EURUSD", "1h")

    assert loaded is not None
    assert observed["columns"] == ["Timestamp", "Open", "HIGH", "low", "Close", "Volume"]
    assert list(loaded.columns) == core._OHLCV_COLUMNS
    assert len(loaded) == 2
    assert "untrusted_extra" not in loaded.columns
    core._OHLCV_DF_CACHE.clear()


def test_viewer_ohlcv_parquet_reader_rejects_a_bid_timestamp_only_schema(tmp_path):
    """Nothing maps ``bid_timestamp`` to ``timestamp``: refuse the schema up front."""
    from viewer import core

    path = tmp_path / "bid_timestamp.parquet"
    pd.DataFrame(
        {
            "bid_timestamp": pd.date_range("2024-01-01", periods=2, freq="D", tz="UTC"),
            **{f"bid_{column}": [1.0, 1.1] for column in ("open", "high", "low", "close", "volume")},
        }
    ).to_parquet(path)

    with pytest.raises(ValueError, match=r"missing canonical columns: \['timestamp'\]"):
        core._read_parquet_frame_bounded(path, 10)


def test_viewer_ohlcv_loader_fills_null_canonical_prices_from_the_bid_side(monkeypatch, tmp_path):
    """Plain OHLC beside ``bid_*``: non-null plain values win, nulls take the bid."""
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    core._OHLCV_DF_CACHE.clear()
    columns = ("open", "high", "low", "close", "volume")
    _write_store_ohlcv(
        tmp_path,
        "dukascopy",
        "XAUUSD",
        "1d",
        asset_class="metals",
        frame=pd.DataFrame(
            {
                "timestamp": pd.date_range("2024-01-01", periods=2, freq="D", tz="UTC"),
                **{column: [5.0, float("nan")] for column in columns},
                **{f"bid_{column}": [1.0, 1.1] for column in columns},
            }
        ),
    )

    loaded = core._load_ohlcv_df("XAUUSD", "1d")

    assert loaded is not None
    for column in columns:
        assert loaded[column].tolist() == [5.0, 1.1]
    core._OHLCV_DF_CACHE.clear()


@pytest.mark.parametrize(
    "gap",
    [("open", "high", "low", "close"), ("open",), ("high",), ("low",), ("close",)],
    ids=["all", "open", "high", "low", "close"],
)
def test_live_quote_fallback_skips_bars_without_a_price(monkeypatch, gap):
    """A gap in the stored bars must not be served as a quote of 0.0."""
    from viewer import core
    from viewer.routers import live

    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=2, freq="h", tz="UTC"),
            **{
                column: [1.1, float("nan") if column in gap else 1.2]
                for column in ("open", "high", "low", "close")
            },
            "volume": [float("nan"), 3.0],
        }
    )
    monkeypatch.setattr(core, "_load_ohlcv_df", lambda *_args, **_kwargs: frame)

    payload = live._fallback_live_quote_payload("EURUSD")

    assert payload is not None
    assert len(payload["bars"]) == 1
    assert payload["latest"]["close"] == 1.1
    assert payload["latest"]["volume"] == 0.0

    monkeypatch.setattr(core, "_load_ohlcv_df", lambda *_args, **_kwargs: frame.tail(1))
    assert live._fallback_live_quote_payload("EURUSD") is None


def test_viewer_ohlcv_loader_reads_bid_ask_only_dukascopy_schema(
    monkeypatch, tmp_path
):
    """Dukascopy parquets store bid_/ask_ columns only; the viewer must map
    them with the same shared bid-side convention the backtest engine uses
    (``shared.ohlcv_store.normalize_ohlcv_frame``), not reject the file."""
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    core._OHLCV_DF_CACHE.clear()
    _write_store_ohlcv(
        tmp_path,
        "dukascopy",
        "XAUUSD",
        "1d",
        asset_class="metals",
        frame=pd.DataFrame(
            {
                "timestamp": pd.date_range("2024-01-01", periods=2, freq="D", tz="UTC"),
                "bid_open": [1.0, 1.1],
                "bid_high": [1.2, 1.3],
                "bid_low": [0.9, 1.0],
                "bid_close": [1.1, 1.2],
                "bid_volume": [2.0, 3.0],
                "ask_open": [2.0, 2.1],
                "ask_high": [2.2, 2.3],
                "ask_low": [1.9, 2.0],
                "ask_close": [2.1, 2.2],
                "ask_volume": [20.0, 30.0],
            }
        ),
    )

    loaded = core._load_ohlcv_df("XAUUSD", "1d")

    assert loaded is not None
    assert list(loaded.columns) == core._OHLCV_COLUMNS
    assert loaded["open"].tolist() == [1.0, 1.1]
    assert loaded["high"].tolist() == [1.2, 1.3]
    assert loaded["low"].tolist() == [0.9, 1.0]
    assert loaded["close"].tolist() == [1.1, 1.2]
    assert loaded["volume"].tolist() == [2.0, 3.0]
    core._OHLCV_DF_CACHE.clear()


def _write_two_sided_store_ohlcv(tmp_path, *, spread: float, rows: int = 30) -> None:
    prices = {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0}
    _write_store_ohlcv(
        tmp_path,
        "dukascopy",
        "EURUSD",
        "1h",
        asset_class="forex",
        frame=pd.DataFrame(
            {
                "timestamp": pd.date_range("2024-01-01", periods=rows, freq="h", tz="UTC"),
                **{f"bid_{column}": [price] * rows for column, price in prices.items()},
                **{f"ask_{column}": [price + spread] * rows for column, price in prices.items()},
                "bid_volume": [1000.0] * rows,
            }
        ),
    )


def test_viewer_ohlcv_loader_keeps_the_ask_side_only_on_request(monkeypatch, tmp_path):
    """The two views of one file must not answer for each other from the cache."""
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    core._OHLCV_DF_CACHE.clear()
    _write_two_sided_store_ohlcv(tmp_path, spread=0.5)

    for _ in range(2):
        chart = core._load_ohlcv_df("EURUSD", "1h")
        replay = core._load_ohlcv_df("EURUSD", "1h", ask_side=True)
        assert list(chart.columns) == core._OHLCV_COLUMNS
        assert replay["close"].tolist() == [100.0] * 30
        assert replay["ask_close"].tolist() == [100.5] * 30
        assert "ask_volume" not in replay.columns
    core._OHLCV_DF_CACHE.clear()


@pytest.mark.parametrize("above_row_budget", [False, True])
def test_signal_replay_charges_the_stored_ask_side(
    viewer_client, monkeypatch, tmp_path, above_row_budget
):
    """A saved replay on bid/ask data must pay the quoted spread, not a bps guess.

    #805: also from a file with more rows than the budget; only the replayed
    days count.
    """
    import threading

    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    core._OHLCV_DF_CACHE.clear()
    _write_two_sided_store_ohlcv(tmp_path, spread=0.5, rows=100)
    if above_row_budget:
        monkeypatch.setattr(core, "_OHLCV_MAX_ROWS", 60)
    saved = []
    real_adapter = viewer.routers.backtests.SignalReplayAdapter

    class _RecordingAdapter(real_adapter):
        def run(self, **kwargs):
            result = super().run(**kwargs)
            saved.append(result)
            return result

    monkeypatch.setattr(viewer.routers.backtests, "SignalReplayAdapter", _RecordingAdapter)

    response = viewer_client.post(
        "/api/backtests/run-signals",
        json={
            "signals": [
                {
                    "timestamp": "2024-01-01T12:00:00Z",
                    "symbol": "EURUSD",
                    "action": "buy",
                    "entry_price": 100.0,
                    "stop_loss": 90.0,
                    "take_profit": 120.0,
                    "timeframe": "1h",
                }
            ],
            "start_date": "2024-01-01",
            "end_date": "2024-01-02",
            "timeframe": "1h",
            "auto_download": False,
            "fees_zero": True,
        },
    )
    assert response.status_code == 202
    thread = viewer.http_helpers.DATA_TASKS[response.json()["task_id"]]["thread"]
    assert isinstance(thread, threading.Thread)
    thread.join(timeout=30)
    assert not thread.is_alive()

    assert len(saved) == 1
    assert saved[0].meta.data["slippage"]["models"]["EURUSD"]["price_basis"] == "bid_ask"
    assert [trade.entry_price for trade in saved[0].trades] == [pytest.approx(100.5)]
    core._OHLCV_DF_CACHE.clear()


def test_viewer_ohlcv_loader_rejects_mixed_case_schema_missing_canonical_column(
    monkeypatch, tmp_path
):
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    core._OHLCV_DF_CACHE.clear()
    _write_store_ohlcv(
        tmp_path,
        "dukascopy",
        "MIXED",
        asset_class="forex",
        frame=pd.DataFrame(
            {
                "Timestamp": pd.date_range("2024-01-01", periods=2, freq="h", tz="UTC"),
                "Open": [1.0, 1.1],
                "High": [1.2, 1.3],
                "Low": [0.9, 1.0],
                "Close": [1.1, 1.2],
            }
        ),
    )

    def fail_iter_batches(*_args, **_kwargs):
        raise AssertionError("incomplete mixed-case parquet must be rejected before batching")

    monkeypatch.setattr(core.pq.ParquetFile, "iter_batches", fail_iter_batches)

    assert core._load_ohlcv_df("MIXED", "1h") is None
    core._OHLCV_DF_CACHE.clear()


def test_viewer_ohlcv_loader_defers_footer_reads_to_signature_cache_misses(
    monkeypatch, tmp_path
):
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    core._OHLCV_DF_CACHE.clear()
    _write_store_ohlcv(
        tmp_path,
        "dukascopy",
        "INCOMPLETE",
        asset_class="forex",
        frame=pd.DataFrame(
            {
                "timestamp": pd.date_range("2024-01-01", periods=2, freq="h", tz="UTC"),
                "open": [1.0, 1.1],
                "high": [1.2, 1.3],
                "low": [0.9, 1.0],
                "close": [1.1, 1.2],
            }
        ),
    )

    assert core._load_ohlcv_df("INCOMPLETE", "1h") is None

    def fail_row_count(*_args, **_kwargs):
        raise AssertionError("parquet footer must not be read for an unchanged signature")

    monkeypatch.setattr(core, "_parquet_row_count", fail_row_count)

    assert core._load_ohlcv_df("INCOMPLETE", "1h") is None
    core._OHLCV_DF_CACHE.clear()


def test_viewer_ohlcv_loader_rechecks_signature_when_source_changes(monkeypatch, tmp_path):
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    core._OHLCV_DF_CACHE.clear()
    path = _write_store_ohlcv(tmp_path, "dukascopy", "EURUSD", asset_class="forex")

    first = core._load_ohlcv_df("EURUSD", "1h")

    assert first is not None
    assert len(first) == 4

    footer_reads: list[str] = []
    parquet_row_count = core._parquet_row_count

    def tracked_row_count(target):
        footer_reads.append(str(target))
        return parquet_row_count(target)

    monkeypatch.setattr(core, "_parquet_row_count", tracked_row_count)
    pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01T00:00:00Z", periods=6, freq="1h"),
            "open": [1.0] * 6,
            "high": [1.1] * 6,
            "low": [0.9] * 6,
            "close": [1.05] * 6,
            "volume": [10] * 6,
        }
    ).to_parquet(path, index=False)

    second = core._load_ohlcv_df("EURUSD", "1h")

    assert footer_reads == [str(path)]
    assert second is not None
    assert len(second) == 6
    core._OHLCV_DF_CACHE.clear()


def test_task_routes_reject_invalid_task_ids(viewer_client):

    for task_id in ("short", "bad_id", "a" * 65):
        response = viewer_client.get(f"/api/data/tasks/{task_id}")
        assert response.status_code == 400
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        viewer.http_helpers._validated_task_id("../escape")
    assert exc_info.value.status_code == 400


def test_viewer_ohlcv_loader_rejects_row_budget_before_materialization(monkeypatch, tmp_path):
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
    monkeypatch.setattr(core, "_OHLCV_MAX_ROWS", 3)
    core._OHLCV_DF_CACHE.clear()
    _write_store_ohlcv(tmp_path, "dukascopy", "EURUSD", asset_class="forex")
    def fail_materialization(*_args):
        raise AssertionError("rows were materialized")

    monkeypatch.setattr(core, "_read_parquet_frame_bounded", fail_materialization)

    assert core._load_ohlcv_df("EURUSD", "1h") is None


def _write_grouped_bid_ask_store(root, rows=40, group=10):
    """One hourly two-sided file with several row groups, like the Dukascopy ones."""
    path = _write_store_ohlcv(root, "dukascopy", "EURUSD", asset_class="forex")
    frame = pd.DataFrame(
        {"timestamp": pd.date_range("2024-01-01T00:00:00Z", periods=rows, freq="1h")}
    )
    for side, price in (("bid", 1.0), ("ask", 1.1)):
        for column in ("open", "high", "low", "close", "volume"):
            frame[f"{side}_{column}"] = price
    frame.to_parquet(path, index=False, row_group_size=group)
    return path


@pytest.mark.parametrize(
    ("first", "last"), [(8, 12), (0, 4), (35, 39), (19, 19)]
)
def test_a_time_range_reads_a_file_above_the_row_budget(monkeypatch, tmp_path, first, last):
    """#805: the budget counts the rows of the range, not those of the file."""
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(core, "_OHLCV_MAX_ROWS", 5)
    core._OHLCV_DF_CACHE.clear()
    _write_grouped_bid_ask_store(tmp_path)
    stamps = pd.date_range("2024-01-01T00:00:00Z", periods=40, freq="1h")

    loaded = core._load_ohlcv_df(
        "EURUSD", "1h", ask_side=True, time_range=(stamps[first], stamps[last])
    )

    assert loaded is not None
    assert list(loaded["timestamp"]) == list(stamps[first : last + 1])
    assert set(loaded["ask_close"]) == {1.1}
    # A partial frame must never answer a later request for the whole file.
    assert not core._OHLCV_DF_CACHE


def test_a_time_range_is_not_answered_from_the_cached_whole_file(monkeypatch, tmp_path):
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    core._OHLCV_DF_CACHE.clear()
    _write_grouped_bid_ask_store(tmp_path)
    stamps = pd.date_range("2024-01-01T00:00:00Z", periods=40, freq="1h")

    assert len(core._load_ohlcv_df("EURUSD", "1h")) == 40
    assert core._OHLCV_DF_CACHE
    ranged = core._load_ohlcv_df("EURUSD", "1h", time_range=(stamps[8], stamps[12]))

    assert list(ranged["timestamp"]) == list(stamps[8:13])
    assert len(core._load_ohlcv_df("EURUSD", "1h")) == 40
    core._OHLCV_DF_CACHE.clear()


def test_a_time_range_above_the_row_budget_is_refused_with_the_limit(
    monkeypatch, tmp_path, caplog
):
    from viewer import core

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(core, "_OHLCV_MAX_ROWS", 5)
    core._OHLCV_DF_CACHE.clear()
    _write_grouped_bid_ask_store(tmp_path)
    stamps = pd.date_range("2024-01-01T00:00:00Z", periods=40, freq="1h")

    with caplog.at_level("WARNING"):
        assert core._load_ohlcv_df("EURUSD", "1h") is None
        assert (
            core._load_ohlcv_df("EURUSD", "1h", time_range=(stamps[8], stamps[13])) is None
        )
    messages = [r.getMessage() for r in caplog.records if "row budget" in r.getMessage()]
    assert len(messages) == 2
    assert all("limit 5" in message for message in messages)


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [("2024-01-10", "2024-01-11", 361), ("", "2024-01-11", None), ("junk", "x", None)],
)
def test_a_backtest_chart_falls_back_to_its_window_on_a_large_file(
    monkeypatch, tmp_path, start, end, expected
):
    """#805: the window plus seven days on each side, when the file is too large."""
    from types import SimpleNamespace

    from viewer import core
    from viewer.routers import backtests

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(core, "_OHLCV_MAX_ROWS", 500)
    core._OHLCV_DF_CACHE.clear()
    _write_grouped_bid_ask_store(tmp_path, rows=1000, group=100)
    result = SimpleNamespace(meta=SimpleNamespace(backtest_start=start, backtest_end=end))

    loaded = backtests._load_backtest_ohlcv_df("EURUSD", "1h", result)

    assert (None if loaded is None else len(loaded)) == expected


def test_a_backtest_chart_still_uses_the_whole_file_when_it_fits(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from viewer import core
    from viewer.routers import backtests

    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    core._OHLCV_DF_CACHE.clear()
    _write_grouped_bid_ask_store(tmp_path, rows=1000, group=100)
    result = SimpleNamespace(
        meta=SimpleNamespace(backtest_start="2024-01-10", backtest_end="2024-01-11")
    )

    assert len(backtests._load_backtest_ohlcv_df("EURUSD", "1h", result)) == 1000
    core._OHLCV_DF_CACHE.clear()


def test_a_time_range_only_reads_the_row_groups_it_overlaps(tmp_path):
    import pyarrow.parquet as pq

    from viewer import core

    path = _write_grouped_bid_ask_store(tmp_path)
    stamps = pd.date_range("2024-01-01T00:00:00Z", periods=40, freq="1h")
    parquet_file = pq.ParquetFile(path)

    assert core._row_groups_in_range(
        parquet_file, "timestamp", (stamps[9], stamps[10])
    ) == [0, 1]
    assert core._row_groups_in_range(
        parquet_file,
        "timestamp",
        (stamps[39] + pd.Timedelta("1h"), stamps[39] + pd.Timedelta("2h")),
    ) == []


def test_failed_maintenance_rollback_retains_journal_and_requires_manual_cleanup(
    tmp_path,
    monkeypatch,
):
    import viewer.main as viewer_app_module

    artifact = tmp_path / "asset-1.json"
    artifact.write_text("payload", encoding="utf-8")
    journal = viewer.http_helpers._maintenance_journal_path(artifact)
    staged = viewer.http_helpers._maintenance_staged_path(artifact)
    real_replace = viewer_app_module.os.replace

    def fail_restore(source, destination):
        if Path(source) == staged and Path(destination) == artifact:
            raise OSError("restore failed")
        return real_replace(source, destination)

    monkeypatch.setattr(viewer_app_module.os, "replace", fail_restore)

    def fail_database_delete(_asset_id):
        raise OSError("database delete failed")

    result = viewer.http_helpers._delete_asset_with_artifacts(
        "asset-1",
        kind="portfolio",
        artifact_path=artifact,
        db_delete=fail_database_delete,
    )

    assert result["status"] == "cleanup_pending"
    assert result["manual_required"] is True
    assert result["recovery_required"] is True
    assert journal.exists()
    assert staged.exists()
    assert not artifact.exists()
    assert json.loads(journal.read_text(encoding="utf-8"))["phase"] == "rollback_failed"
    assert not viewer.http_helpers._recover_maintenance_delete_journal(
        journal,
        kind="portfolio",
        expected_path=artifact,
        db_delete=lambda _asset_id: True,
    )
    assert journal.exists()


# ---------------------------------------------------------------------------
# Seam 8: backtest result paths loaded by id (#230)
# ---------------------------------------------------------------------------


def _trades_result(backtest_id: str):
    from shared.models import BacktestMeta, BacktestResult

    return BacktestResult(
        meta=BacktestMeta(
            id=backtest_id,
            created_at="2026-01-01T00:00:00Z",
            engine="native",
            strategies=["Demo"],
        ),
        trades=[],
        stats={},
    )


def test_contained_backtest_result_path_refuses_escape(monkeypatch, tmp_path):
    from viewer import core

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(core, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(viewer.http_helpers, "BACKTESTS_DIR", core.BACKTESTS_DIR)

    expected = (backtests_dir / "abc-123_X.Y").resolve()
    assert (
        core._contained_backtest_result_path("abc-123_X.Y")
        == expected.with_name("abc-123_X.Y.trades.json")
    )

    for raw in (
        "../escape",
        "..",
        ".",
        "",
        "   ",
        "a/b",
        "a\\b",
        "/abs/path",
        "C:\\temp\\x",
        "a:b",
        "..%2Fescape",
        "id name",
        None,
    ):
        assert core._contained_backtest_result_path(raw) is None, f"{raw!r} must be refused"

    # A symlink planted inside the tree must not be followed out of it.
    outside = tmp_path / "outside.trades.json"
    _trades_result("outside").save(outside)
    link = backtests_dir / "link.trades.json"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation not permitted on this platform")
    assert core._contained_backtest_result_path("link") is None


def test_backtest_result_load_root_confines_reads(tmp_path):
    from shared.models import BacktestResult

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    inside = backtests_dir / "ok.trades.json"
    outside = tmp_path / "outside.trades.json"
    _trades_result("ok").save(inside)
    _trades_result("outside").save(outside)

    assert BacktestResult.load(inside, root=backtests_dir).meta.id == "ok"
    with pytest.raises(ValueError):
        BacktestResult.load(outside, root=backtests_dir)
    # A `..` segment that resolves outside the root is refused after resolving.
    with pytest.raises(ValueError):
        BacktestResult.load(backtests_dir / ".." / "outside.trades.json", root=backtests_dir)
    # Without root the CLI contract is unchanged: any path loads as given.
    assert BacktestResult.load(outside).meta.id == "outside"


def test_backtest_stats_endpoint_never_reads_outside_backtests_dir(
    security_client, tmp_path, monkeypatch
):
    """An id that escapes BACKTESTS_DIR is a 404, not a file read (#230).

    The spy proves the stats handler's ``_load_result`` fallback never
    reaches ``BacktestResult.load`` for a rejected id: containment refuses
    before any file read, not merely after a failed open.
    """

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    # Pin the stored-row lookup to miss so the JSON fallback — the path the
    # bare join used to take — is what the spy observes.
    monkeypatch.setattr(viewer.http_helpers, "load_backtest_result", lambda _id: None)
    load_calls = _spy_backtest_result_load(monkeypatch)

    # A perfectly valid artifact parked OUTSIDE the backtests tree: if the
    # loader still joined the raw id it would be served.
    secret = tmp_path / "escape.trades.json"
    _trades_result("escape").save(secret)

    for bad_id in ("../escape", "..%2Fescape", "a/b", "/etc/passwd"):
        response = security_client.get(f"/api/backtest/{bad_id}/stats")
        assert response.status_code in {400, 404, 422}, (bad_id, response.status_code)
        assert response.status_code != 200
    assert secret.exists()
    assert load_calls == []

    # The contained id still serves normally.
    _trades_result("real-run").save(backtests_dir / "real-run.trades.json")
    response = security_client.get("/api/backtest/real-run/stats")
    assert response.status_code == 200, response.text
    assert load_calls == [str((backtests_dir / "real-run.trades.json").resolve())]


def test_backtest_rename_refuses_an_id_that_escapes_backtests_dir(
    security_client, tmp_path, monkeypatch
):
    """The write side of the same join must not rename-save outside the tree."""
    import asyncio

    from fastapi import HTTPException


    result = _trades_result("row-loaded")
    monkeypatch.setattr(viewer.http_helpers, "_load_result", lambda _id: result)

    response = security_client.patch(
        "/api/backtests/..%2Fescape",
        json={"name": "new title"},
    )
    assert response.status_code in {400, 404, 422}, response.status_code

    # Routing cannot deliver a raw separator, but the guard must refuse the
    # id itself: a stored row loaded by id is never written outside the tree.
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            viewer.routers.backtests.rename_backtest(
                "../escape", viewer.http_helpers.NameUpdateRequest(name="x")
            )
        )
    assert exc_info.value.status_code == 400
    assert not (tmp_path / "escape.trades.json").exists()


def _spy_backtest_result_load(monkeypatch) -> list[str]:
    """Record every ``BacktestResult.load`` call; delegate to the real one.

    Patches the classmethod on the shared model, so both viewer loaders
    (``viewer.core`` and ``viewer.main``) are observed through one spy.
    """
    from shared.models import BacktestResult

    calls: list[str] = []
    real_load = BacktestResult.load.__func__

    def _spy(cls, path, *, root=None):
        calls.append(str(path))
        return real_load(cls, path, root=root)

    monkeypatch.setattr(BacktestResult, "load", classmethod(_spy))
    return calls


def test_core_load_result_never_reads_outside_backtests_dir(monkeypatch, tmp_path):
    """``viewer.core._load_result`` must refuse escape ids before any read (#230).

    A valid artifact is planted at every location the OLD bare
    ``BACKTESTS_DIR / f"{id}.trades.json"`` join would have resolved to —
    outside the tree for ``..``/absolute ids, inside it for an id with a
    space — so a regression to the bare join is caught by the spy, not just
    by the return value.
    """
    from viewer import core

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(core, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(viewer.http_helpers, "BACKTESTS_DIR", core.BACKTESTS_DIR)
    calls = _spy_backtest_result_load(monkeypatch)

    _trades_result("escape").save(tmp_path / "escape.trades.json")
    absolute_id = str(tmp_path / "abs")
    _trades_result("abs").save(tmp_path / "abs.trades.json")
    _trades_result("id name").save(backtests_dir / "id name.trades.json")
    _trades_result("real").save(backtests_dir / "real.trades.json")

    for bad_id in ("../escape", "..", "a/b", absolute_id, "id name"):
        assert core._load_result(bad_id) is None, bad_id
    # The contained id still loads — proving the spy observes real calls.
    assert core._load_result("real") is not None
    assert calls == [str((backtests_dir / "real.trades.json").resolve())]


def test_main_load_result_never_reads_outside_backtests_dir(monkeypatch, tmp_path):
    """``viewer.http_helpers._load_result`` JSON fallback is contained the same way.

    The stored-row lookup is pinned to miss so the JSON fallback is what
    runs — exactly the path the bare join used to take — regardless of what
    other tests left in the shared test database.
    """

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(viewer.http_helpers, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(viewer.http_helpers, "load_backtest_result", lambda _id: None)
    calls = _spy_backtest_result_load(monkeypatch)

    _trades_result("escape").save(tmp_path / "escape.trades.json")
    absolute_id = str(tmp_path / "abs")
    _trades_result("abs").save(tmp_path / "abs.trades.json")
    _trades_result("id name").save(backtests_dir / "id name.trades.json")
    _trades_result("real").save(backtests_dir / "real.trades.json")

    for bad_id in ("../escape", "..", "a/b", absolute_id, "id name"):
        assert viewer.http_helpers._load_result(bad_id) is None, bad_id
    assert viewer.http_helpers._load_result("real") is not None
    assert calls == [str((backtests_dir / "real.trades.json").resolve())]


def test_run_output_id_imports_artifact_row_when_child_write_failed(
    isolated_db, monkeypatch, tmp_path
):
    """A viewer run whose child SQLite write failed stays visible (S04 fix).

    ``runner.cli run`` names the artifact ``{strategy}_{ts}.trades.json``
    while the id it stamps is ``native-{strategy}-{ts}``, so the run task
    resolves its result link from the artifact's own meta. The child writes
    the artifact and the SQLite row in two steps; when the row write fails
    (most plausibly a locked database under contention with the viewer) the
    run still succeeded, and before this fix the task's ``backtest_id``
    answered 404 — and vanished from the list — until the viewer restarted.

    The read path is read-only, so the write path back-fills the row instead.
    """
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(viewer.http_helpers, "BACKTESTS_DIR", backtests_dir)

    result = _trades_result("native-demo-20260101-120000")
    artifact = backtests_dir / "demo_20260101-120000.trades.json"
    result.save(artifact)

    output_path, backtest_id = viewer.http_helpers._resolve_backtest_output_id(str(artifact))

    assert output_path == str(artifact)
    assert backtest_id == "native-demo-20260101-120000"
    # The row the child failed to write is back-filled, so the result link,
    # the trades/stats reads and the list entry all resolve instead of 404ing.
    assert shared.backtest_store.load_backtest_metadata_row(backtest_id) is not None
    assert viewer.http_helpers._load_result(backtest_id) is not None


def test_load_result_json_fallback_never_writes_sqlite(isolated_db, monkeypatch, tmp_path):
    """The ``_load_result`` JSON fallback is read-only (S04/VIEW-D02).

    A GET that misses the stored row used to back-fill SQLite from the
    artifact on every read; the write now lives only in the explicit
    ``migrate_json_to_sqlite`` startup pass and in the run-task import, so
    the read must leave the database exactly as it found it.

    The assertion is on observable database state, not on a module binding:
    a spy on ``shared.backtest_store.save_result_to_sqlite`` cannot see a
    caller that imported the name directly (which is exactly how the old
    back-fill was wired), so it would pass on the unfixed code.
    """
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(viewer.http_helpers, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(viewer.http_helpers, "load_backtest_result", lambda _id: None)

    _trades_result("json-only").save(backtests_dir / "json-only.trades.json")

    loaded = viewer.http_helpers._load_result("json-only")

    assert loaded is not None
    assert loaded.meta.id == "json-only"
    assert shared.backtest_store.load_backtest_metadata_row("json-only") is None

    # Positive control: the same assertion can see a row once something
    # writes one, so the pass above proves "nothing wrote" rather than
    # "the sandbox database is not the one under test".
    shared.backtest_store.save_result_to_sqlite(loaded)
    assert shared.backtest_store.load_backtest_metadata_row("json-only") is not None

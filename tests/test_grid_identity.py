"""The grid result identity: what it must catch, and what it must refuse.

Every case here is a way a persisted grid cell can stop answering the question
it was computed for. The rule under test is the same in all of them: an
identity that cannot be established, or that no longer holds, is a refusal --
never a warning attached to numbers that are still served.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from runner.grid_identity import (
    GRID_IDENTITY_VERSION,
    cell_identity,
    data_fingerprint,
    data_staleness_reason,
    fingerprint_of,
    identity_matches,
    read_identity,
    strategy_source_sha256,
)
from shared import loaded_code, ohlcv_store
from tests.helpers import write_ohlcv


def _write_frame(data_dir: Path, source: str, *, periods: int = 5) -> Path:
    """One AAPL/1d dataset under ``data_dir`` via the shared fixture helper."""
    closes = [float(index + 1) for index in range(periods)]
    return write_ohlcv(
        data_dir,
        "AAPL",
        pd.DataFrame(
            {
                "timestamp": pd.date_range(
                    "2024-01-01", periods=periods, freq="D", tz="UTC"
                ),
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "volume": [1.0] * periods,
            }
        ),
        timeframe="1d",
        source=source,
        asset_class="equity",
    )


def _dataset_path(data_dir: Path, source: str) -> Path:
    return ohlcv_store.data_path(data_dir, source, "AAPL", "1d")


def _setup(tmp_path: Path) -> None:
    """Create the inputs once; rewriting them would change the identity."""
    _write_frame(tmp_path / "data", "yfinance")
    strategy = tmp_path / "demo.py"
    strategy.write_text("STRATEGY_META = {'name': 'demo'}\n", encoding="utf-8")


def _identity(tmp_path: Path, *, rewrite_inputs: bool = False, **overrides) -> dict:
    if rewrite_inputs:
        _setup(tmp_path)
    data_dir = tmp_path / "data"
    strategy = tmp_path / "demo.py"
    payload = {
        "engine": "native",
        "strategy": str(strategy),
        "symbol": "AAPL",
        "timeframe": "1d",
        "start": "2024-01-01",
        "end": "2024-01-05",
        "capital": 10_000.0,
        "risk_pct": 0.01,
        "data_dir": str(data_dir),
    }
    payload.update(overrides)
    return cell_identity(**payload)


def test_identical_requests_produce_identical_identities(tmp_path):
    """Two runs over untouched inputs must agree, or the reuse gate is a coin flip.

    The two identities are built in separate calls and compared field by field
    (not a fingerprint compared to itself), so a non-deterministic half -- an
    insertion-ordered dict, a timestamp, an unstable hash -- is actually caught.
    """
    _setup(tmp_path)
    first = _identity(tmp_path)
    second = _identity(tmp_path)

    assert first["config"] == second["config"]
    assert first["config_fingerprint"] == second["config_fingerprint"]
    assert first["data"] == second["data"]
    assert first["fingerprint"] == second["fingerprint"]


@pytest.mark.parametrize(
    "override",
    [
        {"engine": "vectorbt"},
        {"symbol": "MSFT"},
        {"timeframe": "1h"},
        {"start": "2023-01-01"},
        {"end": "2024-06-01"},
        {"capital": 20_000.0},
        {"risk_pct": 0.02},
        {"max_leverage": 3.0},
        {"intrabar_resolution": "1-lower"},
        {"params": {"fast": 10}},
        {"max_position_exposure_pct": 1.0},
    ],
)
def test_every_config_knob_is_part_of_the_identity(tmp_path, override):
    """A knob that is not in the identity is a knob that cannot invalidate a cell."""
    assert _identity(tmp_path)["fingerprint"] != _identity(tmp_path, **override)["fingerprint"]


def test_the_strategy_source_is_part_of_the_identity(tmp_path):
    _setup(tmp_path)
    baseline = _identity(tmp_path)
    strategy = tmp_path / "demo.py"
    strategy.write_text(
        "STRATEGY_META = {'name': 'demo'}\n# edited\n", encoding="utf-8"
    )
    assert _identity(tmp_path)["fingerprint"] != baseline["fingerprint"]


def test_the_identity_is_stable_across_processes(tmp_path):
    """The recorded identity is compared in another process, on another run.

    A timestamp or an insertion-ordered dict would make every comparison a
    coin flip, so the whole gate would be noise.
    """
    _setup(tmp_path)
    identity = _identity(tmp_path)
    again = _identity(tmp_path)
    assert identity["config"] == again["config"]
    assert identity["data"] == again["data"]
    assert identity["fingerprint"] == again["fingerprint"]


def test_an_unreadable_strategy_is_not_a_wildcard(tmp_path):
    assert strategy_source_sha256(tmp_path / "missing.py") is None


def test_the_data_fingerprint_changes_when_a_frame_is_rewritten(tmp_path):
    baseline = _identity(tmp_path)
    _write_frame(tmp_path / "data", "yfinance", periods=9)
    assert _identity(tmp_path)["fingerprint"] != baseline["fingerprint"]


def test_data_fingerprint_is_none_when_a_file_cannot_be_read(tmp_path):
    """Unknown is not "unchanged": it is a refusal."""
    missing = tmp_path / "gone.parquet"
    assert data_fingerprint([missing]) is None


def test_the_data_fingerprint_describes_every_candidate_frame(tmp_path):
    """A second source for the same symbol is part of what the cell read.

    The selector may pick a different winner once another copy appears, so the
    identity must describe every candidate. The invariant asserted here is the
    one `data_staleness_reason` re-checks at read time: the recorded fingerprint
    is the hash of the recorded file list, not of some prefix of it.
    """
    _setup(tmp_path)
    primary_only = _identity(tmp_path)["data"]

    _write_frame(tmp_path / "data", "other")
    with_rival = _identity(tmp_path)["data"]

    assert primary_only is not None
    assert len(primary_only["files"]) == 1
    assert len(with_rival["files"]) == 2
    # Both halves must agree with their own file list, and the second rival
    # must actually have moved the fingerprint.
    assert primary_only["fingerprint"] == fingerprint_of(primary_only["files"])
    assert with_rival["fingerprint"] == fingerprint_of(with_rival["files"])
    assert with_rival["fingerprint"] != primary_only["fingerprint"]


def test_the_symbol_is_matched_case_insensitively(tmp_path):
    """A lower-case request must find the same frame a upper-case one does."""
    _write_frame(tmp_path / "data", "yfinance")

    upper = _identity(tmp_path, symbol="AAPL")

    assert upper["data"] is not None
    assert len(upper["data"]["files"]) == 1

    lower = _identity(tmp_path, symbol="aapl")

    assert lower["data"] == upper["data"]


def test_the_candidate_frame_order_is_deterministic(tmp_path):
    """Two runs over the same tree must produce the same identity.

    `_candidate_frames` has one caller and `data_fingerprint` re-sorts its
    input, so the raw discovery order is not itself observable -- but the
    identity it feeds must still be stable run to run, or every comparison is
    a coin flip.
    """
    for source in ("yfinance", "other"):
        _write_frame(tmp_path / "data", source)

    first = _identity(tmp_path)["data"]
    second = _identity(tmp_path)["data"]

    assert first is not None
    assert len(first["files"]) == 2
    assert first == second
    assert first["fingerprint"] == fingerprint_of(first["files"])


def test_empty_params_have_a_stable_canonical_form(tmp_path):
    """No params and an empty params map must describe the same request."""
    _setup(tmp_path)

    no_params = _identity(tmp_path)
    explicit_empty = _identity(tmp_path, params={})

    assert no_params["config"]["params"] == "{}"
    assert no_params["fingerprint"] == explicit_empty["fingerprint"]


def test_identity_refuses_when_either_half_is_unknown(tmp_path):
    identity = _identity(tmp_path)
    unknown = {**identity, "data": None}

    assert identity_matches(identity, identity) == (True, "")
    ok, reason = identity_matches(identity, unknown)
    assert not ok
    assert "data half" in reason
    ok, reason = identity_matches(unknown, identity)
    assert not ok
    assert "data half" in reason


def test_identity_refuses_an_absent_or_older_recorded_identity(tmp_path):
    identity = _identity(tmp_path)

    ok, reason = identity_matches(None, identity)
    assert not ok
    assert "no grid identity" in reason

    ok, reason = identity_matches({**identity, "version": GRID_IDENTITY_VERSION + 1}, identity)
    assert not ok
    assert "version" in reason


def test_identity_names_the_config_fields_that_changed(tmp_path):
    identity = _identity(tmp_path)
    changed = _identity(tmp_path, capital=20_000.0)

    ok, reason = identity_matches(identity, changed)

    assert not ok
    assert "config changed" in reason
    assert "capital" in reason


def test_the_accounting_version_is_part_of_the_identity(tmp_path, monkeypatch):
    """A cell computed under older accounting must not satisfy a resume."""
    import runner.grid_identity as grid_identity

    current = _identity(tmp_path)
    assert current["config"]["accounting_version"] == grid_identity.ACCOUNTING_VERSION

    monkeypatch.setattr(grid_identity, "ACCOUNTING_VERSION", grid_identity.ACCOUNTING_VERSION + 1)
    bumped = _identity(tmp_path)

    assert bumped["fingerprint"] != current["fingerprint"]
    ok, reason = identity_matches(current, bumped)
    assert not ok
    assert "accounting_version" in reason


def test_a_pre_accounting_version_identity_is_refused_on_resume(tmp_path):
    """Artifacts written before the field existed carry no accounting version."""
    current = _identity(tmp_path)
    legacy_config = {k: v for k, v in current["config"].items() if k != "accounting_version"}
    legacy = {**current, "config": legacy_config}

    ok, reason = identity_matches(legacy, current)

    assert not ok
    assert "accounting_version" in reason


def test_read_identity_ignores_anything_it_cannot_parse(tmp_path):
    broken = tmp_path / "broken.trades.json"
    broken.write_text("{not json", encoding="utf-8")
    assert read_identity(broken) is None
    assert read_identity(tmp_path / "absent.trades.json") is None
    (tmp_path / "no_meta.json").write_text("{}", encoding="utf-8")
    assert read_identity(tmp_path / "no_meta.json") is None


def test_data_staleness_reason_passes_a_healthy_identity(tmp_path):
    _setup(tmp_path)
    assert data_staleness_reason(_identity(tmp_path)) is None


def test_data_staleness_reason_reports_a_changed_frame(tmp_path):
    _setup(tmp_path)
    identity = _identity(tmp_path)
    _write_frame(tmp_path / "data", "yfinance", periods=9)

    reason = data_staleness_reason(identity)

    assert reason is not None
    assert "changed" in reason


def test_data_staleness_reason_reports_a_deleted_frame(tmp_path):
    _setup(tmp_path)
    identity = _identity(tmp_path)
    _dataset_path(tmp_path / "data", "yfinance").unlink()

    reason = data_staleness_reason(identity)

    assert reason is not None
    assert "gone" in reason


def test_data_staleness_reason_detects_a_tampered_file_list(tmp_path):
    """A hand-edited identity must not certify data it does not describe."""
    _setup(tmp_path)
    identity = _identity(tmp_path)
    tampered = {**identity, "data": {**identity["data"], "fingerprint": "0" * 64}}

    reason = data_staleness_reason(tampered)

    assert reason is not None
    assert "fingerprint" in reason


def test_data_staleness_reason_refuses_a_malformed_recorded_stat(tmp_path):
    """A stat that cannot be converted is unverifiable, not a match.

    `int()` on a hand-edited or corrupted `mtime_ns`/`size_bytes` raises, and an
    exception escaping here would turn "I cannot check it" into a crash instead
    of the refusal the caller needs.
    """
    _setup(tmp_path)
    identity = _identity(tmp_path)
    files = [
        {**entry, "mtime_ns": "not-a-number"}
        for entry in identity["data"]["files"]
    ]
    malformed = {
        **identity,
        "data": {**identity["data"], "files": files, "fingerprint": fingerprint_of(files)},
    }

    reason = data_staleness_reason(malformed)

    assert reason is not None
    assert "unreadable" in reason


@pytest.mark.parametrize(
    "identity",
    [
        None,
        {},
        {"version": 0, "data": {"files": []}},
        {"version": GRID_IDENTITY_VERSION, "data": None},
        {"version": GRID_IDENTITY_VERSION, "data": {"files": [{"path": ""}]}},
        {"version": GRID_IDENTITY_VERSION, "data": {"files": "not-a-list"}},
    ],
)
def test_data_staleness_reason_refuses_every_unusable_identity(identity):
    assert data_staleness_reason(identity) is not None


# ─── #431: the rule set is part of the identity ─────────────────────────────

#: A rule-free cell whose every input is a fixed string (unreadable strategy,
#: empty data store) — so the identity is a pure function of the request and
#: its hashes can be pinned across releases. These are the values ``main``
#: produced BEFORE ``rules`` joined the identity: persisted rule-free
#: artifacts must keep matching, so they change only with ACCOUNTING_VERSION
#: (last: 5, #884) or STATS_CONVENTION_VERSION (#596), which refuse older
#: artifacts on purpose.
_PINNED_RULE_FREE_REQUEST = {
    "engine": "native",
    "strategy": "/nonexistent/tp431/demo.py",
    "symbol": "EURUSD",
    "timeframe": "1h",
    "start": "2024-01-01",
    "end": "2024-02-01",
    "capital": 10_000.0,
    "risk_pct": 0.01,
    "params": {"fast": 10},
    "data_dir": "/nonexistent/tp431/data",
}
_PINNED_RULE_FREE_CONFIG_FINGERPRINT = (
    "48f28c222aed3fb366a281f7d72d0a13b16bd5ae27bc1f46c18c06996a48d9fa"
)
_PINNED_RULE_FREE_FINGERPRINT = (
    "5b2a8c9c1cc2466411a8df63c9ef48bf78040505e38c88cf1df59397b32a0fb7"
)


@pytest.mark.parametrize("rules", [None, {}, {"broker_volume": None}])
def test_a_rule_free_identity_is_byte_identical_to_the_pre_rules_one(rules):
    """Existing persisted fingerprints must keep matching (#431)."""
    from runner.engines.rules import BacktestRuleSet

    for spelling in (rules, None if rules is None else BacktestRuleSet.model_validate(rules)):
        identity = cell_identity(**_PINNED_RULE_FREE_REQUEST, rules=spelling)
        assert "rules" not in identity["config"]
        assert identity["config_fingerprint"] == _PINNED_RULE_FREE_CONFIG_FINGERPRINT
        assert identity["fingerprint"] == _PINNED_RULE_FREE_FINGERPRINT


@pytest.mark.parametrize(
    "rules",
    [
        {"broker_volume": {"mode": "refuse"}},
        {"broker_volume": {"mode": "round_up"}},
        {"loss_breaker": {}},
        {"broker_volume": {}, "loss_breaker": {"flatten_on_trip": True}},
    ],
)
def test_a_ruled_cell_never_shares_the_rule_free_fingerprint(tmp_path, rules):
    """Else ``--resume`` silently reuses a result computed under other rules."""
    _setup(tmp_path)
    rule_free = _identity(tmp_path)
    ruled = _identity(tmp_path, rules=rules)

    assert ruled["fingerprint"] != rule_free["fingerprint"]
    matched, reason = identity_matches(rule_free, ruled)
    assert not matched
    assert reason == "config changed: rules"
    matched, reason = identity_matches(ruled, rule_free)
    assert not matched
    assert reason == "config changed: rules"


def test_different_rule_parameters_are_different_identities(tmp_path):
    _setup(tmp_path)
    daily_5 = _identity(tmp_path, rules={"loss_breaker": {"daily_loss_fraction": 0.05}})
    daily_3 = _identity(tmp_path, rules={"loss_breaker": {"daily_loss_fraction": 0.03}})
    assert daily_5["fingerprint"] != daily_3["fingerprint"]


def test_equivalent_rule_spellings_share_one_identity(tmp_path):
    """Defaults are resolved before hashing: the same rules are the same cell."""
    from runner.engines.rules import BacktestRuleSet

    _setup(tmp_path)
    terse = _identity(tmp_path, rules={"broker_volume": {}})
    explicit = _identity(
        tmp_path, rules={"broker_volume": {"mode": "refuse", "min_volume": None}}
    )
    model = _identity(
        tmp_path, rules=BacktestRuleSet.model_validate({"broker_volume": {}})
    )
    assert terse["fingerprint"] == explicit["fingerprint"] == model["fingerprint"]
    matched, _ = identity_matches(terse, explicit)
    assert matched


def test_an_unknown_rule_is_refused_not_hashed(tmp_path):
    _setup(tmp_path)
    with pytest.raises(ValueError, match="broker_volum"):
        _identity(tmp_path, rules={"broker_volum": {}})


# ─── #848: the repository modules a strategy imports are part of the identity ─

_IMPORTS_KEY = "imported_modules_sha256"
_UNRESOLVED_KEY = "imported_modules_unresolved"


def _import_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> Path:
    """A throwaway repository: ``lib848.helper`` imports ``lib848.deep``."""
    repo = tmp_path / "repo"
    package = repo / "lib848"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "helper.py").write_text("from lib848.deep import LIMIT\n", encoding="utf-8")
    (package / "deep.py").write_text("LIMIT = 1\n", encoding="utf-8")
    strategy = repo / "strategies" / "demo" / "demo.py"
    strategy.parent.mkdir(parents=True)
    (repo / "strategies" / "__init__.py").write_text("", encoding="utf-8")
    strategy.write_text(source, encoding="utf-8")
    monkeypatch.setattr(loaded_code, "REPOSITORY_ROOT", repo)
    return strategy


@pytest.mark.parametrize("module", ["helper.py", "deep.py"])
def test_a_changed_imported_module_changes_the_identity(tmp_path, monkeypatch, module):
    """Else ``--resume`` reports the numbers of the old shared helper as current."""
    _setup(tmp_path)
    strategy = _import_repo(tmp_path, monkeypatch, "from lib848 import helper\n")
    before = _identity(tmp_path, strategy=str(strategy))
    assert identity_matches(before, _identity(tmp_path, strategy=str(strategy))) == (True, "")

    changed = tmp_path / "repo" / "lib848" / module
    changed.write_text(changed.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")
    after = _identity(tmp_path, strategy=str(strategy))

    assert after["fingerprint"] != before["fingerprint"]
    matched, reason = identity_matches(before, after)
    assert not matched
    assert reason == f"config changed: {_IMPORTS_KEY} (lib848/{module})"


def test_an_artifact_without_the_imports_of_its_strategy_is_refused(tmp_path, monkeypatch):
    """Artifacts of importing strategies from before #848 are recomputed once."""
    _setup(tmp_path)
    strategy = _import_repo(tmp_path, monkeypatch, "from lib848 import helper\n")
    current = _identity(tmp_path, strategy=str(strategy))
    config = {key: value for key, value in current["config"].items() if key != _IMPORTS_KEY}

    matched, reason = identity_matches({**current, "config": config}, current)

    assert not matched
    assert _IMPORTS_KEY in reason


def test_the_imported_modules_do_not_depend_on_the_checkout(tmp_path, monkeypatch):
    source = "from lib848 import helper\n"
    recorded = []
    for checkout in ("a", "b"):
        strategy = _import_repo(tmp_path / checkout, monkeypatch, source)
        identity = _identity(tmp_path, strategy=str(strategy))
        # Through JSON, as an artifact stores it.
        recorded.append(json.dumps(identity["config"][_IMPORTS_KEY]))

    assert recorded[0] == recorded[1]
    assert list(json.loads(recorded[0])) == [
        "lib848/__init__.py",
        "lib848/deep.py",
        "lib848/helper.py",
    ]


#: Written by ``main`` before #848 for this import-free source. Like the pinned
#: values above, they change only with ACCOUNTING_VERSION or
#: STATS_CONVENTION_VERSION.
_PINNED_IMPORT_FREE_SOURCE = "import math\n\nSTRATEGY_META = {'name': 'demo'}\n"
_PINNED_IMPORT_FREE_CONFIG_FINGERPRINT = (
    "3545a9a1c3a8105b784f15552345e8b359b921e5e6776ab2bbc5e5b20fff3707"
)
_PINNED_IMPORT_FREE_FINGERPRINT = "fce7674b23292d1dc30f3a26aaaaf1ede1e45c9999f786443a77440434924ffe"


def test_a_strategy_without_repository_imports_keeps_its_identity(tmp_path, monkeypatch):
    """Its artifacts stay valid: not even ``strategies/__init__.py`` joins them.

    A strategy is loaded by path, so its parent packages are not executed.
    """
    strategy = _import_repo(tmp_path, monkeypatch, _PINNED_IMPORT_FREE_SOURCE)

    identity = cell_identity(**{**_PINNED_RULE_FREE_REQUEST, "strategy": strategy})

    assert identity["config_fingerprint"] == _PINNED_IMPORT_FREE_CONFIG_FINGERPRINT
    assert identity["fingerprint"] == _PINNED_IMPORT_FREE_FINGERPRINT
    assert _IMPORTS_KEY not in identity["config"]


@pytest.mark.parametrize(
    ("source", "named"),
    [
        ("from ...... import nothing\n", "above the repository root"),
        ("from lib848 import broken\n", "broken.py"),
        ("import sibling\n", "sibling"),
    ],
)
def test_unresolvable_imports_are_never_unchanged(tmp_path, monkeypatch, source, named):
    """Two unknown closures compare equal, but unknown is not unchanged."""
    _setup(tmp_path)
    strategy = _import_repo(tmp_path, monkeypatch, source)
    (tmp_path / "repo" / "lib848" / "broken.py").write_text("def (\n", encoding="utf-8")
    (strategy.parent / "sibling.py").write_text("X = 1\n", encoding="utf-8")

    identity = _identity(tmp_path, strategy=str(strategy))
    matched, reason = identity_matches(identity, identity)

    assert not matched
    assert "imports" in reason
    assert named in reason


def test_identical_files_in_two_folders_differ_when_their_location_decides(
    tmp_path, monkeypatch
):
    """``from . import helper`` names another file in each folder."""
    _setup(tmp_path)
    first = _import_repo(tmp_path, monkeypatch, "from . import helper\n")
    second = first.parent.parent / "other" / "demo.py"
    second.parent.mkdir()
    second.write_bytes(first.read_bytes())
    for strategy in (first, second):
        (strategy.parent / "helper.py").write_text("X = 1\n", encoding="utf-8")

    matched, reason = identity_matches(
        _identity(tmp_path, strategy=str(first)), _identity(tmp_path, strategy=str(second))
    )

    assert not matched
    assert _IMPORTS_KEY in reason

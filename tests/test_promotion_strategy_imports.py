"""A strategy promotion binds the repository modules the strategy imports (#790).

Every promotion here is recorded through the CLI, the only way one is recorded in
production, and judged by the one enforcement function.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from runner import promotion_enforcement
from runner.approval_gate import load_strategy_module
from runner.promotion_cli import record_promotion
from runner.promotion_enforcement import enforce_promotion_gate, strategy_target
from runner.promotion_gate import StrategyNotPromotedError, ledger_path_for
from shared import loaded_code
from tests.test_promotion_gate import (
    STRATEGY_NAME,
    STRATEGY_SOURCE,
    _cli_args,
    bots_root,  # noqa: F401 - fixture
    promote_ramjet_bot,
    ramjet_deployment,
    strategy_deployment,
)

PACKAGE = "lib790"
IMPORTING_SOURCE = f"from {PACKAGE} import helper\n" + STRATEGY_SOURCE


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A throwaway repository: ``alpha`` imports ``helper``, which imports ``deep``."""
    package = tmp_path / PACKAGE
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "helper.py").write_text(f"from {PACKAGE}.deep import LIMIT\n", encoding="utf-8")
    (package / "deep.py").write_text("LIMIT = 1\n", encoding="utf-8")
    strategies = tmp_path / "strategies"
    (strategies / STRATEGY_NAME).mkdir(parents=True)
    (strategies / STRATEGY_NAME / f"{STRATEGY_NAME}.py").write_text(
        IMPORTING_SOURCE, encoding="utf-8"
    )
    monkeypatch.setattr(promotion_enforcement, "DEFAULT_STRATEGIES_DIR", strategies)
    monkeypatch.setattr(promotion_enforcement, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setattr(loaded_code, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    loaded_code.install()
    yield tmp_path
    for name in [n for n in sys.modules if n.split(".")[0] == PACKAGE]:
        del sys.modules[name]


def _strategy_path(repo: Path) -> Path:
    return repo / "strategies" / STRATEGY_NAME / f"{STRATEGY_NAME}.py"


def _promote(repo: Path) -> dict:
    return record_promotion(_cli_args(repo))["record"]


def _gate(real_money: bool = True) -> None:
    enforce_promotion_gate(strategy_deployment(), real_money=real_money)


@pytest.mark.parametrize(
    "module", [f"{PACKAGE}/__init__.py", f"{PACKAGE}/helper.py", f"{PACKAGE}/deep.py"]
)
def test_a_changed_imported_module_is_refused_on_real_money_only(
    repo: Path, module: str
) -> None:
    _promote(repo)
    _gate()
    with (repo / module).open("a", encoding="utf-8") as handle:
        handle.write("CHANGED = True\n")

    with pytest.raises(StrategyNotPromotedError) as refusal:
        _gate()
    assert f"{module} (changed)" in str(refusal.value)
    assert "record the promotion again" in str(refusal.value)
    _gate(real_money=False)


def test_recording_again_binds_the_changed_module(repo: Path) -> None:
    _promote(repo)
    (repo / PACKAGE / "deep.py").write_text("LIMIT = 2\n", encoding="utf-8")
    record = _promote(repo)

    assert set(record["imported_modules_sha256"]) == {
        f"{PACKAGE}/__init__.py",
        f"{PACKAGE}/deep.py",
        f"{PACKAGE}/helper.py",
    }
    assert "imported_modules_sha256" not in record["parameters"]
    _gate()


def test_a_newly_imported_and_a_dropped_module_are_named(repo: Path) -> None:
    _promote(repo)
    (repo / PACKAGE / "extra.py").write_text("X = 1\n", encoding="utf-8")
    (repo / PACKAGE / "helper.py").write_text(f"from {PACKAGE} import extra\n", encoding="utf-8")

    with pytest.raises(StrategyNotPromotedError) as refusal:
        _gate()
    assert f"{PACKAGE}/extra.py (newly imported)" in str(refusal.value)
    assert f"{PACKAGE}/deep.py (no longer imported)" in str(refusal.value)


@pytest.mark.parametrize("recorded", ["absent", None, [], "off"])
def test_a_record_without_a_usable_import_map_is_refused(repo: Path, recorded) -> None:
    """Promotions recorded before #790 have no import map: fail closed."""
    _promote(repo)
    ledger = ledger_path_for(_strategy_path(repo))
    data = json.loads(ledger.read_text(encoding="utf-8"))
    if recorded == "absent":
        data["promotions"][0].pop("imported_modules_sha256", None)
    else:
        data["promotions"][0]["imported_modules_sha256"] = recorded
    ledger.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(StrategyNotPromotedError) as refusal:
        _gate()
    assert "does not bind the modules the strategy imports" in str(refusal.value)
    assert "record the promotion again" in str(refusal.value)
    _gate(real_money=False)


def test_a_parameter_named_like_the_import_map_cannot_stand_in_for_it(repo: Path) -> None:
    """Strategy parameters are free names; the binding lives beside them."""
    spoof = {"imported_modules_sha256": {}}
    _strategy_path(repo).write_text(
        f"from {PACKAGE} import helper\n"
        + STRATEGY_SOURCE.replace("{'fast': 10, 'slow': 30, 'mode': 'trend'}", repr(spoof)),
        encoding="utf-8",
    )
    args = _cli_args(repo)
    result = Path(args.optimization_result)
    payload = json.loads(result.read_text(encoding="utf-8"))
    payload["effective_best_parameters"] = spoof
    result.write_text(json.dumps(payload), encoding="utf-8")
    record_promotion(args)
    _gate()
    (repo / PACKAGE / "deep.py").write_text("LIMIT = 2\n", encoding="utf-8")

    with pytest.raises(StrategyNotPromotedError, match=r"deep\.py"):
        _gate()


@pytest.mark.parametrize("module", ["helper.py", "deep.py"])
def test_an_old_imported_module_still_running_is_refused(repo: Path, module: str) -> None:
    """Re-recorded but not restarted: the process still runs the old module."""
    _promote(repo)
    load_strategy_module(_strategy_path(repo), repo / "strategies")
    _gate()
    with (repo / PACKAGE / module).open("a", encoding="utf-8") as handle:
        handle.write("CHANGED = True\n")
    _promote(repo)

    with pytest.raises(StrategyNotPromotedError, match=f"{module}.*restart the daemon"):
        _gate()


@pytest.mark.parametrize(
    "statement",
    [
        "from ...... import anything",
        # Runs only if the strategy puts its own folder on sys.path, and would
        # then trade a file no promotion binds.
        "import sibling",
        "from sibling import VALUE",
    ],
)
def test_an_import_that_cannot_be_bound_is_refused(repo: Path, statement: str) -> None:
    _strategy_path(repo).with_name("sibling.py").write_text("VALUE = 1\n", encoding="utf-8")
    _strategy_path(repo).write_text(statement + "\n" + STRATEGY_SOURCE, encoding="utf-8")

    refusal = r"cannot be bound|above the repository root"
    with pytest.raises(StrategyNotPromotedError, match=refusal):
        _gate()
    _gate(real_money=False)
    # The internal runner finds the file without judging its imports.
    assert strategy_target(STRATEGY_NAME).path == _strategy_path(repo)


@pytest.mark.parametrize(
    ("module", "statement"),
    [
        ("sibling/__init__.py", "import sibling"),
        # A package without an ``__init__.py`` and with its code further down.
        ("sibling/inner/rules.py", "from sibling.inner import rules"),
    ],
)
def test_a_package_beside_the_strategy_imported_by_its_bare_name_is_refused(
    repo: Path, module: str, statement: str
) -> None:
    path = _strategy_path(repo).parent / module
    path.parent.mkdir(parents=True)
    path.write_text("VALUE = 1\n", encoding="utf-8")
    _strategy_path(repo).write_text(statement + "\n" + STRATEGY_SOURCE, encoding="utf-8")

    with pytest.raises(StrategyNotPromotedError, match=r"'sibling'.*cannot be bound"):
        _gate()


def test_a_helper_beside_the_strategy_imported_by_its_full_name_is_bound(repo: Path) -> None:
    helper = _strategy_path(repo).with_name("sibling.py")
    helper.write_text("VALUE = 1\n", encoding="utf-8")
    _strategy_path(repo).write_text(
        f"from strategies.{STRATEGY_NAME} import sibling\n" + STRATEGY_SOURCE, encoding="utf-8"
    )
    _promote(repo)
    _gate()
    helper.write_text("VALUE = 2\n", encoding="utf-8")

    with pytest.raises(StrategyNotPromotedError, match=r"sibling\.py"):
        _gate()


@pytest.mark.usefixtures("bots_root")
def test_signal_bot_records_keep_their_format() -> None:
    """Signal bots bind their imports inside the parameters, as before."""
    target = promote_ramjet_bot()

    record = json.loads(ledger_path_for(target.path).read_text(encoding="utf-8"))
    assert "imported_modules_sha256" not in record["promotions"][0]
    enforce_promotion_gate(ramjet_deployment(), real_money=True)


@pytest.mark.parametrize("importer", ["strategy", "helper"])
def test_a_reloaded_strategy_file_does_not_hide_its_old_import(
    repo: Path, importer: str
) -> None:
    """Loading a strategy by path does not replace the module others imported (#836)."""
    strategies = repo / "strategies"
    other = strategies / "other836" / "other836.py"
    other.parent.mkdir()
    other.write_text("LIMIT = 1\n", encoding="utf-8")
    target = _strategy_path(repo) if importer == "strategy" else repo / PACKAGE / "deep.py"
    source = target.read_text(encoding="utf-8")
    # The real ``strategies`` package is already imported by the test process.
    link = repo / PACKAGE / "strategies836"
    link.symlink_to(strategies, target_is_directory=True)
    target.write_text(
        f"from {PACKAGE}.strategies836.other836.other836 import LIMIT\n" + source,
        encoding="utf-8",
    )
    _promote(repo)
    load_strategy_module(_strategy_path(repo), strategies)
    load_strategy_module(other, strategies)
    _gate()
    other.write_text("LIMIT = 2\n", encoding="utf-8")
    _promote(repo)
    load_strategy_module(other, strategies)

    with pytest.raises(StrategyNotPromotedError, match=r"other836\.py.*restart the daemon"):
        _gate()


@pytest.mark.parametrize(
    "exported", ['__all__ = ["listed"]', '__all__ = ["list" + "ed"]'], ids=["literal", "built"]
)
@pytest.mark.parametrize("submodule", ["listed.py", "listed/__init__.py"])
def test_a_submodule_loaded_only_through_a_star_import_is_bound(
    repo: Path, exported: str, submodule: str
) -> None:
    """``import *`` loads the submodules that ``__all__`` names (#836)."""
    (repo / PACKAGE / "__init__.py").write_text(exported + "\n", encoding="utf-8")
    listed = repo / PACKAGE / submodule
    listed.parent.mkdir(exist_ok=True)
    listed.write_text("LIMIT = 1\n", encoding="utf-8")
    _strategy_path(repo).write_text(
        f"from {PACKAGE} import *\n" + STRATEGY_SOURCE, encoding="utf-8"
    )
    _promote(repo)
    _gate()
    listed.write_text("LIMIT = 2\n", encoding="utf-8")

    with pytest.raises(StrategyNotPromotedError, match=rf"{PACKAGE}/{submodule} \(changed\)"):
        _gate()


def test_a_star_import_without_all_binds_only_the_package(repo: Path) -> None:
    _strategy_path(repo).write_text(
        f"from {PACKAGE} import *\n" + STRATEGY_SOURCE, encoding="utf-8"
    )

    assert set(_promote(repo)["imported_modules_sha256"]) == {f"{PACKAGE}/__init__.py"}

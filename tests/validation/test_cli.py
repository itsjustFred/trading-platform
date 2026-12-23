"""Tests for validation.cli."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from shared.models import Trade, TradeExit
from tests.conftest import sandboxed_env
from validation import cli as validation_cli
from validation.reference import ValidationReference


def _make_sample_trade(
    trade_id: int = 1,
    entry_time: str = "2024-01-01T10:00:00Z",
    pnl: float = 50.0,
    direction: str = "LONG",
) -> Trade:
    return Trade(
        id=trade_id,
        symbol="EURUSD",
        direction=direction,
        entry_time=entry_time,
        entry_price=1.1000,
        quantity=1000.0,
        exits=[TradeExit(time="2024-01-01T11:00:00Z", price=1.1050, quantity=1000.0)],
        pnl=pnl,
        stop_loss=1.0000,
        take_profit=1.2000,
    )


def _make_reference(**overrides: Any) -> ValidationReference:
    defaults = {
        "strategy_name": "test_strategy",
        "source_framework": "mt5_html",
        "symbol": "EURUSD",
        "timeframe": "1h",
        "settings": {"period": 14},
        "trades": [_make_sample_trade()],
        "stats": {"total_trades": 1, "win_rate": 100.0},
        "raw_metadata": {"sheet": "Report"},
        "equity_curve": [
            {"time": "2024-01-01T00:00:00Z", "equity": 100_000.0},
            {"time": "2024-01-01T01:00:00Z", "equity": 100_050.0},
        ],
    }
    defaults.update(overrides)
    return ValidationReference(**defaults)


def _invoke_cli_subprocess(args: list[str]) -> subprocess.CompletedProcess:
    cmd = [sys.executable, "-m", "validation.cli", *args]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parents[2],
        env=sandboxed_env(),
    )


def _invoke_cli(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    """Run validation.cli.main in-process; return (exit_code, stdout)."""
    rc = validation_cli.main(list(args))
    captured = capsys.readouterr()
    return rc, captured.out


@pytest.fixture
def tmp_reference_json(tmp_path: Path) -> Path:
    ref = _make_reference()
    path = tmp_path / "reference.json"
    path.write_text(ref.model_dump_json(indent=2), encoding="utf-8")
    return path


@pytest.fixture
def tmp_platform_json(tmp_path: Path) -> Path:
    ref = _make_reference()
    path = tmp_path / "platform.json"
    path.write_text(ref.model_dump_json(indent=2), encoding="utf-8")
    return path


class TestCliHelp:
    def test_cli_help(self):
        # One subprocess smoke test: exercises the real `python -m
        # validation.cli` entrypoint end to end.
        result = _invoke_cli_subprocess(["--help"])
        assert result.returncode == 0
        assert "usage:" in result.stdout.lower()
        assert "--reference" in result.stdout
        assert "--platform" in result.stdout
        assert "quantconnect" in result.stdout
        assert "mt5_html" in result.stdout


class TestCliAutoImporterFallback:
    def test_auto_fallback_forwards_timeframe(self, tmp_path: Path, monkeypatch) -> None:
        source = tmp_path / "result.json"
        source.write_text("{}", encoding="utf-8")
        seen: dict[str, Any] = {}

        class _Importer:
            def load(self, path: Path, **kwargs: Any) -> ValidationReference:
                seen["path"] = path
                seen.update(kwargs)
                return _make_reference()

        monkeypatch.setattr(validation_cli, "QuantConnectResultImporter", _Importer)

        result = validation_cli._load_validation_reference(source, "auto", timeframe="5m")

        assert result.timeframe == "1h"
        assert seen["path"] == source
        assert seen["timeframe"] == "5m"

    def test_auto_fallback_reports_both_parse_errors(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        source = tmp_path / "result.json"
        source.write_text("{}", encoding="utf-8")
        fallback_error = ValueError("fallback exploded")

        class _Importer:
            def load(self, path: Path, **kwargs: Any) -> ValidationReference:
                raise fallback_error

        monkeypatch.setattr(validation_cli, "QuantConnectResultImporter", _Importer)

        with pytest.raises(ValueError) as exc_info:
            validation_cli._load_validation_reference(source, "auto", timeframe="5m")

        message = str(exc_info.value)
        assert "canonical ValidationReference" in message
        assert "fallback exploded" in message
        assert exc_info.value.__cause__ is fallback_error

    def test_cli_capital_resolver_uses_settings_before_metadata(self) -> None:
        reference = _make_reference(
            settings={"initial_capital": 12_345},
            raw_metadata={"parsed_meta": {"initial_capital": 67_890}},
        )

        assert validation_cli.resolve_initial_capital(reference) == pytest.approx(12_345.0)


class TestCliSelfReferenceRefusal:
    """#318 pre-mortem: a ``native`` ``--reference`` is the platform's own
    engine used as its own oracle — the comparison matches by construction.
    It is refused unless ``--allow-self-reference`` opts in."""

    def _native_pair(self, tmp_path: Path) -> tuple[Path, Path]:
        reference = _make_reference(source_framework="native")
        platform = _make_reference(source_framework="native")
        ref_path = tmp_path / "reference_native.json"
        platform_path = tmp_path / "platform_native.json"
        ref_path.write_text(reference.model_dump_json(indent=2), encoding="utf-8")
        platform_path.write_text(platform.model_dump_json(indent=2), encoding="utf-8")
        return ref_path, platform_path

    def test_native_reference_is_refused(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
    ):
        ref_path, platform_path = self._native_pair(tmp_path)

        with caplog.at_level(logging.ERROR):
            rc, _ = _invoke_cli([
                "--reference", str(ref_path),
                "--platform", str(platform_path),
                "--format", "json",
            ], capsys)

        assert rc == 2
        assert "allow-self-reference" in caplog.text

    def test_native_reference_runs_with_opt_in(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        ref_path, platform_path = self._native_pair(tmp_path)

        rc, out = _invoke_cli([
            "--reference", str(ref_path),
            "--platform", str(platform_path),
            "--format", "json",
            "--allow-self-reference",
        ], capsys)

        # The guard must not fire: a report is produced (rc 0/1 is the
        # comparison verdict, 2 is the argument/load-error exit).
        assert rc in (0, 1)
        assert json.loads(out)["strategy_name"] == "test_strategy"

    def test_native_readiness_golden_is_refused(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
    ):
        """#318 pre-mortem: ``--readiness-golden`` deserializes its own
        ``ValidationReference`` inside ``run_regression`` — the ``--reference``
        gate alone would let a native artifact be its own regression oracle."""
        ref_path, platform_path = self._native_pair(tmp_path)
        # A non-native reference keeps the --reference gate out of the way so
        # only the golden check can fire.
        ref_path.write_text(
            _make_reference(source_framework="mt5_html").model_dump_json(indent=2),
            encoding="utf-8",
        )

        with caplog.at_level(logging.ERROR):
            rc, _ = _invoke_cli([
                "--reference", str(ref_path),
                "--platform", str(platform_path),
                "--readiness-golden", str(platform_path),
                "--format", "json",
            ], capsys)

        assert rc == 2
        assert "allow-self-reference" in caplog.text
        assert "golden" in caplog.text.lower()

    def test_native_readiness_golden_runs_with_opt_in(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        ref_path, platform_path = self._native_pair(tmp_path)
        ref_path.write_text(
            _make_reference(source_framework="mt5_html").model_dump_json(indent=2),
            encoding="utf-8",
        )

        rc, _ = _invoke_cli([
            "--reference", str(ref_path),
            "--platform", str(platform_path),
            "--readiness-golden", str(platform_path),
            "--format", "json",
            "--allow-self-reference",
        ], capsys)

        assert rc in (0, 1)


class TestCliJsonOutput:
    def test_cli_json_output(
        self,
        tmp_reference_json: Path,
        tmp_platform_json: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        rc, out = _invoke_cli([
            "--reference", str(tmp_reference_json),
            "--platform", str(tmp_platform_json),
            "--readiness-golden", str(tmp_reference_json),
            "--format", "json",
        ], capsys)
        assert rc == 0
        data = json.loads(out)
        assert data["strategy_name"] == "test_strategy"
        assert data["passed"] is True
        assert data["trade_passed"] is True
        assert data["stat_passed"] is True


class TestCliMarkdownOutput:
    def test_cli_markdown_output(
        self,
        tmp_reference_json: Path,
        tmp_platform_json: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        rc, out = _invoke_cli([
            "--reference", str(tmp_reference_json),
            "--platform", str(tmp_platform_json),
            "--readiness-golden", str(tmp_reference_json),
            "--format", "markdown",
        ], capsys)
        assert rc == 0
        assert "# Validation Report: test_strategy" in out
        assert (
            "Overall Passed**:** Yes" in out
            or "Overall Passed**: Yes" in out
        )


class TestCliMissingTradeExitCode1:
    def test_cli_missing_trade_exit_code_1(
        self,
        tmp_reference_json: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        platform = _make_reference(trades=[], allow_empty=True)
        platform_path = tmp_path / "platform_empty.json"
        platform_path.write_text(platform.model_dump_json(indent=2), encoding="utf-8")

        rc, out = _invoke_cli([
            "--reference", str(tmp_reference_json),
            "--platform", str(platform_path),
            "--format", "json",
        ], capsys)
        assert rc == 1
        data = json.loads(out)
        assert data["passed"] is False
        assert data["trade_summary"]["missing"] == 1


class TestCliOutputToFile:
    def test_cli_output_to_file(
        self,
        tmp_reference_json: Path,
        tmp_platform_json: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        out_path = tmp_path / "report.json"
        rc, _ = _invoke_cli([
            "--reference", str(tmp_reference_json),
            "--platform", str(tmp_platform_json),
            "--readiness-golden", str(tmp_reference_json),
            "--format", "json",
            "--output", str(out_path),
        ], capsys)
        assert rc == 0
        assert out_path.exists()
        data = json.loads(out_path.read_text(encoding="utf-8"))
        assert data["passed"] is True


class TestCliAutoImporterHTML:
    def test_cli_auto_importer_html(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        ref_path = tmp_path / "report.htm"
        ref_path.write_text(_MINIMAL_MT5_HTML, encoding="utf-8")

        # Use the same file as both reference and platform
        rc, out = _invoke_cli([
            "--reference", str(ref_path),
            "--platform", str(ref_path),
            "--format", "json",
            "--importer", "auto",
        ], capsys)
        assert rc == 1
        data = json.loads(out)
        assert data["strategy_name"] == "TestStrategy"
        assert data["passed"] is False
        assert data["equity_evidence_status"] == "missing"
        assert data["readiness"] is not None


_MINIMAL_MT5_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"></head><body>
<table>
<tr><th>Expertenprogramm:</th><td>TestStrategy</td></tr>
<tr><td>Symbol:</td><td>EURUSD</td></tr>
<tr><td>Periode:</td><td>H1 (2024.01.01 - 2024.01.31)</td></tr>
<tr><td>Ersteinlage:</td><td>10000</td></tr>
<tr><td>Hebel:</td><td>1:100</td></tr>
</table>
<table>
<tr><th>Auftrag</th><th>Zeit</th><th>Symbol</th><th>Typ</th><th>Richtung</th>
<th>Volumen</th><th>Preis</th><th>S / L</th><th>T / P</th><th>Kommentar</th></tr>
<tr><td>1</td><td>2024.01.01 10:00:00</td><td>EURUSD</td><td>buy</td><td>in</td>
<td>0.1</td><td>1.10000</td><td>1.0900</td><td>1.1200</td><td>entry</td></tr>
<tr><td>2</td><td>2024.01.01 11:00:00</td><td>EURUSD</td><td>sell</td><td>out</td>
<td>0.1</td><td>1.10500</td><td></td><td></td><td>tp 1</td></tr>
</table>
<table>
<tr><th>Zeit</th><th>Trade</th><th>Symbol</th><th>Typ</th><th>Richtung</th>
<th>Volumen</th><th>Preis</th><th>Auftrag</th><th>Kommission</th>
<th>Swap</th><th>Gewinn</th><th>Kommentar</th></tr>
<tr><td>2024.01.01 10:00:00</td><td>1</td><td>EURUSD</td><td>buy</td><td>in</td>
<td>0.1</td><td>1.10000</td><td>1</td><td>0</td><td>0</td><td></td><td>entry</td></tr>
<tr><td>2024.01.01 11:00:00</td><td>1</td><td>EURUSD</td><td>sell</td><td>out</td>
<td>0.1</td><td>1.10500</td><td>2</td><td>0</td><td>0</td><td>50.00</td><td>tp 1</td></tr>
</table>
</body></html>
"""


class TestCliMt5TimezoneOptions:
    def test_load_forwards_source_timezone_to_html_importer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "report.htm"
        calls: list[dict[str, Any]] = []

        class _Importer:
            def load(self, path: Path, **kwargs: Any) -> ValidationReference:
                calls.append({"path": path, **kwargs})
                return _make_reference()

        monkeypatch.setattr(validation_cli, "MT5HTMLImporter", _Importer)

        validation_cli._load_validation_reference(
            source,
            "mt5_html",
            source_timezone="Europe/Athens",
        )

        assert calls == [
            {
                "path": source,
                "source_timezone": "Europe/Athens",
                "broker_clock": None,
            }
        ]

    def test_cli_forwards_broker_clock_to_html_importer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        reference_path = tmp_path / "reference.htm"
        platform_path = tmp_path / "platform.htm"
        calls: list[dict[str, Any]] = []

        class _Importer:
            def load(self, path: Path, **kwargs: Any) -> ValidationReference:
                calls.append({"path": path, **kwargs})
                return _make_reference()

        monkeypatch.setattr(validation_cli, "MT5HTMLImporter", _Importer)

        rc, _ = _invoke_cli([
            "--reference", str(reference_path),
            "--platform", str(platform_path),
            "--importer", "mt5_html",
            "--broker-clock", "dukascopy_mt5_index",
            "--format", "json",
        ], capsys)

        assert rc == 1  # no readiness golden: fail-closed readiness check
        assert calls == [
            {
                "path": reference_path,
                "source_timezone": None,
                "broker_clock": "dukascopy_mt5_index",
            },
            {
                "path": platform_path,
                "source_timezone": None,
                "broker_clock": "dukascopy_mt5_index",
            },
        ]

    def test_source_timezone_and_broker_clock_are_mutually_exclusive(self) -> None:
        parser = validation_cli._build_argument_parser()
        with pytest.raises(SystemExit):
            parser.parse_args([
                "--reference", "reference.json",
                "--platform", "platform.json",
                "--source-timezone", "Europe/Athens",
                "--broker-clock", "dukascopy_mt5_index",
            ])


class TestCliExitCode0OnPerfectMatch:
    def test_cli_exit_code_0_on_perfect_match(
        self,
        tmp_reference_json: Path,
        tmp_platform_json: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        rc, _ = _invoke_cli([
            "--reference", str(tmp_reference_json),
            "--platform", str(tmp_platform_json),
            "--readiness-golden", str(tmp_reference_json),
            "--format", "json",
        ], capsys)
        assert rc == 0

    def test_cli_runs_readiness_without_golden_and_fails_closed(
        self,
        tmp_reference_json: Path,
        tmp_platform_json: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc, out = _invoke_cli([
            "--reference", str(tmp_reference_json),
            "--platform", str(tmp_platform_json),
            "--format", "json",
        ], capsys)

        assert rc == 1
        data = json.loads(out)
        assert data["readiness"] is not None
        assert data["readiness"]["level"] == "NOT_READY"
        assert data["readiness"]["passed"] is False

    def test_cli_runs_readiness_when_golden_is_supplied(
        self,
        tmp_reference_json: Path,
        tmp_platform_json: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        golden_path = tmp_path / "golden.json"
        golden_path.write_text(tmp_reference_json.read_text(encoding="utf-8"), encoding="utf-8")
        rc, out = _invoke_cli([
            "--reference", str(tmp_reference_json),
            "--platform", str(tmp_platform_json),
            "--readiness-golden", str(golden_path),
            "--format", "json",
        ], capsys)
        assert rc == 0
        data = json.loads(out)
        assert data["readiness"]["level"] == "READY"
        assert data["readiness"]["passed"] is True


class TestCliTimeToleranceArgument:
    def test_cli_time_tolerance_argument(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        ref = _make_reference(
            trades=[_make_sample_trade(entry_time="2024-01-01T10:00:00Z")]
        )
        platform = _make_reference(
            trades=[_make_sample_trade(entry_time="2024-01-01T10:00:05Z")]
        )
        ref_path = tmp_path / "ref.json"
        platform_path = tmp_path / "platform.json"
        ref_path.write_text(ref.model_dump_json(indent=2), encoding="utf-8")
        platform_path.write_text(platform.model_dump_json(indent=2), encoding="utf-8")

        # Without tolerance, times differ by 5s -> mismatch
        rc_no_tol, _ = _invoke_cli([
            "--reference", str(ref_path),
            "--platform", str(platform_path),
            "--format", "json",
            "--time-tolerance", "0",
        ], capsys)
        assert rc_no_tol == 1

        # With 10s tolerance, should match
        rc_with_tol, out = _invoke_cli([
            "--reference", str(ref_path),
            "--platform", str(platform_path),
            "--readiness-golden", str(ref_path),
            "--format", "json",
            "--time-tolerance", "10",
        ], capsys)
        assert rc_with_tol == 0
        data = json.loads(out)
        assert data["passed"] is True


class TestCliInvalidReferencePathExitCode2:
    def test_cli_invalid_reference_path_exit_code_2(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
    ):
        bad_ref = tmp_path / "nonexistent.json"
        platform = _make_reference()
        platform_path = tmp_path / "platform.json"
        platform_path.write_text(platform.model_dump_json(indent=2), encoding="utf-8")

        with caplog.at_level(logging.ERROR, logger="validation.cli"):
            rc, _ = _invoke_cli([
                "--reference", str(bad_ref),
                "--platform", str(platform_path),
                "--format", "json",
            ], capsys)
        assert rc == 2
        message = " ".join(record.getMessage() for record in caplog.records)
        assert (
            "not found" in message.lower()
            or "failed to load reference" in message.lower()
            or "no such file or directory" in message.lower()
        )


class TestCliStatsToleranceArgument:
    def test_cli_stats_tolerance_argument(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        ref_trade = _make_sample_trade()
        ref_trade.exits[0].pnl = 100.0
        ref = _make_reference(trades=[ref_trade])
        plat_trade = _make_sample_trade()
        plat_trade.exits[0].pnl = 200.0
        platform = _make_reference(trades=[plat_trade])

        ref_path = tmp_path / "ref.json"
        platform_path = tmp_path / "platform.json"
        ref_path.write_text(ref.model_dump_json(indent=2), encoding="utf-8")
        platform_path.write_text(platform.model_dump_json(indent=2), encoding="utf-8")

        # With strict stats tolerance (0.001), different PnL should fail
        rc_strict, out_strict = _invoke_cli([
            "--reference", str(ref_path),
            "--platform", str(platform_path),
            "--format", "json",
            "--stats-tolerance", "0.001",
            "--pnl-absolute-tolerance", "0.01",
        ], capsys)
        assert rc_strict == 1
        data_strict = json.loads(out_strict)
        assert data_strict["stat_passed"] is False

        # With both tolerances loosened, should pass. The stat gate requires
        # every computed tolerance to hold (DV-B35), so the absolute band is
        # widened here as well; loosening only the relative band must not be
        # enough on its own.
        rc_loose, out_loose = _invoke_cli([
            "--reference", str(ref_path),
            "--platform", str(platform_path),
            "--readiness-golden", str(ref_path),
            "--format", "json",
            "--stats-tolerance", "1.0",
            "--pnl-absolute-tolerance", "1000.0",
        ], capsys)
        assert rc_loose == 0
        data_loose = json.loads(out_loose)
        assert data_loose["stat_passed"] is True

    def test_loose_relative_tolerance_alone_does_not_pass(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        """DV-B35: the abs tolerance must not be bypassed by a loose rel band."""
        ref_trade = _make_sample_trade()
        ref_trade.exits[0].pnl = 100.0
        ref = _make_reference(trades=[ref_trade])
        plat_trade = _make_sample_trade()
        plat_trade.exits[0].pnl = 200.0
        platform = _make_reference(trades=[plat_trade])

        ref_path = tmp_path / "ref.json"
        platform_path = tmp_path / "platform.json"
        ref_path.write_text(ref.model_dump_json(indent=2), encoding="utf-8")
        platform_path.write_text(platform.model_dump_json(indent=2), encoding="utf-8")

        rc, out = _invoke_cli([
            "--reference", str(ref_path),
            "--platform", str(platform_path),
            "--format", "json",
            "--stats-tolerance", "1.0",
            "--pnl-absolute-tolerance", "0.01",
        ], capsys)
        assert rc == 1
        data = json.loads(out)
        assert data["stat_passed"] is False


class TestCliXlsxRejected:
    @pytest.mark.parametrize("suffix", [".xlsx", ".xls"])
    @pytest.mark.parametrize("importer_name", ["auto", "mt5_html"])
    def test_xlsx_input_fails_with_html_message(
        self,
        tmp_path: Path,
        suffix: str,
        importer_name: str,
    ) -> None:
        report_path = tmp_path / f"report{suffix}"
        report_path.write_bytes(b"PK\x03\x04")

        with pytest.raises(
            ValueError,
            match="XLSX reports are not parsed",
        ):
            validation_cli._load_validation_reference(report_path, importer_name)


class TestCliStdinStdoutBehavior:
    def test_cli_default_output_is_stdout(
        self,
        tmp_reference_json: Path,
        tmp_platform_json: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        rc, out = _invoke_cli([
            "--reference", str(tmp_reference_json),
            "--platform", str(tmp_platform_json),
            "--readiness-golden", str(tmp_reference_json),
        ], capsys)
        assert rc == 0
        # Default format is markdown, so verify markdown output on stdout
        assert "# Validation Report" in out


class TestCliNegativeToleranceRejected:
    """Mutation survivor: a negative tolerance is meaningless and must be
    refused with exit code 2 before any comparison runs."""

    @pytest.mark.parametrize(
        "flag",
        [
            "--time-tolerance",
            "--price-tolerance",
            "--volume-tolerance",
            "--pnl-absolute-tolerance",
            "--stats-tolerance",
        ],
    )
    def test_negative_tolerance_exits_2(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
    ):
        rc, _ = _invoke_cli(
            [
                "--reference", str(tmp_path / "ref.json"),
                "--platform", str(tmp_path / "plat.json"),
                flag, "-1",
            ],
            capsys,
        )
        assert rc == 2


class TestNegativeToleranceRejected:
    def test_negative_price_tolerance_returns_2(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        """A negative tolerance is meaningless and would invert every
        comparison; the CLI must reject it (mutation survivor)."""
        ref = _make_reference(
            trades=[_make_sample_trade(entry_time="2024-01-01T10:00:00Z")]
        )
        platform = _make_reference(
            trades=[_make_sample_trade(entry_time="2024-01-01T10:00:00Z")]
        )
        ref_path = tmp_path / "ref.json"
        platform_path = tmp_path / "platform.json"
        ref_path.write_text(ref.model_dump_json(indent=2), encoding="utf-8")
        platform_path.write_text(
            platform.model_dump_json(indent=2), encoding="utf-8"
        )

        rc, _ = _invoke_cli(
            [
                "--reference", str(ref_path),
                "--platform", str(platform_path),
                "--price-tolerance=-0.001",
            ],
            capsys,
        )
        assert rc == 2

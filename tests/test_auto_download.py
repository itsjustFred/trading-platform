from data_tools.auto_download import _auto_download_source, _build_requirements


def test_index_cfd_aliases_use_dukascopy_source():
    assert _auto_download_source("SP500", "1m") == "dukascopy"
    assert _auto_download_source("NAS100", "15m") == "dukascopy"
    assert _auto_download_source("US100", "15m") == "dukascopy"


def test_us_stock_intraday_still_uses_intraday_stock_plan():
    assert _auto_download_source("AAPL", "1h") == "huggingface"


def test_build_requirements_canonicalizes_dukascopy_aliases():
    requirements = _build_requirements(
        symbols=["US100", "EURUSD"],
        timeframe="1h",
        start="2024-01-01",
        end="2024-01-31",
        modeling_resolution="main_timeframe",
    )
    by_symbol = {requirement.symbol for requirement in requirements}
    # The pipeline stores US100 under its canonical name NAS100; coverage
    # checks and downloads must target that dataset (#488).
    assert by_symbol == {"NAS100", "EURUSD"}

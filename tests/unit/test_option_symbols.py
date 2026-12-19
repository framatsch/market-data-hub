from app.utils.option_symbols import (
    normalized_option_symbol,
    occ_option_root,
    option_root,
)


def test_occ_root_padded_and_compact() -> None:
    assert occ_option_root("SPXW  270115C07215000") == "SPXW"
    assert occ_option_root("O:SPXW270115P07215000") == "SPXW"
    assert occ_option_root("O:2SPY270219C00600000") == "2SPY"
    assert occ_option_root("O:SPX   270115C07215000") == "SPX"
    assert occ_option_root("AAPL  240405C00185000") == "AAPL"
    assert occ_option_root("123456270115C00100000") is None
    assert occ_option_root("not an option") is None
    assert occ_option_root(None) is None


def test_explicit_option_root_precedes_occ() -> None:
    assert option_root(" spxw ", "SPX   270115C07215000") == "SPXW"
    assert option_root("", "SPX   270115C07215000") == "SPX"
    assert normalized_option_symbol(" spxw  270115c07215000 ") == "SPXW 270115C07215000"

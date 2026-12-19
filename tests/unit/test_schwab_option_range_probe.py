from scripts.diagnostics.probe_schwab_option_ranges import expiration_summary


def test_expiration_summary_whitelists_hints_without_credentials() -> None:
    raw = {"expirationList": [
        {"expirationDate": "2027-01-15", "expirationType": "S",
         "optionRoots": "SPX, SPXW", "standard": True,
         "secret": "do not serialize", "symbol": "account-specific"},
        {"expirationDate": "2027-02-01", "expirationType": "W", "optionRoots": "SPXW"},
        {"expirationDate": "2027-03-19", "expirationType": "M", "optionRoots": "SPX"},
    ]}
    summary = expiration_summary(raw, "2027-01-01", "2027-02-15")
    assert summary == [
        {"expirationDate": "2027-01-15", "expirationType": "S",
         "optionRoots": "SPX, SPXW", "standard": True},
        {"expirationDate": "2027-02-01", "expirationType": "W", "optionRoots": "SPXW"},
    ]

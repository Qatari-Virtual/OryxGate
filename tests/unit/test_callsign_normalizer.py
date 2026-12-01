"""Unit tests for callsign normalization and tokenization (TASK-4.2)."""

import pytest

from app.services.callsign_normalizer import clean_callsign_tokens


class TestCleanCallsignTokens:
    """Tests for clean_callsign_tokens()."""

    def test_spec_example_qr_historic(self) -> None:
        assert clean_callsign_tokens("QR 843 HISTORIC") == {"QR843", "QTR843"}

    def test_spec_example_registration(self) -> None:
        assert clean_callsign_tokens("A7-BCB") == {"A7BCB"}

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("QR843", {"QR843", "QTR843"}),
            ("QTR843", {"QR843", "QTR843"}),
            ("qr 843", {"QR843", "QTR843"}),
            ("qtr-843", {"QR843", "QTR843"}),
            ("BA 117", {"BA117", "BAW117"}),
            ("BAW117", {"BA117", "BAW117"}),
            ("EK 1", {"EK1", "UAE1"}),
            ("UAE1", {"EK1", "UAE1"}),
            ("EY 45", {"EY45", "ETD45"}),
            ("ETD45", {"EY45", "ETD45"}),
            ("LH 400", {"LH400", "DLH400"}),
            ("DLH400", {"LH400", "DLH400"}),
            ("AF 006", {"AF006", "AFR006"}),
            ("AFR006", {"AF006", "AFR006"}),
        ],
    )
    def test_bidirectional_iata_icao_expansion(self, raw: str, expected: set[str]) -> None:
        assert clean_callsign_tokens(raw) == expected

    @pytest.mark.parametrize(
        "suffix",
        [
            "HISTORIC",
            "CARGO",
            "CHARTER",
            "VIP",
            "FERRY",
            "TRAINING",
            "TEST",
            "OPERATED",
            "BY",
        ],
    )
    def test_strips_all_documented_suffixes(self, suffix: str) -> None:
        assert clean_callsign_tokens(f"QTR 101 {suffix}") == {"QTR101", "QR101"}
        assert clean_callsign_tokens(f"A7-APA-{suffix}") == {"A7APA"}

    def test_strips_multiple_chained_suffixes(self) -> None:
        assert clean_callsign_tokens("QR 843 OPERATED BY CARGO") == {"QR843", "QTR843"}

    def test_unknown_airline_code_returns_normalized_only(self) -> None:
        assert clean_callsign_tokens("UAL 123") == {"UAL123"}
        assert clean_callsign_tokens("AA 100") == {"AA100"}

    def test_suffix_word_with_digits_not_stripped(self) -> None:
        """Tokens like VIP1 should not have VIP stripped mid-word."""
        assert clean_callsign_tokens("VIP1") == {"VIP1"}

    @pytest.mark.parametrize("raw", [None, "", "   ", "---", "HISTORIC", "CARGO VIP"])
    def test_empty_or_suffix_only_inputs_return_empty_set(self, raw: str | None) -> None:
        assert clean_callsign_tokens(raw) == set()

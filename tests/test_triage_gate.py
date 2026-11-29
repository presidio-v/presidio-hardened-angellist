"""Tests for the triage decision gate (issue #69, part 5)."""

from __future__ import annotations

import copy
import datetime as dt
import json

import pytest

from presidio_angellist.cli import main
from presidio_angellist.digest.csvload import Position
from presidio_angellist.digest.gate import GateConfigError, parse_gate_config
from presidio_angellist.models import Deal
from presidio_angellist.pipeline import triage_deal
from presidio_angellist.triage.gate import build_triage_gate, evaluate, gate_lines

BASE = {
    "label": "Test gate",
    "limits": {"per_lead_per_year_usd": 10000, "standard_ticket_usd": 2500},
    "stage": {
        "allowed": ["pre-seed", "seed"],
        "max_round_size_usd": {"pre-seed": 4e6, "seed": 1e7},
    },
    "valuation": {
        "cap_yes_max_usd": 12_000_000,
        "cap_no_above_usd": 20_000_000,
        "fees_yes_max_pct": 3,
        "fees_no_above_pct": 8,
        "standard_carry_max_pct": 20,
    },
    "sectors": {
        "on_thesis": ["security_software"],
        "avoid": ["crypto"],
        "keywords": {"security_software": ["cybersecurity"], "crypto": ["blockchain", "web3"]},
    },
    "urgency_patterns": [r"\blast\s+call\b", r"\$\s?\d+\s?k\s+left\b"],
    "lead_aliases": {"Jane Lead": "Lead Fund"},
    "lead_groups": {"Lead Fund group": ["Lead Fund", "Lead Fund Two"]},
}
YEAR = 2026


def _gate(cfg: dict | None = None, positions: list[Position] | None = None):
    return build_triage_gate(parse_gate_config(cfg or BASE), positions)


def _deal(**kw) -> Deal:
    base = {"company": "Acme", "raw_text": "Acme builds tools.", "subject": "Acme seed"}
    base.update(kw)
    return Deal(**base)


def _pos(lead: str, invested: float, year: int = YEAR) -> Position:
    return Position(
        name="Past Co",
        invest_date=dt.date(year, 3, 1),
        invested=invested,
        unrealized=None,
        realized=0.0,
        lead=lead,
    )


class TestHardChecks:
    def test_avoid_list_sector_caps_at_pass_gate(self) -> None:
        deal = _deal(raw_text="Acme is a web3 wallet on a blockchain.")
        result = triage_deal(deal, gate=_gate())
        assert result.scorecard.tier == "Pass (gate)"
        assert result.scorecard.gate["sector"][0] == "no"

    def test_cap_above_ceiling_caps_at_pass_gate(self) -> None:
        deal = _deal(valuation_cap=25_000_000, cap_basis="post")
        result = triage_deal(deal, gate=_gate())
        assert result.scorecard.tier == "Pass (gate)"
        assert "cap:" in (result.scorecard.gate_fail or "")

    def test_pre_money_counts_as_pre_plus_round(self) -> None:
        deal = _deal(valuation_cap=16_000_000, cap_basis="pre", round_size=5_000_000)
        checks, fail = evaluate(deal, _gate(), year=YEAR)
        assert checks["cap"][0] == "no"
        assert "~$21M post" in checks["cap"][1]
        assert fail is not None

    def test_cap_without_basis_is_open_not_no(self) -> None:
        # Extracted caps are noisy; only a stated pre/post figure can fail the gate.
        checks, fail = evaluate(_deal(valuation_cap=2.3e9), _gate(), year=YEAR)
        assert checks["cap"][0] == "open"
        assert fail is None

    def test_fee_ceiling(self) -> None:
        text = "Acme seed. SPV setup fee of $250 and a 2% annual management fee."
        checks, fail = evaluate(_deal(raw_text=text), _gate(), year=YEAR)
        assert checks["fees"][0] == "no"  # 250/2500 = 10% + 2% = 12% > 8%
        assert fail is not None and "fees:" in fail

    def test_fees_between_norm_and_ceiling_are_open(self) -> None:
        text = "Acme seed. Setup cost: $125."  # 5% of a $2,500 ticket
        checks, _ = evaluate(_deal(raw_text=text), _gate(), year=YEAR)
        assert checks["fees"][0] == "open"

    def test_carry_above_standard(self) -> None:
        checks, _ = evaluate(_deal(raw_text="Acme. 25% carry."), _gate(), year=YEAR)
        assert checks["fees"][0] == "no"

    def test_on_thesis_passes_sector(self) -> None:
        checks, fail = evaluate(_deal(raw_text="Acme does cybersecurity."), _gate(), year=YEAR)
        assert checks["sector"][0] == "yes"
        assert fail is None

    def test_sector_keyword_deep_in_mail_is_ignored(self) -> None:
        text = (
            "Acme does cybersecurity.\n" + "x " * 700 + "\nOur fund also backed a blockchain co."
        )
        checks, _ = evaluate(_deal(raw_text=text), _gate(), year=YEAR)
        assert checks["sector"][0] == "yes"

    def test_no_keywords_means_open(self) -> None:
        cfg = copy.deepcopy(BASE)
        del cfg["sectors"]["keywords"]
        checks, _ = evaluate(_deal(), _gate(cfg), year=YEAR)
        assert checks["sector"][0] == "open"


class TestSoftChecks:
    def test_per_lead_limit_uses_aliases_and_groups(self) -> None:
        positions = [
            _pos("Lead Fund", 5000),
            _pos("Lead Fund Two", 4000),
            _pos("Lead Fund", 9e3, 2025),
        ]
        gate = _gate(positions=positions)
        checks, fail = evaluate(_deal(lead="Jane Lead"), gate, year=YEAR)
        assert checks["lead"][0] == "no"
        assert "$9,000 with Lead Fund group in 2026" in checks["lead"][1]
        assert fail is None  # per-lead is shown, but it does not cap the tier

    def test_per_lead_without_portfolio_is_open(self) -> None:
        checks, _ = evaluate(_deal(lead="Jane Lead"), _gate(), year=YEAR)
        assert checks["lead"][0] == "open"

    def test_urgency_patterns(self) -> None:
        deal = _deal(subject="Last Call - $8K left in Acme")
        checks, fail = evaluate(deal, _gate(), year=YEAR)
        assert checks["urgency"][0] == "no"
        assert '"Last Call"' in checks["urgency"][1]
        assert fail is None

    def test_gate_lines_mark_hard_checks(self) -> None:
        deal = _deal(valuation_cap=25_000_000, cap_basis="post")
        lines = gate_lines(triage_deal(deal, gate=_gate()).scorecard)
        assert any(line.startswith("✗ cap") and line.endswith("(hard)") for line in lines)


class TestConfig:
    @pytest.mark.parametrize(
        ("path", "value"),
        [
            (("sectors", "keywords"), {"crypto": "web3"}),
            (("urgency_patterns",), ["("]),
            (("lead_groups",), {"g": "not a list"}),
            (("valuation", "fees_no_above_pct"), -1),
        ],
    )
    def test_bad_triage_keys_fail_closed(self, path, value) -> None:
        cfg = copy.deepcopy(BASE)
        target = cfg
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        with pytest.raises(GateConfigError):
            _gate(cfg)


class TestCli:
    def test_gate_portfolio_requires_gate(self, tmp_path, capsys) -> None:
        eml = tmp_path / "d.eml"
        eml.write_text("Subject: Acme\n\nAcme is a company.")
        assert main([str(eml), "--gate-portfolio", str(tmp_path / "x.csv")]) == 2
        assert "--gate-portfolio requires --gate" in capsys.readouterr().err

    def test_gate_flag_end_to_end(self, tmp_path, capsys) -> None:
        cfg = tmp_path / "gate.json"
        cfg.write_text(json.dumps(BASE))
        eml = tmp_path / "d.eml"
        eml.write_text(
            "Subject: Chainco seed\n\nChainco is a web3 wallet. Seed, $25M post-money cap."
        )
        assert main([str(eml), "--gate", str(cfg), "--no-llm"]) == 0
        out = capsys.readouterr().out
        assert "Pass (gate)" in out
        assert "Gate:" in out

    def test_bad_gate_file_exits_2(self, tmp_path, capsys) -> None:
        cfg = tmp_path / "gate.json"
        cfg.write_text("{}")
        eml = tmp_path / "d.eml"
        eml.write_text("Subject: Acme\n\nAcme is a company.")
        assert main([str(eml), "--gate", str(cfg)]) == 2
        assert "angeltriage: gate:" in capsys.readouterr().err

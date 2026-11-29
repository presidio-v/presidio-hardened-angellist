"""
Decision gate for live triage: check a new deal against the operator's gate config.

The gate config is the same JSON the digest's retro-check reads (see
``contrib/digest/gate-config.example.json``), validated by
:func:`presidio_angellist.digest.gate.parse_gate_config`. Triage reads a few more
optional keys from it:

  sectors.keywords        bucket -> words that place a deal in that bucket
  valuation.fees_yes_max_pct / fees_no_above_pct / standard_carry_max_pct
  urgency_patterns        regexes for pressure copy ("last call", "$8K left")
  lead_aliases            person -> lead name ("Jane Doe" -> "Example Syndicate")
  lead_groups             group label -> leads that count as one lead

Checks are deterministic and only use what the invite states:

  sector    avoid-list keyword without an on-thesis keyword        (hard no)
  cap       post-money cap above the ceiling; a pre-money cap counts as
            pre + round                                             (hard no)
  fees      setup cost + management fee as a share of the standard
            ticket above the ceiling, or carry above the standard   (hard no)
  lead      the per-lead limit for the calendar year, when a portfolio
            CSV is given (lead groups and aliases applied)
  urgency   pressure copy matched by ``urgency_patterns``

A fact the invite does not state is ``open`` (check the deal page), never a
silent ``yes``. A hard ``no`` caps the recommendation at "Pass (gate)" whatever
the rubric score; ``lead`` and ``urgency`` verdicts are shown but do not cap it.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from presidio_angellist.digest.gate import GateConfig, GateConfigError, load_gate_config
from presidio_angellist.intake.email import parse_money

if TYPE_CHECKING:
    from pathlib import Path

    from presidio_angellist.digest.csvload import Position
    from presidio_angellist.models import Deal, Scorecard

__all__ = ["HARD_CHECKS", "TriageGate", "evaluate", "gate_lines", "load_triage_gate"]

YES, OPEN, NO = "yes", "open", "no"
CHECKS = ("sector", "cap", "fees", "lead", "urgency")
HARD_CHECKS = ("sector", "cap", "fees")

_MONEY = r"\$\s*([\d][\d,]*(?:\.\d+)?)\s*([kKmM])?"
_MGMT_FEE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*%\s*(?:annual\s+|yearly\s+|per[\s-]year\s+)?management\s+fee", re.I
)
_SETUP_RE = re.compile(
    rf"(?:{_MONEY}\s*(?:one[\s-]time\s+)?(?:setup|set-up|spv|admin(?:istrative)?|deal)\s+"
    rf"(?:fee|cost)s?)|(?:(?:setup|set-up|spv|admin(?:istrative)?)\s+(?:fee|cost)s?"
    rf"\s*(?:of|:|is|are)?\s*{_MONEY})",
    re.I,
)
_SETUP_PCT_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*%\s*(?:one[\s-]time\s+)?(?:setup|set-up|spv|admin(?:istrative)?)\s+"
    r"(?:fee|cost)",
    re.I,
)
_CARRY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*carry\b", re.I)


@dataclass
class TriageGate:
    """A validated gate config plus the optional triage-only keys."""

    config: GateConfig
    keywords: dict[str, list[str]] = field(default_factory=dict)
    fees_yes_max_pct: float | None = None
    fees_no_above_pct: float | None = None
    carry_max_pct: float | None = None
    urgency: list[re.Pattern[str]] = field(default_factory=list)
    lead_aliases: dict[str, str] = field(default_factory=dict)
    lead_groups: dict[str, list[str]] = field(default_factory=dict)
    positions: list[Position] = field(default_factory=list, repr=False)
    has_portfolio: bool = False

    @property
    def label(self) -> str:
        return self.config.label

    def canonical_lead(self, name: str | None) -> str | None:
        if not name:
            return None
        key = _norm(name)
        for person, lead in self.lead_aliases.items():
            if _norm(person) == key:
                return lead
        return name.strip()

    def group_of(self, lead: str) -> tuple[str, set[str]]:
        key = _norm(lead)
        for label, members in self.lead_groups.items():
            if any(_norm(m) == key for m in members):
                return label, {_norm(m) for m in members}
        return lead, {key}


def _norm(name: str) -> str:
    return " ".join(name.casefold().split())


def _number_or_none(section: dict[str, Any], key: str) -> float | None:
    v = section.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
        raise GateConfigError(f"gate config field '{key}' must be a number >= 0")
    return float(v)


def build_triage_gate(config: GateConfig, positions: list[Position] | None = None) -> TriageGate:
    """Read the triage-only keys from a validated gate config. Fails closed on bad types."""
    raw = config.raw
    sectors = raw.get("sectors") or {}
    keywords_raw = sectors.get("keywords", {}) if isinstance(sectors, dict) else {}
    if not isinstance(keywords_raw, dict) or not all(
        isinstance(v, list) and all(isinstance(w, str) for w in v) for v in keywords_raw.values()
    ):
        raise GateConfigError(
            "gate config field 'sectors.keywords' must map buckets to word lists"
        )
    valuation = raw.get("valuation") or {}
    patterns = raw.get("urgency_patterns", [])
    if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
        raise GateConfigError("gate config field 'urgency_patterns' must be a list of regexes")
    try:
        urgency = [re.compile(p, re.IGNORECASE) for p in patterns]
    except re.error as exc:
        raise GateConfigError(f"gate config 'urgency_patterns' has a bad regex: {exc}") from exc
    aliases = raw.get("lead_aliases", {})
    if not isinstance(aliases, dict) or not all(isinstance(v, str) for v in aliases.values()):
        raise GateConfigError("gate config field 'lead_aliases' must map names to names")
    groups = raw.get("lead_groups", {})
    if not isinstance(groups, dict) or not all(
        isinstance(v, list) and all(isinstance(m, str) for m in v) for v in groups.values()
    ):
        raise GateConfigError("gate config field 'lead_groups' must map labels to name lists")
    return TriageGate(
        config=config,
        keywords={k: list(v) for k, v in keywords_raw.items()},
        fees_yes_max_pct=_number_or_none(valuation, "fees_yes_max_pct"),
        fees_no_above_pct=_number_or_none(valuation, "fees_no_above_pct"),
        carry_max_pct=_number_or_none(valuation, "standard_carry_max_pct"),
        urgency=urgency,
        lead_aliases=dict(aliases),
        lead_groups={k: list(v) for k, v in groups.items()},
        positions=list(positions or []),
        has_portfolio=positions is not None,
    )


def load_triage_gate(path: str | Path, portfolio_csv: str | Path | None = None) -> TriageGate:
    """Load a gate config (and optionally an investments CSV for the per-lead limit)."""
    config = load_gate_config(path)
    positions = None
    if portfolio_csv is not None:
        from presidio_angellist.digest.csvload import load_positions

        positions = load_positions(portfolio_csv)
    return build_triage_gate(config, positions)


# --- checks -------------------------------------------------------------------


def _text(deal: Deal) -> str:
    return "\n".join(x for x in (deal.subject, deal.one_liner, deal.raw_text) if x)


def _bucket_hits(text: str, words: list[str]) -> list[str]:
    hits = []
    for w in words:
        if w and re.search(rf"(?<![\w-]){re.escape(w)}(?![\w-])", text, re.IGNORECASE):
            hits.append(w)
    return hits


# Invites mention other companies further down (the lead's portfolio, prior
# deals), so the sector is read from the pitch only: subject, one-liner and the
# top of the body.
_PITCH_CHARS = 1200


def _pitch(deal: Deal) -> str:
    body = deal.raw_text or ""
    if deal.subject and body.startswith(deal.subject):
        body = body[len(deal.subject) :]
    return "\n".join(x for x in (deal.subject, deal.one_liner, body[:_PITCH_CHARS]) if x)


def check_sector(deal: Deal, gate: TriageGate) -> tuple[str, str]:
    if not gate.keywords:
        return (OPEN, "no sectors.keywords in the gate config: classify by hand")
    text = _pitch(deal)
    cfg = gate.config
    avoid = {b: _bucket_hits(text, gate.keywords.get(b, [])) for b in cfg.avoid}
    avoid = {b: h for b, h in avoid.items() if h}
    on = {b: _bucket_hits(text, gate.keywords.get(b, [])) for b in cfg.on_thesis}
    on = {b: h for b, h in on.items() if h}
    if avoid and not on:
        bucket, hits = next(iter(avoid.items()))
        return (NO, f"avoid-list: {bucket} ({', '.join(hits[:3])})")
    if on and not avoid:
        bucket, hits = next(iter(on.items()))
        return (YES, f"{bucket} ({', '.join(hits[:3])})")
    if on and avoid:
        return (OPEN, f"both {next(iter(on))} and avoid-list {next(iter(avoid))}: check")
    return (OPEN, "sector not matched by any keyword: check")


def _m(v: float) -> str:
    return f"${v / 1e6:,.1f}M".replace(".0M", "M")


def check_cap(deal: Deal, gate: TriageGate) -> tuple[str, str]:
    cap = deal.valuation_cap
    cfg = gate.config
    if cap is None:
        return (OPEN, "cap/valuation not stated: check deal page")
    if deal.cap_basis is None:
        return (OPEN, f"{_m(cap)} with no pre/post basis stated: check deal page")
    if deal.cap_basis == "pre":
        if deal.round_size:
            post = cap + deal.round_size
            label = f"{_m(cap)} pre + {_m(deal.round_size)} round = ~{_m(post)} post"
        else:
            post = cap
            label = f"{_m(cap)} pre (round not stated, so post is higher)"
    else:
        post, label = cap, f"{_m(cap)} post"
    if post > cfg.cap_no_above:
        return (NO, f"{label} above the {_m(cfg.cap_no_above)} ceiling")
    if post > cfg.cap_yes_max:
        return (OPEN, f"{label} above the {_m(cfg.cap_yes_max)} norm")
    if deal.cap_basis == "pre" and not deal.round_size:
        return (OPEN, label)
    return (YES, label)


def _pct(m: re.Match[str] | None) -> float | None:
    return float(m.group(1)) if m else None


def check_fees(deal: Deal, gate: TriageGate) -> tuple[str, str]:
    text = _text(deal)
    carry = _pct(_CARRY_RE.search(text))
    if carry is not None and gate.carry_max_pct is not None and carry > gate.carry_max_pct:
        return (NO, f"carry {carry:g}% above the standard {gate.carry_max_pct:g}%")
    if gate.fees_no_above_pct is None and gate.fees_yes_max_pct is None:
        return (OPEN, "no fee ceiling in the gate config")
    ticket = gate.config.standard_ticket
    setup_pct = _pct(_SETUP_PCT_RE.search(text))
    if setup_pct is None:
        m = _SETUP_RE.search(text)
        if m and ticket:
            token, unit = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
            usd = parse_money(token, unit)
            setup_pct = usd / ticket * 100 if usd else None
    mgmt = _pct(_MGMT_FEE_RE.search(text))
    if setup_pct is None and mgmt is None:
        return (OPEN, "fees not stated: check deal page")
    # One year of management fee: the invite rarely states the term.
    total = (setup_pct or 0.0) + (mgmt or 0.0)
    basis = "setup cost" if mgmt is None else "setup cost + 1 year mgmt fee"
    if setup_pct is None:
        basis = "1 year mgmt fee; setup cost not stated"
    if gate.fees_no_above_pct is not None and total > gate.fees_no_above_pct:
        return (
            NO,
            f"fees ~{total:.1f}% of the ticket ({basis}), above {gate.fees_no_above_pct:g}%",
        )
    if gate.fees_yes_max_pct is not None and total > gate.fees_yes_max_pct:
        return (
            OPEN,
            f"fees ~{total:.1f}% of the ticket ({basis}), above {gate.fees_yes_max_pct:g}%",
        )
    if setup_pct is None:
        return (OPEN, f"fees ~{total:.1f}% ({basis})")
    return (YES, f"fees ~{total:.1f}% of the ticket ({basis})")


def check_lead(deal: Deal, gate: TriageGate, year: int) -> tuple[str, str]:
    lead = gate.canonical_lead(deal.lead)
    if not lead:
        return (OPEN, "lead not identified")
    if not gate.has_portfolio:
        return (OPEN, f"{lead}: no portfolio CSV given, per-lead limit not checked")
    label, members = gate.group_of(lead)
    used = 0.0
    for p in gate.positions:
        p_lead = gate.canonical_lead(p.lead) or ""
        if p.invest_date.year == year and _norm(p_lead) in members:
            used += p.invested
    cap = gate.config.per_lead_per_year
    ticket = gate.config.standard_ticket or 0.0
    if used + ticket > cap:
        return (NO, f"per-lead: ${used:,.0f} with {label} in {year} (max ${cap:,.0f})")
    return (YES, f"per-lead: ${used:,.0f} with {label} in {year} (max ${cap:,.0f})")


def check_urgency(deal: Deal, gate: TriageGate) -> tuple[str, str] | None:
    if not gate.urgency:
        return None
    text = _text(deal)
    hits: list[str] = []
    for pat in gate.urgency:
        for m in pat.finditer(text):
            h = " ".join(m.group(0).split())
            if h.casefold() not in {x.casefold() for x in hits}:
                hits.append(h)
    if hits:
        return (NO, "pressure copy: " + "; ".join(f'"{h}"' for h in hits[:4]))
    return (YES, "no pressure copy")


def evaluate(
    deal: Deal, gate: TriageGate, *, year: int | None = None
) -> tuple[dict[str, tuple[str, str]], str | None]:
    """Run the gate. Returns ``(checks, hard_fail)``; no hard no gives ``hard_fail=None``."""
    year = year or dt.date.today().year
    checks: dict[str, tuple[str, str]] = {
        "sector": check_sector(deal, gate),
        "cap": check_cap(deal, gate),
        "fees": check_fees(deal, gate),
        "lead": check_lead(deal, gate, year),
    }
    urgency = check_urgency(deal, gate)
    if urgency is not None:
        checks["urgency"] = urgency
    hard = [f"{c}: {checks[c][1]}" for c in HARD_CHECKS if checks[c][0] == NO]
    return checks, ("; ".join(hard) if hard else None)


_MARK = {YES: "✓", OPEN: "?", NO: "✗"}


def gate_lines(scorecard: Scorecard) -> list[str]:
    """One line per gate check, hard checks first, for the CLI and the notification."""
    out = []
    for name in CHECKS:
        if name in scorecard.gate:
            verdict, reason = scorecard.gate[name]
            hard = " (hard)" if name in HARD_CHECKS and verdict == NO else ""
            out.append(f"{_MARK.get(verdict, verdict)} {name:<8} {reason}{hard}")
    return out

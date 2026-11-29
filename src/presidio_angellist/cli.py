"""
``angeltriage`` — command-line deal-flow triage for forwarded syndicate emails.

Examples
--------
    angeltriage deal.eml                 # scorecard for one deal
    angeltriage deal.eml --memo          # + investment memo
    angeltriage deal.eml --json          # machine-readable output
    cat deal.txt | angeltriage -         # read from stdin
    angeltriage *.eml deals.csv          # batch (emails + CSV), ranked
    angeltriage deal.eml --save          # persist to the deal queue
    angeltriage --queue                  # show the ranked deal queue
    angeltriage --set-status 4 passed    # update a deal's workflow status
    angeltriage digest build ...         # quarterly portfolio digest (see digest/cli.py)

The deterministic path needs no API key. ``--memo`` and the extraction fallback
use Claude when ANTHROPIC_API_KEY is set (and the ``[llm]`` extra is installed).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from presidio_angellist import __version__
from presidio_angellist.config import WeightsConfigError, load_rubric_config, load_weights
from presidio_angellist.digest.gate import GateConfigError
from presidio_angellist.intake.imap import ImapError, imap_config_from_env
from presidio_angellist.llm import LLMClient
from presidio_angellist.pipeline import triage_csv, triage_email, triage_imap
from presidio_angellist.rubric_config import RubricConfig
from presidio_angellist.store import STATUSES, DealStore, DealStoreError, default_db_path
from presidio_angellist.triage.gate import TriageGate, gate_lines, load_triage_gate
from presidio_angellist.watch import PollResult, watch

if TYPE_CHECKING:
    from presidio_angellist.models import TriageResult


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="angeltriage",
        description="Triage forwarded AngelList/syndicate deal emails (pre-seed/seed).",
    )
    p.add_argument(
        "inputs",
        nargs="*",
        help="One or more .eml or .csv files, or '-' for stdin (treated as an email).",
    )
    p.add_argument("--json", action="store_true", help="Emit JSON instead of text.")
    p.add_argument("--memo", action="store_true", help="Generate an investment memo.")
    p.add_argument("--enrich", action="store_true", help="Fetch the company website for signal.")
    p.add_argument("--no-llm", action="store_true", help="Disable the LLM (deterministic only).")
    p.add_argument(
        "--weights",
        metavar="FILE",
        default=None,
        help="JSON file of rubric weight overrides (dimension -> non-negative number).",
    )
    p.add_argument(
        "--rubric",
        metavar="FILE",
        default=None,
        help="JSON file of full rubric config (weights, tier_thresholds, cap_ceilings, "
        "risk_penalty). Mutually exclusive with --weights.",
    )
    p.add_argument("--model", default=None, help="Override the Claude model id.")
    p.add_argument(
        "--gate",
        metavar="FILE",
        default=None,
        help="LP decision-gate config JSON (same file as the digest's gate_config). Adds "
        "gate verdicts; a hard no caps the tier at 'Pass (gate)'.",
    )
    p.add_argument(
        "--gate-portfolio",
        metavar="CSV",
        default=None,
        help="AngelList investments export, for the gate's per-lead limit (needs --gate).",
    )
    # IMAP intake (credentials via IMAP_* env vars, never the command line)
    p.add_argument(
        "--imap",
        action="store_true",
        help="Fetch deal emails over IMAP (creds via IMAP_HOST/IMAP_USER/IMAP_PASSWORD).",
    )
    p.add_argument(
        "--imap-folder", default=None, help="IMAP folder (default: $IMAP_FOLDER or INBOX)."
    )
    p.add_argument("--imap-all", action="store_true", help="Fetch ALL messages, not just UNSEEN.")
    p.add_argument("--imap-from", default=None, help="Only fetch messages FROM this address.")
    p.add_argument(
        "--imap-limit", type=int, default=None, help="Cap messages fetched (most recent)."
    )
    p.add_argument(
        "--watch",
        action="store_true",
        help="Poll IMAP on an interval and auto-triage new deals into the queue.",
    )
    p.add_argument(
        "--interval",
        type=float,
        default=300.0,
        help="Seconds between --watch polls (default 300).",
    )
    p.add_argument(
        "--max-cycles", type=int, default=0, help="Stop --watch after N polls (0 = until Ctrl-C)."
    )
    # Deal queue (persistence)
    p.add_argument("--save", action="store_true", help="Persist triaged deals to the queue.")
    p.add_argument(
        "--notify",
        action="store_true",
        help="Email each deal new to the store to ANGELTRIAGE_NOTIFY_TO (SMTP via "
        "ANGELTRIAGE_SMTP_*). In --watch mode, save is implicit; otherwise requires --save.",
    )
    p.add_argument(
        "--db",
        metavar="FILE",
        default=None,
        help="Deal-queue SQLite path (default: $ANGELTRIAGE_DB or ~/.angeltriage/deals.db).",
    )
    p.add_argument("--queue", action="store_true", help="Show the ranked deal queue and exit.")
    p.add_argument("--status", metavar="STATUS", default=None, help="Filter the queue by status.")
    p.add_argument("--tier", metavar="TIER", default=None, help="Filter the queue by tier.")
    p.add_argument(
        "--set-status",
        nargs=2,
        metavar=("ID", "STATUS"),
        default=None,
        help=f"Set a deal's status ({'/'.join(STATUSES)}) and exit.",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging.")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def _read_stdin() -> tuple[str, str]:
    return sys.stdin.read(), "stdin"


def main(argv: list[str] | None = None) -> int:
    raw = sys.argv[1:] if argv is None else argv
    if raw and raw[0] == "digest":
        from presidio_angellist.digest.cli import main as digest_main

        logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
        return digest_main(raw[1:])
    args = _build_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    if args.set_status is not None:
        return _run_set_status(args)
    if args.queue:
        return _run_queue(args)
    if args.watch:
        return _run_watch(args)
    if not args.inputs and not args.imap:
        print(
            "angeltriage: nothing to do — pass input files, --imap, --watch, --queue, "
            "or --set-status",
            file=sys.stderr,
        )
        return 2
    return _run_triage(args)


# ---------------------------------------------------------------------------
# Deal-queue modes
# ---------------------------------------------------------------------------


def _db_path(args: argparse.Namespace) -> Path:
    return Path(args.db) if args.db else default_db_path()


def _run_set_status(args: argparse.Namespace) -> int:
    raw_id, status = args.set_status
    try:
        deal_id = int(raw_id)
    except ValueError:
        print(f"angeltriage: deal id must be an integer, got '{raw_id}'", file=sys.stderr)
        return 2
    with DealStore(_db_path(args)) as store:
        try:
            saved = store.set_status(deal_id, status)
        except DealStoreError as exc:
            print(f"angeltriage: {exc}", file=sys.stderr)
            return 2
    print(f"#{saved.id} {saved.company}: status -> {saved.status}")
    return 0


def _run_queue(args: argparse.Namespace) -> int:
    with DealStore(_db_path(args)) as store:
        try:
            rows = store.list(status=args.status, tier=args.tier)
        except DealStoreError as exc:
            print(f"angeltriage: {exc}", file=sys.stderr)
            return 2
    if args.json:
        print(json.dumps([r.to_dict() for r in rows], indent=2))
    else:
        print(_render_queue(rows))
    return 0


def _render_queue(rows: list) -> str:  # list[SavedDeal]
    if not rows:
        return "(deal queue is empty)"
    out = [f"{'#':>3}  {'tier':<11}  {'score':>5}  {'status':<9}  {'seen':>4}  company"]
    for r in rows:
        out.append(
            f"{r.id:>3}  {r.tier:<11}  {r.composite:>5}  {r.status:<9}  "
            f"{r.times_seen:>4}  {r.company}"
        )
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Shared resolution helpers
# ---------------------------------------------------------------------------


def _resolve_config(args: argparse.Namespace) -> tuple[RubricConfig | None, int]:
    """Return (config, errcode). errcode 0 = ok; 2 = error already reported."""
    if args.weights and args.rubric:
        print("angeltriage: use either --weights or --rubric, not both", file=sys.stderr)
        return None, 2
    config: RubricConfig | None = None
    try:
        if args.rubric:
            config = load_rubric_config(args.rubric)
        elif args.weights:
            config = RubricConfig.default()
            config.weights = load_weights(args.weights)
    except WeightsConfigError as exc:
        print(f"angeltriage: {exc}", file=sys.stderr)
        return None, 2
    return config, 0


def _make_llm(args: argparse.Namespace) -> LLMClient | None:
    if args.no_llm:
        return None
    return LLMClient(model=args.model) if args.model else LLMClient()


def _imap_config(args: argparse.Namespace):  # noqa: ANN202 - returns ImapConfig
    return imap_config_from_env(
        folder=args.imap_folder,
        unseen=not args.imap_all,
        from_addr=args.imap_from,
        limit=args.imap_limit,
    )


# ---------------------------------------------------------------------------
# Triage mode
# ---------------------------------------------------------------------------


def _load_gate(args: argparse.Namespace) -> tuple[TriageGate | None, int]:
    """Return (gate, errcode). errcode 0 = ok; 2 = error already reported."""
    if args.gate_portfolio and not args.gate:
        print("angeltriage: --gate-portfolio requires --gate", file=sys.stderr)
        return None, 2
    if not args.gate:
        return None, 0
    try:
        return load_triage_gate(args.gate, args.gate_portfolio), 0
    except (GateConfigError, OSError, ValueError) as exc:
        print(f"angeltriage: gate: {exc}", file=sys.stderr)
        return None, 2


def _run_triage(args: argparse.Namespace) -> int:
    config, rc = _resolve_config(args)
    if rc:
        return rc
    gate, rc = _load_gate(args)
    if rc:
        return rc
    if args.notify and not args.save:
        print(
            "angeltriage: --notify requires --save (it emails deals new to the store)",
            file=sys.stderr,
        )
        return 2
    llm = _make_llm(args)

    results: list[TriageResult] = []
    for item in args.inputs:
        if item == "-":
            text, name = _read_stdin()
            results.append(
                triage_email(
                    text,
                    source_name=name,
                    enrich=args.enrich,
                    memo=args.memo,
                    llm=llm,
                    config=config,
                    gate=gate,
                )
            )
            continue

        source = Path(item)
        if not source.is_file():
            print(f"angeltriage: no such file: {item}", file=sys.stderr)
            return 2

        if source.suffix.lower() == ".csv":
            results.extend(
                triage_csv(
                    source, enrich=args.enrich, memo=args.memo, llm=llm, config=config, gate=gate
                )
            )
        else:
            results.append(
                triage_email(
                    source,
                    source_name=item,
                    enrich=args.enrich,
                    memo=args.memo,
                    llm=llm,
                    config=config,
                    gate=gate,
                )
            )

    if args.imap:
        rc = _fetch_imap_into(results, args, llm, config, gate)
        if rc != 0:
            return rc

    # Rank highest-scoring first when triaging a batch.
    results.sort(key=lambda r: r.scorecard.composite, reverse=True)

    save_note: str | None = None
    new_results: list[TriageResult] = []
    if args.save:
        save_note, new_results = _save_results(results, args)

    if args.json:
        payload = [r.to_dict() for r in results]
        print(json.dumps(payload[0] if len(payload) == 1 else payload, indent=2))
    else:
        print(_render(results))
        if save_note:
            print("\n" + save_note)

    if args.notify:
        return _send_notifications(new_results)
    return 0


def _fetch_imap_into(
    results: list[TriageResult],
    args: argparse.Namespace,
    llm: LLMClient | None,
    config: RubricConfig | None,
    gate: TriageGate | None = None,
) -> int:
    try:
        imap_cfg = _imap_config(args)
        results.extend(
            triage_imap(
                imap_cfg, enrich=args.enrich, memo=args.memo, llm=llm, config=config, gate=gate
            )
        )
    except ImapError as exc:
        print(f"angeltriage: {exc}", file=sys.stderr)
        return 2
    return 0


# ---------------------------------------------------------------------------
# Watch mode
# ---------------------------------------------------------------------------


def _run_watch(args: argparse.Namespace) -> int:
    config, rc = _resolve_config(args)
    if rc:
        return rc
    gate, rc = _load_gate(args)
    if rc:
        return rc
    llm = _make_llm(args)

    try:
        imap_cfg = _imap_config(args)
    except ImapError as exc:
        print(f"angeltriage: {exc}", file=sys.stderr)
        return 2

    db_path = _db_path(args)
    print(
        f"angeltriage: watching {imap_cfg.host} folder "
        f"'{imap_cfg.folder}' every {args.interval:g}s — saving to {db_path} (Ctrl-C to stop)",
        file=sys.stderr,
    )

    notify_failed = False

    def on_cycle(n: int, res: PollResult) -> None:
        nonlocal notify_failed
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts}] poll {n}: fetched {res.fetched}, new {res.new_saved}")
        for r in res.results:
            print(f"    + {r.deal.company}  [{r.scorecard.tier} · {r.scorecard.composite}]")
        for r in res.skipped:
            print(f"    - not a deal ({r.deal.not_a_deal}): {(r.deal.subject or '')[:80]}")
        for ref in res.failed:
            print(f"    ! triage failed, will retry next run: {ref}", file=sys.stderr)
        if args.notify and res.new_results and _send_notifications(res.new_results) != 0:
            notify_failed = True

    def on_error(exc: Exception) -> None:
        print(f"angeltriage: poll error (continuing): {exc}", file=sys.stderr)

    try:
        with DealStore(db_path) as store:
            total = watch(
                imap_cfg,
                store,
                interval=args.interval,
                max_cycles=args.max_cycles,
                llm=llm,
                config=config,
                enrich=args.enrich,
                memo=args.memo,
                persist_processed=True,
                gate=gate,
                on_cycle=on_cycle,
                on_error=on_error,
            )
    except ImapError as exc:
        print(f"angeltriage: imap error: {exc}", file=sys.stderr)
        return 2

    print(f"angeltriage: stopped after saving {total} new deal(s).", file=sys.stderr)
    return 2 if notify_failed else 0


def _save_results(
    results: list[TriageResult], args: argparse.Namespace
) -> tuple[str, list[TriageResult]]:
    db_path = _db_path(args)
    new_results: list[TriageResult] = []
    deals = [r for r in results if r.is_deal]
    with DealStore(db_path) as store:
        for r in deals:
            _, is_new = store.save(r)
            if is_new:
                new_results.append(r)
    new_count = len(new_results)
    updated = len(deals) - new_count
    note = f"Saved {len(deals)} deal(s) to {db_path} ({new_count} new, {updated} updated)."
    if len(deals) != len(results):
        note += f" Skipped {len(results) - len(deals)} message(s) that are not deal invites."
    return note, new_results


def _send_notifications(results: list[TriageResult]) -> int:
    """Email new deals. Returns 0 on success/none, 2 on failure (already reported)."""
    from presidio_angellist.notify import NotifyError, notify_config_from_env, send_notifications

    try:
        config = notify_config_from_env()
        sent = send_notifications(config, results)
    except NotifyError as exc:
        print(f"angeltriage: notify failed: {exc}", file=sys.stderr)
        return 2
    if sent:
        print(
            f"angeltriage: emailed {sent} new deal(s) to {', '.join(config.recipients)}.",
            file=sys.stderr,
        )
    return 0


def _render(results: list[TriageResult]) -> str:
    if not results:
        return "(no deals)"
    out: list[str] = []
    for i, r in enumerate(results):
        if i:
            out.append("\n" + "=" * 60 + "\n")
        out.append(_render_one(r))
    return "\n".join(out)


def _render_one(result: TriageResult) -> str:
    deal = result.deal
    sc = result.scorecard
    if not result.is_deal:
        return f"{deal.subject or deal.company}  [Not a deal: {deal.not_a_deal}]"
    lines = [
        f"{deal.company}  [{sc.tier} · {sc.composite}/100]",
    ]
    if sc.scope_note:
        lines.append(f"  ⚠ {sc.scope_note}")
    meta = []
    if deal.stage:
        meta.append(deal.stage)
    if deal.instrument:
        meta.append(deal.instrument)
    if deal.valuation_cap:
        meta.append(f"${deal.valuation_cap:,.0f} cap")
    if deal.lead:
        meta.append(f"lead: {deal.lead}")
    if meta:
        lines.append("  " + " · ".join(meta))
    if deal.one_liner:
        lines.append(f"  {deal.one_liner}")
    lines.append("")
    lines.append("  Scorecard:")
    for d in sc.dimensions:
        lines.append(f"    {d.name.title():<10} {d.score:>3}/5   {d.rationale}")
    if sc.risk_flags:
        lines.append("  Risk flags:")
        for flag in sc.risk_flags:
            lines.append(f"    ⚠ {flag}")
    if sc.gate:
        lines.append("  Gate:")
        lines.extend(f"    {line}" for line in gate_lines(sc))
    if deal.extraction_method == "llm":
        lines.append("  (fields extracted via LLM fallback)")
    if result.memo:
        lines.append("")
        lines.append(result.memo)
    return "\n".join(lines)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

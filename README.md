# presidio-hardened-angellist

[![CI](https://github.com/presidio-v/presidio-hardened-angellist/actions/workflows/ci.yml/badge.svg)](https://github.com/presidio-v/presidio-hardened-angellist/actions/workflows/ci.yml)
[![CodeQL](https://github.com/presidio-v/presidio-hardened-angellist/actions/workflows/codeql.yml/badge.svg)](https://github.com/presidio-v/presidio-hardened-angellist/actions/workflows/codeql.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/presidio-v/presidio-hardened-angellist/badge)](https://scorecard.dev/viewer/?uri=github.com/presidio-v/presidio-hardened-angellist)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/13877/badge)](https://www.bestpractices.dev/projects/13877)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

Presidio security-hardened **deal-flow triage & due-diligence toolkit** for
early-stage (pre-seed / seed) startups sourced via **AngelList syndicates**.

> **Why not an API client?** The legacy AngelList Startup/Funding Data API
> (`api.angel.co`) has been shut down — AngelList today is fund/SPV
> infrastructure, not an open data API. So this toolkit triages the deal flow you
> *actually receive* — forwarded syndicate deal emails — instead of calling a
> dead endpoint. The original Presidio hardening layer is retained and reused for
> every outbound enrichment call.

---

## How it works

```
forwarded .eml ─▶ intake ─▶ extraction ─▶ enrichment ─▶ triage rubric ─▶ memo
                  (parse)   (regex first,  (hardened     (deterministic   (Claude or
                            LLM fallback)   HTTP fetch)    scorecard)       template)
```

1. **Intake** — parse a forwarded `.eml` (or pasted text) into a structured `Deal`.
2. **Extraction** — deterministic regex/heuristics first; **Claude fallback** only
   when the parse is too thin (`is_complete()` is `False`).
3. **Enrichment** *(opt-in)* — fetch the company website through the hardened
   session to backfill a one-liner.
4. **Triage** — score against a deterministic pre-seed/seed rubric → composite +
   tier (`Pass` / `Track` / `Dig deeper` / `Strong lead`).
5. **Memo** *(opt-in)* — Claude-assisted investment memo, with a templated
   fallback so `--memo` still works with no API key.

The deterministic path needs **no API key**. The LLM steps activate only when
`ANTHROPIC_API_KEY` is set and the `[llm]` extra is installed.

---

## Installation

```bash
pip install presidio-hardened-angellist            # deterministic core
pip install 'presidio-hardened-angellist[llm]'     # + Claude extraction/memo
```

For development:

```bash
git clone https://github.com/presidio-v/presidio-hardened-angellist.git
cd presidio-hardened-angellist
uv venv && source .venv/bin/activate
uv pip install -e ".[dev,llm]"
```

---

## CLI usage

```bash
angeltriage deal.eml                 # scorecard for one deal
angeltriage deal.eml --memo          # + investment memo
angeltriage deal.eml --enrich        # fetch the company site for more signal
angeltriage deal.eml --json          # machine-readable output (pipe-friendly)
cat deal.txt | angeltriage -         # read a pasted email from stdin
angeltriage *.eml                    # batch, ranked by composite score
angeltriage deals.csv                # batch-triage a CSV of deals (one row each)
angeltriage --imap                   # pull deal emails over IMAP (see below)
angeltriage --watch --interval 300   # poll IMAP every 5 min, auto-triage new deals
angeltriage deal.eml --no-llm        # force the deterministic-only path
angeltriage deal.eml --weights w.json  # tune dimension weights (see below)
angeltriage deal.eml --rubric r.json   # full rubric config (see below)
angeltriage deal.eml --save          # persist to the deal queue (see below)
angeltriage --queue                  # show the ranked, saved deal queue
angeltriage --set-status 4 passed    # update a saved deal's workflow status
```

`.eml`/text inputs are parsed as emails; `.csv` inputs are triaged a row at a
time. You can mix files in one batch — everything is ranked together by score.

Example output:

```
Nimbus Robotics  [Strong lead · 83.0/100]
  pre-seed · SAFE · $10,000,000 cap · lead: Jane Okafor
  Warehouse-automation robots for SMB 3PLs.

  Scorecard:
    Team       4.5/5   2 founders; credential signals: ex-, former, mit
    Market     3.5/5   clear one-liner present
    Traction   4.5/5   signals: customers, month-over-month, mrr, paying
    Terms      4.0/5   cap $10,000,000; SAFE
    Syndicate  4.0/5   lead: Jane Okafor; allocation $250,000
```

## Library usage

```python
from presidio_angellist import triage_email

result = triage_email("deal.eml", memo=True)
print(result.scorecard.tier, result.scorecard.composite)  # Strong lead 83.0
print(result.deal.valuation_cap)  # 10000000.0
print(result.memo)
```

Tune the rubric weights:

```python
from presidio_angellist import score_deal, parse_email

deal = parse_email("deal.eml")
sc = score_deal(
    deal, weights={"team": 0.4, "market": 0.2, "traction": 0.2, "terms": 0.1, "syndicate": 0.1}
)
```

---

## Triage rubric (pre-seed / seed)

| Dimension | What it weighs |
|---|---|
| **Team** | Founder count, technical co-founder, credential signals (ex-FAANG, YC, etc.) |
| **Market** | Crispness of the one-liner / sector framing |
| **Traction** | Revenue, users, LOIs, growth — any early signal |
| **Terms** | Valuation cap sanity for the stage, instrument (SAFE/priced) |
| **Syndicate** | Named lead, allocation, social proof |

Risk flags (solo founder, missing cap, cap too high for stage, no traction, no
website) are surfaced separately.

### Out-of-scope (growth-stage) detection

The rubric targets **pre-seed / seed**. When a deal looks later-stage — an
explicit Series A/B/C, ARR/revenue ≥ $5M, or a priced/venture round with a large
round size — it's tagged **`Out of scope`** with a note (e.g. *"Likely
growth-stage (~$40M ARR; venture round $20M) — outside pre-seed/seed scope; score
is indicative only"*) instead of being given a misleading tier. The composite is
still computed, but flagged as indicative. Exposed as `detect_stage_scope(deal)`
and `Scorecard.scope_note`.

Only contracted or recognised ARR counts (`Deal.arr`): pipeline, LOI, TAM,
projected and target figures are not revenue, so "$900K contracted ARR and a
$50M ARR pipeline" reads as $900K. A pre-seed or seed label stated in the invite
takes precedence over the revenue heuristic.

### Decision gate (`--gate`)

`--gate FILE` checks each deal against the same LP decision-gate JSON the digest
reads (`contrib/digest/gate-config.example.json`) and prints the verdicts next to
the rubric score. Deterministic, from what the invite states:

| Check | No when | Hard |
|---|---|---|
| `sector` | an avoid-list keyword (`sectors.keywords`) without an on-thesis one, in the subject, one-liner or top of the mail | yes |
| `cap` | the post-money cap is above `valuation.cap_no_above_usd`; a pre-money cap counts as pre + round | yes |
| `fees` | setup cost + one year of management fee, as a share of `limits.standard_ticket_usd`, is above `valuation.fees_no_above_pct`, or carry is above `standard_carry_max_pct` | yes |
| `lead` | the lead's commitments this calendar year plus a standard ticket exceed `limits.per_lead_per_year_usd` (needs `--gate-portfolio CSV`; `lead_aliases` and `lead_groups` applied) | no |
| `urgency` | the subject or body matches `urgency_patterns` | no |

A fact the invite does not state is `open` (check the deal page), never a silent
yes; a cap with no stated pre/post basis is `open` too, because extracted caps are
noisy. A hard no caps the tier at **`Pass (gate)`** whatever the composite;
`lead` and `urgency` are shown but do not cap it. The config is validated
strictly and fails closed (exit 2 on a bad file).

```bash
angeltriage --imap --imap-folder al --gate ~/private/gate-config.json \
  --gate-portfolio ~/private/data/angellist_investments.csv
```

### Tuning the weights

Weights live in `DEFAULT_WEIGHTS` and are overridable per call, or from a JSON
config file via `--weights`:

```json
{
  "team": 0.5,
  "traction": 0.3
}
```

```bash
angeltriage deal.eml --weights weights.json
```

Dimensions you omit keep their default weight (so partial overrides are fine),
weights need not sum to one (the composite normalizes by total weight), and at
least one must be positive. Valid dimensions: `team`, `market`, `traction`,
`terms`, `syndicate`. From the library:

```python
from presidio_angellist import load_weights, triage_email

result = triage_email("deal.eml", weights=load_weights("weights.json"))
```

### Full rubric config (`--rubric`)

For more than weights, pass a `--rubric` file. All sections are optional and
merge over the defaults:

```json
{
  "weights": { "team": 0.4, "traction": 0.25 },
  "tier_thresholds": { "Strong lead": 90, "Dig deeper": 75 },
  "cap_ceilings": { "pre-seed": 8000000, "seed": 25000000 },
  "risk_penalty": 5.0
}
```

- **`tier_thresholds`** — minimum composite (0–100) for each tier label. The
  `Pass` floor at 0 is always retained.
- **`cap_ceilings`** — per-stage valuation-cap ceiling (USD); caps above it raise
  a risk flag and dock the Terms score.
- **`risk_penalty`** — composite points deducted **per risk flag** (default 0).

```bash
angeltriage deal.eml --rubric rubric.json   # mutually exclusive with --weights
```

```python
from presidio_angellist import load_rubric_config, triage_email

result = triage_email("deal.eml", config=load_rubric_config("rubric.json"))
```

Validation fails closed — unknown keys/dimensions, out-of-range thresholds,
negative penalties, or malformed JSON raise `WeightsConfigError`.

### CSV batch import

`angeltriage deals.csv` triages one `Deal` per row. Headers are matched
case-insensitively against common aliases:

| Field | Accepted headers (any of) |
|---|---|
| company | `company`, `name`, `startup` |
| valuation_cap | `valuation_cap`, `cap`, `valuation` |
| round_size | `round_size`, `raising`, `round`, `target` |
| website | `website`, `url`, `site` |
| founders | `founders`, `founder`, `team` (split on `;` / `,`) |
| … | `one_liner`, `sector`, `stage`, `instrument`, `allocation`, `lead`, `deadline`, `location`, `traction`, `links` |

Money cells accept `$1.2M`, `1,200,000`, or `500k`. Rows without a company are
skipped.

```python
from presidio_angellist import triage_csv

for result in triage_csv("deals.csv"):
    print(result.deal.company, result.scorecard.tier)
```

---

## IMAP intake

Messages that are not deal invites are skipped, never saved or notified: a
relayed message ("New message from ..."), an investor or LP update, a newsletter
or a closing notice, unless it carries a deal marker (the AngelList deal-room
link, View/Pass on Deal, or stated pre/post-money terms). The sender of a
"<Name> via AngelList" relay is taken as the syndicate lead and is never a
founder candidate. Messages are fetched by IMAP UID, and each deal's source reads
`imap:<folder>;UIDVALIDITY=<v>;UID=<uid>`; the notification adds the invite's
subject, date and `Message-ID`, so the original can be found directly.

`--imap` pulls deal emails straight from a mailbox (file syndicate emails into a
folder, then poll it). It runs **wherever you run it** — your laptop or a server,
not a phone. Credentials come from the environment **only** (never the command
line) — use an **app-specific password** (iCloud, Gmail with 2FA):

```bash
export IMAP_HOST=imap.mail.me.com      # iCloud; Gmail: imap.gmail.com
export IMAP_USER=you@icloud.com
export IMAP_PASSWORD=abcd-efgh-ijkl-mnop   # app-specific password
export IMAP_FOLDER=Deals               # optional; defaults to INBOX

angeltriage --imap --save              # fetch UNSEEN, triage, save to the queue
angeltriage --imap --imap-all --imap-limit 20    # most recent 20, read or not
angeltriage --imap --imap-from deals@syndicate.com
```

| Env var | Purpose |
|---|---|
| `IMAP_HOST` / `IMAP_USER` / `IMAP_PASSWORD` | Required connection + app-specific password |
| `IMAP_PORT` | Optional, default `993` |
| `IMAP_FOLDER` | Optional, default `INBOX` (or use `--imap-folder`) |
| `IMAP_SSL` | Optional, default on (`0`/`false` to disable) |

Flags: `--imap-folder`, `--imap-all` (not just `UNSEEN`), `--imap-from ADDR`,
`--imap-limit N`. The mailbox is opened **read-only**, so messages aren't marked
read — re-polling re-fetches them and the deal queue dedups by deal identity.

```python
from presidio_angellist import imap_config_from_env, triage_imap

cfg = imap_config_from_env(folder="Deals", limit=20)  # reads IMAP_* env vars
for result in triage_imap(cfg):
    print(result.deal.company, result.scorecard.tier)
```

### Watch mode (continuous polling)

`--watch` polls the mailbox on an interval and auto-triages new deals into the
queue — a hands-off inbox-to-queue pipeline:

```bash
angeltriage --watch --interval 300        # poll every 5 min until Ctrl-C, saving new deals
angeltriage --watch --max-cycles 12       # poll 12 times then stop
```

Within a session, messages are deduped by `Message-ID` so the same unread email
isn't re-triaged every poll; across restarts the deal queue dedups by deal
identity. The first poll fails fast on a bad config/credentials; later polls
tolerate transient network errors and keep going. Each poll prints a one-line
summary plus any newly-saved deals. For a cron-style setup, use `--max-cycles 1`
on a schedule instead of a long-running process.

```python
from presidio_angellist import DealStore, imap_config_from_env, watch

with DealStore() as store:
    watch(imap_config_from_env(folder="Deals"), store, interval=300)
```

> ⚠️ Don't put your mail password in a shared/remote shell. Keep it in a local
> `.env` / your shell profile, scoped to where you run the tool.

---

## Local / self-hosted LLM

By default the LLM layer uses Anthropic (`ANTHROPIC_API_KEY`). To run against a
**local or self-hosted** OpenAI-compatible model instead (mlx_lm.server, Ollama,
vLLM, LM Studio…), set a base URL — that alone switches backends:

```bash
export ANGELTRIAGE_LLM_BASE_URL=http://127.0.0.1:8080/v1
export ANGELTRIAGE_LLM_MODEL=my-local-model
export ANGELTRIAGE_LLM_API_KEY=not-needed     # optional; many local servers ignore it
export ANGELTRIAGE_LLM_TIMEOUT=120            # optional, seconds
```

| Env var | Purpose |
|---|---|
| `ANGELTRIAGE_LLM_BASE_URL` | OpenAI-compatible base (e.g. `…/v1`); **set this to use a local model** |
| `ANGELTRIAGE_LLM_MODEL` | Model id the server expects |
| `ANGELTRIAGE_LLM_API_KEY` | Optional bearer token (default `not-needed`) |
| `ANGELTRIAGE_LLM_PROVIDER` | Optional, `openai`/`anthropic` to force a backend |
| `ANGELTRIAGE_LLM_EXTRA_BODY` | Optional JSON merged into the request body for server-specific params |

For a **reasoning model** (e.g. Qwen3), disable its thinking so it returns the
final answer directly (otherwise it may emit only reasoning tokens and no content):

```bash
export ANGELTRIAGE_LLM_EXTRA_BODY='{"chat_template_kwargs":{"enable_thinking":false}}'
```

Local endpoints are usually loopback, which the enrichment SSRF guard refuses — so
LLM calls deliberately bypass that guard. Point it only at a server you control
([SECURITY.md](SECURITY.md)). If the model is unreachable, triage degrades to
deterministic scoring + a templated memo rather than failing.

---

## Email notifications (`--notify`)

`--notify` emails each deal **new to the store** to a recipient list over SMTP —
ideal for a daily unattended run. Config is environment-only:

```bash
export ANGELTRIAGE_SMTP_HOST=smtp.example.com
export ANGELTRIAGE_SMTP_PORT=465              # 465 = implicit TLS; else STARTTLS
export ANGELTRIAGE_SMTP_USER=you@example.com
export ANGELTRIAGE_SMTP_PASSWORD=…            # app-specific password
export ANGELTRIAGE_SMTP_FROM=you@example.com  # optional, defaults to USER
export ANGELTRIAGE_NOTIFY_TO="a@example.com, b@example.com"

# daily one-shot: poll the al folder once, triage, save, email new deals
angeltriage --watch --max-cycles 1 --imap-folder al --notify
```

`--notify` requires a store (implicit under `--watch`; pass `--save` otherwise) and
only emails genuinely new deals — so a read-only mailbox re-fetch won't re-send.
With `--watch --max-cycles 1`, a persisted `processed_messages` table ensures each
message is triaged **exactly once** across daily runs. Send failures are loud
(non-zero exit), so a deal is never silently dropped.

---

## Quarterly portfolio digest (`angeltriage digest`)

New in 0.8.0. Turns the AngelList **investments export** (Portfolio → Download CSV) into
branded, confidential PDF digests, built locally with `xelatex`:

- **Vintage digest** (`--vintage 2026`): one investment year. KPI tiles, summary, thesis
  and gate, capital by thesis bucket, entry caps against the norm and ceiling (log
  scale), capital by syndicate lead against the per-lead limit, an outlook chart, a
  per-position gate retro-check, and one card per company.
- **Aggregate digest** (`--band 2017-2020`): a band of years. KPI tiles (positions,
  invested, realized, unrealized, TVPI with locked positions at cost and marked-only,
  DPI, share of 0x positions, top-1 / top-3 share of value), invested vs value by year,
  the multiple distribution (0x, 0–1x, 1–3x, 3–10x, >10x), top positions by net value,
  per-lead and per-thesis-bucket tables, and an aggregated gate retro-check that answers
  *would the gate have helped?* (pass / borderline / fail counts and the TVPI of each
  group), followed by holding cards, summary, lessons and actions.

Everything investor-specific is supplied at runtime from private files that never live
in this repository:

| Input | Example (neutral) | Purpose |
|---|---|---|
| Investments export | — | Tickets, marks, caps, leads. The first disclaimer line, `Locked` values and empty caps are handled. |
| Gate config (JSON) | [`contrib/digest/gate-config.example.json`](contrib/digest/gate-config.example.json) | Stage, sector, cap norm/ceiling, per-lead annual limit, top leads, sector mapping. Validated strictly; a missing field is an error. |
| Brand (TOML/JSON) | [`contrib/digest/brand.example.toml`](contrib/digest/brand.example.toml) | Name, tagline, logo, colours, font (with fallback), classification label (default `TLP:AMBER`), document-id prefix, header text. |
| Editorial content (JSON) | `tests/fixtures/digest/*.json` | `vintage-<year>.json` (or `content.json`) and `agg-<first>-<last>.json`: headline, thesis, summary, per-company status/signals/forecast/risk/sources. |
| Locked estimates (JSON, optional) | [`contrib/digest/locked-estimates.example.json`](contrib/digest/locked-estimates.example.json) | Advisor estimates for locked positions: evidence (`priced_round`, `acquisition`, `shutdown`, `down_round`, `distress`, `none`), event, post-money, estimated multiple, range, confidence, sources. |
| Portfolio content (JSON, optional) | `tests/fixtures/digest/portfolio.json` | `portfolio.json` for `--portfolio`: headline, a verdict per segment label, summary, lessons, actions. |
| Market benchmarks (JSON, optional) | [`contrib/digest/market.example.json`](contrib/digest/market.example.json) | For `--market`: cited sources, vintage quartiles, stage medians, graduation, sector and regional shares, company locations, commentary. |
| Run config (TOML/JSON) | [`contrib/digest/digest.example.toml`](contrib/digest/digest.example.toml) | For scheduled runs: paths, vintages, bands, estimates, portfolio, refresh and notify switches. |

```bash
# One vintage and one band, from the newest export in a directory
angeltriage digest build \
  --csv-dir ~/private/angellist/data \
  --gate-config ~/private/angellist/gate-config.json \
  --brand ~/private/angellist/brand.toml \
  --content-dir ~/private/angellist/digests/2026-Q4 \
  --out-dir ~/private/angellist/digests/2026-Q4 \
  --vintage 2026 --band 2017-2020

# Optional: draft editorial content with Claude + web search ([llm] extra, ANTHROPIC_API_KEY).
# Writes <content>.draft.json next to the approved file; review, then promote by hand.
angeltriage digest refresh --csv-dir … --content-dir … --vintage 2026 --redact "Your Name"

# Scheduled: everything from one private config (current quarter, newest export)
angeltriage digest run --config ~/private/angellist/digest.toml --dry-run
angeltriage digest run --config ~/private/angellist/digest.toml
```

**Locked estimates.** `--locked-estimates FILE` values locked positions from an advisor
file instead of at cost: gross = invested × m, net = invested × (1 + (m − 1) × (1 − carry))
when m > 1 (carry from the export, 20% where empty), else invested × m. The digests add a
"TVPI incl. locked estimates" tile, a "Locked positions: estimated value" section and an
"Est. locked value" card line. Estimates apply only to locked positions; missing ones stay
at cost and are flagged. They are advisor estimates from public information, not marks.

**Portfolio Digest.** `--portfolio` builds `<prefix>-Portfolio-Digest-<quarter>.pdf`
comparing every `--vintage` and `--band` in the same run, plus a total:

```bash
angeltriage digest build --csv-dir … --gate-config … --brand … --content-dir … --out-dir … \
  --vintage 2026 --band 2015-2020 --band 2021-2025 \
  --locked-estimates ~/private/angellist/locked-estimates.json --portfolio
```

**Market comparison.** `--market FILE` adds `<prefix>-Market-Comparison-<quarter>.pdf`:
the same segments and total, compared with published venture benchmarks you collect in a
private JSON file (schema: [`contrib/digest/market.example.json`](contrib/digest/market.example.json)).
It covers returns by vintage year against the market p25–p75 band and median, regional,
sector and stage mix against market shares of dollars, entry post-money against the
stage/year median, graduation rates, your commentary and a numbered sources list; every
market number cites its source id. A segment is compared with the market period that shares
the most calendar years with it (a `2015-2020` band uses a `2017-2020` market period).
Market figures are fund-level net benchmarks; an angel book is not a fund, so the PDF says
so under the returns chart.

A weekly Saturday-morning launchd template is in
[`contrib/launchd/com.example.angeltriage-digest.plist`](contrib/launchd/com.example.angeltriage-digest.plist).
`xelatex` comes from TeX Live / MacTeX; set `ANGELTRIAGE_XELATEX` (or `xelatex` in the
run config) if it is not on `PATH`. The refresh model defaults to `claude-fable-5-2`
and can be changed with `--model`, `refresh_options.model`, or `ANGELTRIAGE_DIGEST_MODEL`.

**Security.** Every string from the CSV, the content JSON (which a model may have
drafted), the gate config and the brand config is LaTeX-escaped; link targets are
restricted to `http(s)` and percent-encoded. A pre-flight scan refuses to compile a
document containing a file-, shell- or catcode-level TeX primitive, and `xelatex` runs
with `-no-shell-escape`, `openout_any=p` and a timeout in a throwaway directory. The
refresh sends a model **only** the company name, its sector and stage labels, and prior
editorial text with every amount, multiple, lead, fund vehicle and investor name
removed; the request is re-checked against the export before it is sent. PDFs are
written owner-only (`0600`) and are confidential: keep them local. See
[SECURITY.md](SECURITY.md#portfolio-digest).

---

## Deal queue (persistence)

`--save` persists triaged deals to a local SQLite store so triage becomes a
workflow you work over time, instead of one-shot:

```bash
angeltriage inbox/*.eml --save           # triage + save the batch
angeltriage --queue                      # ranked list of everything saved
angeltriage --queue --status new         # filter by workflow status
angeltriage --set-status 4 tracking      # new -> tracking -> passed -> committed
```

```
  #  tier         score  status     seen  company
  1  Strong lead   83.0  tracking      2  Nimbus Robotics
  3  Track         49.5  new           1  Solo Stealth
```

- **Dedup across runs** — deals are keyed by website domain (or normalized
  company name when there's no site), so the same deal forwarded by two
  syndicates collapses to one row. `seen` counts how many times it arrived.
- **Status is preserved on re-save** — re-triaging a `passed` deal won't reset it
  to `new`; only the scorecard/score refresh.
- **Store location** — `~/.angeltriage/deals.db` by default; override with `--db
  FILE` or the `ANGELTRIAGE_DB` env var. The DB is local; nothing leaves your
  machine.

```python
from presidio_angellist import DealStore, triage_email

with DealStore() as store:  # default path, or DealStore("deals.db")
    saved, is_new = store.save(triage_email("deal.eml"))
    for row in store.list(status="new"):
        print(row.id, row.company, row.tier, row.composite)
    store.set_status(saved.id, "tracking")
```

---

## Security hardening (retained, reused for enrichment)

| Feature | What it does |
|---|---|
| **Strict TLS 1.2+ enforcement** | Rejects TLS 1.0/1.1; ephemeral-EC ciphers only; `verify=True` always |
| **HTTP → HTTPS auto-upgrade** | Insecure `http://` URLs are silently upgraded; non-HTTP(S) schemes refused |
| **SSRF guard** | Refuses targets resolving to loopback/private/link-local (incl. `169.254.169.254`)/reserved addresses, **on every redirect hop**, plus ambiguous numeric notations; redirect depth capped at 5 |
| **API key / secret redaction** | `RedactingFilter` on the `presidio_angellist` logger scrubs Bearer tokens, `sk_live_*` / `sk-ant-*` keys, and `access_token=`/`api_key=` from **every** log record |
| **Retry with backoff** | Exponential backoff on connection errors / 429 / 5xx, honouring `Retry-After` |
| **Per-host rate limiting** | Token-bucket limiter; prevents accidental DoS of enrichment hosts |
| **Security event logging** | Structured logs for every hardening action (`presidio_angellist` logger) |

Every outbound enrichment request goes through `HardenedSession`. Untrusted deal
text sent to the optional LLM layer is fenced and the system prompt treats it as
data, not instructions (prompt-injection defense); plaintext IMAP is refused unless
explicitly opted in. See [SECURITY.md](SECURITY.md) for the full trust-boundary model.

---

## Roadmap

### Next 12 months

- **Now / in flight** — OpenSSF hardening: governance and assurance documentation, Scorecard
  workflow, Bandit SAST, SBOM generation, an Atheris fuzz harness over the intake path, and
  the OpenSSF Best Practices badge (passing, then silver).
- **Next** — `0.10.0`: pluggable enrichment providers (Crunchbase / Harmonic) behind a stable
  interface, and deal-queue export.
- **Later, under evaluation** — a migration mechanism for the SQLite deal store (needed
  before the schema changes; see [SEMVER.md](SEMVER.md#schemawire-stability)), broader
  founder/traction signal extraction, and an independent third-party security review.

### Release history

| Version | Highlights |
|---|---|
| **0.2.0** | Pivot to deal-flow triage: email intake, deterministic rubric, `--weights` config, LLM extraction fallback + memo, `angeltriage` CLI |
| **0.3.0** | CSV/batch import, full rubric config (`--rubric`: tiers, cap ceilings, per-flag penalty), HTML-email robustness, og/title enrichment fallbacks |
| **0.4.0** | SQLite deal queue: `--save` / `--queue` / `--set-status`, dedup across runs, workflow statuses |
| **0.5.0** | IMAP intake (`--imap`, key-gated) |
| **0.5.1** | IMAP watch mode (`--watch`: interval polling, in-session dedup, auto-save) |
| **0.5.2** | Better company/one-liner extraction (body cues); growth-stage out-of-scope detection |
| **0.6.0** | Security-hardening release: SSRF guard, sink-enforced log redaction, LLM prompt-injection defense, restored retry/backoff, plaintext-IMAP refusal, CVE-floored deps + `pip-audit` in CI |
| **0.7.0** | Local/self-hosted LLM backend (OpenAI-compatible), SMTP deal notifications (`--notify`), exactly-once polling (`processed_messages`) |
| **0.7.3** | Security release: SSRF guard on every redirect hop, bounded enrichment reads, owner-only deal store |
| **0.8.0** | Quarterly portfolio digest (`angeltriage digest`): vintage and aggregate PDFs, gate retro-check, optional advisor refresh with payload minimisation, scheduled runs |
| **0.9.0** | Decision gate in triage (`--gate`, `--gate-portfolio`); relayed messages and investor updates skipped as non-deals; contracted-ARR-only revenue; co-founder parsing; UID-based IMAP references |
| **0.9.1** | Security release: IMAP/SMTP certificate verification, per-message isolation in `--watch`, bounded `Retry-After`, linear-time intake regexes |

---

## Running tests

```bash
pytest -v --cov=presidio_angellist --cov-report=term-missing
```

---

## Project structure

```
presidio-hardened-angellist/
├── src/presidio_angellist/
│   ├── __init__.py          # public API
│   ├── hardening.py         # TLS / redaction / rate-limit primitives
│   ├── models.py            # Deal, Scorecard, TriageResult
│   ├── intake/email.py      # forwarded .eml / text -> Deal (deterministic)
│   ├── intake/csv.py        # CSV of deals -> list[Deal]
│   ├── intake/imap.py       # pull deal emails over IMAP (key-gated)
│   ├── watch.py             # --watch: poll IMAP on an interval, auto-triage
│   ├── enrich/web.py        # hardened website enrichment
│   ├── rubric_config.py     # RubricConfig + defaults (weights/tiers/ceilings)
│   ├── triage/rubric.py     # deterministic pre-seed/seed scorecard
│   ├── triage/memo.py       # LLM memo + templated fallback
│   ├── store.py             # SQLite-backed persistent deal queue
│   ├── config.py            # --weights / --rubric config loaders
│   ├── llm.py               # optional Claude extraction/memo (key-gated)
│   ├── pipeline.py          # end-to-end triage_email()
│   ├── digest/              # quarterly portfolio digest (CSV -> gate retro -> LaTeX -> PDF)
│   └── cli.py               # angeltriage entrypoint
├── contrib/digest/          # neutral example gate / brand / run configs
├── contrib/launchd/         # weekly digest launchd template
├── tests/
├── pyproject.toml
├── LICENSE                  # MIT
├── README.md
└── SECURITY.md
```

---

## Governance, Architecture, Security

- [Governance](GOVERNANCE.md) — roles, decision process, and how to become a maintainer.
- [Architecture](ARCHITECTURE.md) — components, trust boundaries, and the core processing path.
- [Assurance case](ASSURANCE.md) — the security claims and the evidence backing each one.
- [Security policy](SECURITY.md) — supported versions and how to report a vulnerability.
- [Contributing](CONTRIBUTING.md) — the bar a change has to clear, including the test policy.
- [Stability guarantees](SEMVER.md) — the public API and the invariants downstream can rely on.
- [Changelog](CHANGELOG.md) — what changed in each release.

---

## License

MIT — see [LICENSE](./LICENSE).

## Security

See [SECURITY.md](./SECURITY.md) for our vulnerability disclosure policy.

---

## SDLC

This repository is on the **open-source baseline** of the PRESIDIO hardened-family SDLC
([report](https://github.com/presidio-v/presidio-hardened-docs/blob/main/sdlc/sdlc-report.md) ·
[PDF](https://github.com/presidio-v/presidio-hardened-docs/blob/main/sdlc/sdlc-report.pdf)).
The controls measured for it, and any open gaps, are its row in the
[applicability matrix](https://github.com/presidio-v/presidio-hardened-docs/blob/main/sdlc/applicability.md).

"""Intake and scoring fixes from issue #69, on synthetic fixtures (no real names)."""

from __future__ import annotations

from presidio_angellist.intake.email import (
    classify_non_deal,
    extract_arr,
    parse_email,
    sender_name,
)
from presidio_angellist.intake.imap import FetchedMessage
from presidio_angellist.models import Scorecard
from presidio_angellist.notify import NotifyConfig, build_message
from presidio_angellist.pipeline import triage_email
from presidio_angellist.store import DealStore
from presidio_angellist.watch import poll_once


def _eml(
    subject: str, body: str, *, sender: str = "Alex Example via AngelList", mid: str = ""
) -> bytes:
    headers = [
        f"From: {sender} <reply-1@reply.example.com>",
        "To: investor@example.com",
        f"Subject: {subject}",
        "Date: Tue, 24 Nov 2026 09:15:00 +0000",
    ]
    if mid:
        headers.append(f"Message-ID: {mid}")
    return ("\r\n".join(headers) + "\r\n\r\n" + body).encode()


UPDATE = _eml(
    "New message from Alex Example",
    "There are three things to share this month.\n"
    "Revenue grew 20% and cash in bank is $570k (9 months).\n"
    "The Ask: share the product with friends.\n"
    "Reply directly to this email to message the sender",
    mid="<update-1@example.com>",
)

INVITE = _eml(
    "New: Widgetly raises a $5M seed",
    "Widgetly is building autonomous inspection robots for pipelines.\n"
    "Jane Doe (Co-Founder & CEO) and John Roe (Co-Founder & COO) met at a robotics lab.\n"
    "Widgetly has $900K contracted ARR and a $50M ARR pipeline.\n"
    "Seed round of $5M on a SAFE at a $15M post-money valuation cap.\n"
    "Learn more & invest here: https://portal.example.com/l/dr/abc123\n"
    "Send Alex Example's Syndicate anonymous feedback",
    mid="<invite-1@example.com>",
)


class FakeIMAP:
    def __init__(self, messages: list[bytes]) -> None:
        self.messages = messages

    def login(self, u, p):
        return ("OK", [b""])

    def select(self, folder, readonly=False):
        return ("OK", [b"2"])

    def uid(self, command, *args):
        if command == "SEARCH":
            return ("OK", [" ".join(str(100 + i) for i in range(len(self.messages))).encode()])
        if command == "FETCH":
            return ("OK", [(b"hdr", self.messages[int(args[0]) - 100]), b")"])
        raise AssertionError(command)

    def response(self, code):
        return (code, [b"777"])

    def close(self):
        pass

    def logout(self):
        return ("BYE", [b""])


class TestNotADeal:
    def test_relay_update_without_markers_is_not_a_deal(self) -> None:
        deal = parse_email(UPDATE)
        assert deal.not_a_deal == "relay message"

    def test_relay_update_creates_no_deal_in_watch(self, tmp_path) -> None:
        from presidio_angellist.intake.imap import ImapConfig

        cfg = ImapConfig(host="h", user="u", password="p")  # noqa: S106 - test stub
        with DealStore(tmp_path / "d.db") as store:
            res = poll_once(
                cfg,
                store,
                seen=set(),
                persist_processed=True,
                connection_factory=lambda: FakeIMAP([UPDATE, INVITE]),
            )
            assert res.new_saved == 1
            assert [r.deal.company for r in res.new_results] == ["Widgetly"]
            assert len(res.skipped) == 1
            # The update is recorded as handled, so a later run does not retry it.
            assert store.is_processed("<update-1@example.com>")

    def test_relay_with_deal_room_link_stays_a_deal(self) -> None:
        body = "Quick note on a new round. Invest here: https://portal.example.com/l/dr/x"
        assert classify_non_deal("New message from Alex Example", body) is None

    def test_investor_update_subject(self) -> None:
        assert classify_non_deal("Example Ventures: Q4 2026 LP Update", "thanks all") == (
            "investor update"
        )

    def test_plain_forward_is_never_rejected(self) -> None:
        assert classify_non_deal("Fwd: Acme seed round", "Acme is raising.") is None

    def test_sentence_starter_is_not_a_company(self) -> None:
        deal = parse_email(UPDATE)
        assert deal.company != "There"

    def test_not_a_deal_tier_and_no_llm_call(self) -> None:
        class Boom:
            def available(self) -> bool:
                return True

            def extract_deal(self, *a, **k):  # pragma: no cover - must not be called
                raise AssertionError("LLM called for a non-deal")

        result = triage_email(UPDATE, llm=Boom())  # type: ignore[arg-type]
        assert not result.is_deal
        assert result.scorecard.tier == "Not a deal"


class TestFounders:
    def test_sender_is_not_a_founder_and_cofounders_are_found(self) -> None:
        deal = parse_email(INVITE)
        assert [f.name for f in deal.founders] == ["Jane Doe", "John Roe"]
        assert deal.founders[0].role == "Co-Founder & CEO"
        result = triage_email(INVITE)
        assert not any("Solo founder" in f for f in result.scorecard.risk_flags)

    def test_sender_name_even_next_to_founder_words(self) -> None:
        raw = _eml("Acme seed", "Founder Alex Example shares a deal. Acme is a robotics company.")
        assert "Alex Example" not in [f.name for f in parse_email(raw).founders]

    def test_investor_described_as_founder_elsewhere_is_skipped(self) -> None:
        raw = _eml(
            "Acme seed",
            "Acme is a robotics company. Investors include Pat Investor "
            "(co-founder and CEO of Othercorp).",
        )
        assert "Pat Investor" not in [f.name for f in parse_email(raw).founders]

    def test_relay_sender_is_the_lead(self) -> None:
        deal = parse_email(INVITE)
        assert deal.lead == "Alex Example"
        assert sender_name("Alex Example via AngelList <x@example.com>") == "Alex Example"


class TestArr:
    def test_contracted_arr_not_pipeline(self) -> None:
        deal = parse_email(INVITE)
        assert deal.arr == 900_000
        result = triage_email(INVITE)
        assert result.scorecard.scope_note is None
        assert deal.stage == "seed"

    def test_projected_and_tam_are_not_revenue(self) -> None:
        assert extract_arr("The company proj. $160M ARR by EO29 in a $90B TAM.") is None
        assert extract_arr("Management is targeting $100M+ in annualized revenue.") is None

    def test_live_arr_wins_over_projection(self) -> None:
        text = "$11M live ARR and proj. $53M ARR next year"
        assert extract_arr(text) == 11_000_000

    def test_seed_label_beats_revenue_heuristic(self) -> None:
        raw = _eml("Acme seed", "Acme is a grid company. Seed round. $8M ARR from utilities.")
        assert triage_email(raw).scorecard.scope_note is None


class TestSourceReference:
    def test_reference_names_one_message(self) -> None:
        msg = FetchedMessage(uid="4242", raw=b"", folder="al", uidvalidity="777")
        assert msg.reference == "imap:al;UIDVALIDITY=777;UID=4242"

    def test_notification_carries_message_id_subject_and_date(self) -> None:
        result = triage_email(INVITE, source_name="imap:al;UIDVALIDITY=777;UID=100")
        cfg = NotifyConfig(
            host="smtp.example.com", port=465, sender="bot@example.com", recipients=["me@x.org"]
        )
        body = build_message(cfg, result).get_content()
        assert "Message-ID: <invite-1@example.com>" in body
        assert "Invite: New: Widgetly raises a $5M seed (Tue, 24 Nov 2026" in body
        assert "Source: imap:al;UIDVALIDITY=777;UID=100" in body


def test_scorecard_dict_has_gate_fields() -> None:
    sc = Scorecard(dimensions=[])
    data = sc.to_dict()
    assert data["gate"] == {} and data["gate_fail"] is None and data["not_a_deal"] is None

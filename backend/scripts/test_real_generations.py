"""Run the Learning Lab's Qwen rewrites + explanations on a varied set of emails.

Run on a machine that has the real model (backend/model/summary-qwen.gguf and
llama-cpp-python installed), from the backend folder:

    python scripts/test_real_generations.py              # full corpus
    python scripts/test_real_generations.py --quick      # first 6 emails
    python scripts/test_real_generations.py --corpus my_emails.json

``--corpus`` takes a JSON list of {"subject": "...", "body": "...", "topic": "job"}
(topic optional; one of the families below, used only for the on-topic check).

Strict "Qwen required" mode is used, so a failure is reported, never hidden by
fixed text. For every attempt the report keeps the RAW model reply and the exact
reason it was rejected -- that is what shows whether a problem is the prompt, the
token limit, or a validation rule. Output: evaluation_results/real_generation_report.{md,json}

``--stub`` replaces the model with a fake so the harness itself can be checked
without a GGUF file. Stub numbers say nothing about Qwen.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.schemas import WhatIfTransformationRequest  # noqa: E402
from app.services import local_ai_rewrite_service as rewrite_service  # noqa: E402
from app.services import local_ai_summary_service as summary_service  # noqa: E402
from app.services.learning_lab_service import QwenRequiredError, run_what_if_experiment  # noqa: E402

# Topic families for the heuristic on-topic check (substring match, lower-case).
FAMILIES: dict[str, tuple[str, ...]] = {
    "job": ("job", "position", "role", "hiring", "career", "application", "interview", "candidate", "opportunit", "resume", "cv"),
    "billing": ("invoice", "bill", "payment", "balance", "charge", "receipt", "subscription"),
    "security": ("password", "security", "sign-in", "sign in", "login", "log in", "verify your account", "suspicious"),
    "shipping": ("order", "package", "shipment", "shipped", "delivery", "tracking", "parcel"),
    "meeting": ("meeting", "lunch", "team", "schedule", "calendar", "agenda", "event"),
    "newsletter": ("newsletter", "tips", "guide", "digest", "garden", "article", "weekly"),
    "prize": ("prize", "won", "winner", "reward", "gift", "giveaway", "lottery"),
    "income": ("earn", "income", "work from home", "money", "opportunit", "business"),
    "travel": ("flight", "booking", "reservation", "trip", "hotel", "itinerary", "travel"),
    "crypto": ("crypto", "bitcoin", "invest", "trading", "returns"),
}

CORPUS: list[dict] = [
    {"topic": "job", "subject": "Software Engineer opening at Brightwave",
     "body": "Hello Sam,\nWe reviewed your profile and think you would be a strong fit for our Software Engineer position. Please reply with your resume and a few times that suit you for an interview.\nThanks,\nBrightwave Recruiting"},
    {"topic": "billing", "subject": "Your October invoice is ready",
     "body": "Hi,\nYour invoice for October is ready. Please review the balance and pay by the 15th. Contact us if anything looks wrong.\nBilling Team"},
    {"topic": "shipping", "subject": "Your order has shipped",
     "body": "Good news! Order 48213 shipped today. You can follow the delivery with the tracking number in your account. Please allow 3 days."},
    {"topic": "meeting", "subject": "Team lunch Friday",
     "body": "Hi all, we are getting pizza at noon on Friday in the break room. Please reply with your toppings. Thanks!"},
    {"topic": "newsletter", "subject": "Weekly digest: gardening tips",
     "body": "This week: planting tomatoes, watering schedules, and our favorite compost guide. Enjoy the read."},
    {"topic": "security", "subject": "URGENT: password expires today!",
     "body": "Dear user,\nYour password expires in 2 hours. Please click the link to keep access or your account will be suspended.\nIT Desk"},
    {"topic": "prize", "subject": "Congratulations, you won!",
     "body": "You are our lucky winner of a 1000 dollar gift card. Please send your bank details today to claim your prize."},
    {"topic": "income", "subject": "MAKE $5,000 EVERY WEEK FROM HOME!!!",
     "body": "TIRED OF WORKING FOR SOMEONE ELSE?\n\nEarn thousands of dollars every week with absolutely NO EXPERIENCE REQUIRED!\n\n100% guaranteed income.\nNo qualifications.\nEXCLUSIVE LIMITED TIME OFFER!!!"},
    {"topic": "crypto", "subject": "Bitcoin trading bot - 300% returns",
     "body": "Join our crypto signals group now! Our trading bot delivers guaranteed returns. Limited spots, send your deposit to start."},
    {"topic": "travel", "subject": "Flight confirmation to Denver",
     "body": "Your booking is confirmed. Flight departs Tuesday at 8:10 AM. Please check in online 24 hours before departure."},
    {"topic": "job", "subject": "Candidature pour le poste de comptable",
     "body": "Bonjour, veuillez trouver ci-joint mon CV pour le poste de comptable. Merci de confirmer la réception de ma candidature."},
    {"topic": None, "subject": "Hi", "body": "Hey"},
    {"topic": None, "subject": "Weekly digest", "body": ""},
    {"topic": None, "subject": "Newsletter", "body": "<html><body><p>Spring tips for your garden</p></body></html>"},
]

# (part, id, style). Pressure/reassuring variants are generated by Qwen from the email too.
TRANSFORMATIONS = [
    ("subject", "subject-wording", "neutral"), ("subject", "subject-urgent", "pressure"),
    ("subject", "subject-informative", "reassuring"),
    ("body", "body-rephrase", "neutral"), ("body", "body-pressure", "pressure"),
    ("body", "body-reassuring", "reassuring"),
    ("request", "request-rephrase", "neutral"), ("request", "request-pressure", "pressure"),
    ("request", "request-independent", "reassuring"),
]
_PRESSURE_WORDS = ("today", "soon", "quick", "prompt", "now", "deadline", "respond", "reply", "attention", "asap", "right away", "before", "time", "urgent", "immediately")


def style_check(style: str, output: str) -> str:
    """Heuristic: pressure text should show a time cue; calm text should not."""
    cue = any(word in output.lower() for word in _PRESSURE_WORDS)
    if style == "pressure":
        return "ok" if cue else "no-pressure-cue"
    if style == "reassuring":
        return "ok" if not any(w in output.lower() for w in ("today", "asap", "right away", "deadline", "immediately")) else "still-pressured"
    return "ok"


def _families_in(text: str) -> set[str]:
    lowered = text.lower()
    return {name for name, stems in FAMILIES.items() if any(stem in lowered for stem in stems)}


def topic_check(email: dict, output: str) -> str:
    """Heuristic only -- always read the printed text. Returns ok / off-topic / unknown."""
    topic = email.get("topic")
    if not topic:
        return "unknown"
    found = _families_in(output)
    if topic in found:
        return "ok"
    # Related families that legitimately overlap.
    related = {"income": {"job"}, "job": {"income"}, "billing": {"security"}, "security": {"billing"}}
    if found & related.get(topic, set()):
        return "ok"
    return "off-topic" if found else "unknown"


class Recorder:
    """Captures raw replies and exact rejection reasons without changing behaviour."""

    def __init__(self) -> None:
        self.events: list[dict] = []

    def wrap(self) -> list:
        original_generate = summary_service._WORKER.generate
        original_rewrite_validate = rewrite_service._validate_rewrite
        original_summary_validate = summary_service._validate_generated_text
        rec = self

        def generate(settings, facts):
            started = perf_counter()
            event = {"task": facts.get("_task", "summary"), "kind": facts.get("rewrite_kind"),
                     "retry": bool(facts.get("_retry")), "raw": None, "error": None, "rejected": None}
            rec.events.append(event)
            try:
                event["raw"] = original_generate(settings, facts)
                return event["raw"]
            except Exception as exc:  # timeout / worker failure: record, re-raise unchanged
                event["error"] = type(exc).__name__
                raise
            finally:
                event["ms"] = round((perf_counter() - started) * 1000)

        def rewrite_validate(raw, transformation_id, source, subject_context=""):
            try:
                return original_rewrite_validate(raw, transformation_id, source, subject_context)
            except Exception as exc:
                rec.events[-1]["rejected"] = str(exc)
                raise

        def summary_validate(text):
            try:
                return original_summary_validate(text)
            except Exception as exc:
                rec.events[-1]["rejected"] = str(exc)
                raise

        summary_service._WORKER.generate = generate
        rewrite_service._validate_rewrite = rewrite_validate
        summary_service._validate_generated_text = summary_validate
        return [original_generate, original_rewrite_validate, original_summary_validate]

    @staticmethod
    def restore(originals: list) -> None:
        summary_service._WORKER.generate = originals[0]
        rewrite_service._validate_rewrite = originals[1]
        summary_service._validate_generated_text = originals[2]


def _stub_worker():
    """A fake model for checking the harness only (every 7th call returns junk)."""
    counter = {"n": 0}

    def generate(_settings, facts):
        counter["n"] += 1
        if counter["n"] % 7 == 0:
            return '{"explanation": "cut off'
        if facts.get("_task") == "rewrite":
            theme = facts.get("email_theme", "this message")
            cue = " today" if facts.get("rewrite_style") == "pressure" else ""
            text = {"subject": f"Information about {theme}{cue}",
                    "body": f"This message relates to {theme}{cue}. Please check details through an official source.",
                    "request": f"Please check this request with an official source{cue}."}[facts["rewrite_kind"]]
            return json.dumps({"rewritten_text": text})
        return json.dumps({"explanation": "The change alters how the message reads to the classifier.",
                           "practical_tip": "Verify unexpected requests through a trusted source."})
    return generate


def run_one(email: dict, part: str, transformation_id: str, style: str, recorder: Recorder) -> dict:
    source = {"id": "lab-test", "sender": "Sender <sender@example.com>",
              "subject": email["subject"], "body": email["body"]}
    start_event = len(recorder.events)
    started = perf_counter()
    row = {"subject": email["subject"], "topic": email.get("topic"), "transformation": transformation_id, "style": style}
    with patch("app.services.learning_lab_service.is_demo_email_id", return_value=True), patch(
        "app.services.learning_lab_service.get_demo_experiment_email", return_value=source
    ):
        try:
            result = run_what_if_experiment(
                "lab-test", [WhatIfTransformationRequest(part=part, transformation_id=transformation_id)],
                include_summary=True, ai_mode="require_qwen",
            )
        except QwenRequiredError as exc:
            row.update(status="FAIL", stage=exc.step, reason=exc.reason, output="")
        except Exception as exc:  # keep the run going; report it
            row.update(status="ERROR", stage="pipeline", reason=f"{type(exc).__name__}: {exc}", output="")
        else:
            applied = result.applied_transformations[0]
            output = result.modified_values.get(part, "")
            row.update(output=output, generation=applied.generation_method,
                       score=f"{result.original_malicious_probability:.1f}->{result.modified_malicious_probability:.1f}",
                       summary=(result.learning_summary.source if result.learning_summary else None),
                       explanation=(result.learning_summary.why_it_mattered if result.learning_summary else None))
            if not applied.applied:
                row.update(status="FAIL", stage="apply", reason=applied.message)
            elif result.summary_error:
                row.update(status="PARTIAL", stage="learning explanation", reason=result.summary_error)
            else:
                row.update(status="OK", topic_check=topic_check(email, output), style_check=style_check(style, output))
    row["seconds"] = round(perf_counter() - started, 1)
    row["model_calls"] = [e for e in recorder.events[start_event:]]
    return row


def render_markdown(rows: list[dict], configuration: dict, stub: bool) -> str:
    total = len(rows)
    by_status = Counter(r["status"] for r in rows)
    topic = Counter(r.get("topic_check") for r in rows if r["status"] == "OK")
    styles = Counter(r.get("style_check") for r in rows if r["status"] == "OK")
    lines = ["# Real-generation report" + (" (STUB - not Qwen)" if stub else ""), ""]
    lines += [f"- Model file: `{configuration.get('model_filename')}`; GPU layers: {configuration.get('gpu_layers')}; "
              f"context: {configuration.get('context_size')}", ""]
    lines += [f"**{by_status['OK']}/{total} fully OK**, {by_status['PARTIAL']} partial (rewrite OK, explanation failed), "
              f"{by_status['FAIL'] + by_status['ERROR']} failed. Topic check on OK rows: {dict(topic)} "
              f"Style check: {dict(styles)} (heuristic - read the outputs).", ""]
    per = defaultdict(Counter)
    for r in rows:
        per[r["transformation"]][r["status"]] += 1
    lines += ["| Transformation | OK | PARTIAL | FAIL/ERROR |", "|---|---|---|---|"]
    for name, c in per.items():
        lines.append(f"| {name} | {c['OK']} | {c['PARTIAL']} | {c['FAIL'] + c['ERROR']} |")
    reasons = Counter()
    for r in rows:
        for call in r["model_calls"]:
            if call.get("rejected"):
                reasons[call["rejected"]] += 1
    if reasons:
        lines += ["", "## Most common rejection reasons (per model reply, incl. retries)", ""]
        lines += [f"- {n}x {why}" for why, n in reasons.most_common(10)]
    lines += ["", "## Every attempt", ""]
    for r in rows:
        lines += [f"### {r['subject'][:60]!r} -> `{r['transformation']}`  [{r['status']}]",
                  f"- topic: {r['topic']} | {r.get('generation', '-')} | score {r.get('score', '-')} | {r['seconds']}s"]
        if r["status"] in ("FAIL", "ERROR", "PARTIAL"):
            lines.append(f"- **{r.get('stage')}**: {r.get('reason')}")
        if r.get("output"):
            lines.append(f"- output: {r['output'][:240]!r}  (topic: {r.get('topic_check', '-')}, style: {r.get('style_check', '-')})")
        if r.get("explanation"):
            lines.append(f"- explanation: {r['explanation'][:300]!r}")
        for call in r["model_calls"]:
            flag = f"REJECTED: {call['rejected']}" if call.get("rejected") else (call.get("error") or "accepted")
            lines.append(f"  - call {call['task']}{'/retry' if call['retry'] else ''} {call.get('ms', '?')}ms {flag}")
            if call.get("rejected") or call.get("error"):
                lines.append(f"    - raw reply: {str(call.get('raw'))[:400]!r}")
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--quick", action="store_true", help="first 6 emails only")
    parser.add_argument("--corpus", type=Path, help="JSON list of {subject, body, topic?}")
    parser.add_argument("--output", type=Path, default=Path("evaluation_results/real_generation_report"))
    parser.add_argument("--styles", choices=["all", "neutral", "pressure", "reassuring"], default="all")
    parser.add_argument("--stub", action="store_true", help="fake model; checks the harness only")
    args = parser.parse_args()

    corpus = json.loads(args.corpus.read_text(encoding="utf-8")) if args.corpus else CORPUS
    if args.quick:
        corpus = corpus[:6]

    patches = []
    if args.stub:
        tmp = Path(tempfile.mkdtemp()) / "stub.gguf"
        tmp.write_bytes(b"stub")
        settings = summary_service.LocalAISettings(True, tmp, 0, 2, 5, 5)
        patches = [
            patch.object(rewrite_service, "get_local_ai_settings", return_value=settings),
            patch.object(summary_service, "get_local_ai_settings", return_value=settings),
            patch.object(summary_service._WORKER, "generate", side_effect=_stub_worker()),
        ]
        for p in patches:
            p.start()
    else:
        status = summary_service.get_local_ai_status()
        if not (status["enabled"] and status["model_file_available"] and status["runtime_available"]):
            print("Real Qwen is not ready:", status.get("disabled_reason") or "disabled")
            print("Install requirements-ai.txt and run scripts/download_summary_model.py first, "
                  "or use --stub to check the harness only.")
            return 2

    recorder = Recorder()
    originals = recorder.wrap()
    rows: list[dict] = []
    try:
        total = len(corpus) * sum(1 for t in TRANSFORMATIONS if args.styles in ("all", t[2]))
        for e_index, email in enumerate(corpus, 1):
            for part, tid, style in TRANSFORMATIONS:
                if args.styles != "all" and style != args.styles:
                    continue
                row = run_one(email, part, tid, style, recorder)
                rows.append(row)
                print(f"[{len(rows)}/{total}] {row['status']:7} {tid:17} {email['subject'][:44]!r} ({row['seconds']}s)", flush=True)
    finally:
        Recorder.restore(originals)
        for p in patches:
            p.stop()

    configuration = summary_service.get_local_ai_status() if not args.stub else {"model_filename": "STUB"}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.with_suffix(".json").write_text(json.dumps(rows, indent=2, default=str) + "\n", encoding="utf-8")
    args.output.with_suffix(".md").write_text(render_markdown(rows, configuration, args.stub), encoding="utf-8")
    ok = sum(r["status"] == "OK" for r in rows)
    print(f"\n{ok}/{len(rows)} fully OK. Report: {args.output.with_suffix('.md')}")
    return 0 if ok == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())

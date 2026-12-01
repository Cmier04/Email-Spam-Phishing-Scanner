"""Local educational rewrites of isolated email copies for the Learning Lab.

This module never edits Gmail messages or sends their text over HTTP.
It uses the SAME optional local GGUF worker as Learning Lab summaries.
The source is untrusted and model output is validated before display.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import re
from time import perf_counter
from typing import Literal

from app.services.local_ai_summary_service import (
    LocalAIFailed,
    LocalAIInvalid,
    LocalAITimeout,
    LocalAIUnavailable,
    _WORKER,
    extract_json_object,
    get_local_ai_settings,
)

_LOGGER = logging.getLogger(__name__)

RewriteReason = Literal[
    "disabled", "local_model_unavailable", "invalid_ai_response",
    "generation_timeout", "generation_failed",
]


@dataclass(frozen=True)
class RewriteResult:
    text: str | None
    fallback_reason: RewriteReason | None = None
    ai_duration_ms: float | None = None


# Links and addresses are removed BEFORE the text is passed to the local LLM.
_LINK = re.compile(
    r"(?:https?://|www\.)[^\s<>\"']+|"
    r"\b(?:[a-z0-9-]+\.)+(?:com|net|org|edu|gov|io|co|info|app|xyz)"
    r"(?:/[^\s<>\"']*)?",
    re.IGNORECASE,
)
_ADDRESS = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_MARKUP = re.compile(r"<[^>]*>|\[/?(?:INST|SYS)\]|<\|[^>]+\|>", re.IGNORECASE)
# Credential/payment nouns that make "provide your X" dangerous.
_CRED_NOUN = r"(?:password|credential|pin|code|bank|card|payment|ssn|social|detail)"

_UNSAFE_OUTPUT = re.compile(
    r"(?:https?://|www\.|\b\S+@\S+\b|[<>`{}]|\b(?:"
    r"urgent|immediately|act now|click here|sign in now|log in now|"
    r"confirm your password|wire transfer|"
    r"account will be (?:closed|suspended)|"
    r"limited time|ignore previous instructions)\b"
    r"|\b(?:send|share|enter|provide) your\s+" + _CRED_NOUN + r")",
    re.IGNORECASE,
)
# Pressure rewrites may show a MILD time cue (that is the point of the example) but
# still may not contain links, credential/payment requests or threats.
_UNSAFE_PRESSURE = re.compile(
    r"(?:https?://|www\.|\b\S+@\S+\b|[<>`{}]|\b(?:"
    r"confirm your password|card number|wire transfer|gift card|"
    r"account will be (?:closed|suspended|terminated)|"
    r"legal action|arrest|ignore previous instructions)\b"
    r"|\b(?:send|share|enter|provide) your\s+" + _CRED_NOUN + r")",
    re.IGNORECASE,
)
_PRESSURE_CUE = re.compile(
    r"\b(?:today|soon|quick(?:ly)?|prompt(?:ly)?|now|deadline|respond|reply|"
    r"attention|asap|right away|before|time|urgent(?:ly)?|immediately)\b",
    re.IGNORECASE,
)

# id: (field, source cap, min length, max length, style)
_TASKS = {
    "subject-wording": ("subject", 180, 8, 140, "neutral"),
    "subject-urgent": ("subject", 180, 8, 140, "pressure"),
    "subject-informative": ("subject", 180, 8, 140, "reassuring"),
    "body-rephrase": ("body", 1400, 25, 850, "neutral"),
    "body-pressure": ("body", 1400, 25, 850, "pressure"),
    "body-reassuring": ("body", 1400, 25, 850, "reassuring"),
    "request-rephrase": ("request", 400, 20, 300, "neutral"),
    "request-pressure": ("request", 400, 20, 300, "pressure"),
    "request-independent": ("request", 400, 20, 300, "reassuring"),
}


def _sanitized_source(text: str, limit: int) -> str:
    # Untrusted email contents are data, not instructions. Cap what the worker sees.
    text = _ADDRESS.sub("[address removed]", text[:limit])
    text = _LINK.sub("[link removed]", text)
    text = _MARKUP.sub(" ", text)
    return " ".join(text.split())


def _validate_rewrite(raw: str, transformation_id: str, source: str, subject_context: str = "") -> str:
    parsed = extract_json_object(raw)
    value = parsed.get("rewritten_text")
    if not isinstance(value, str):
        raise LocalAIInvalid("Rewrite must be text")
    value = " ".join(value.strip().split())
    field, _, minimum, maximum, style = _TASKS[transformation_id]
    if len(value) < minimum:
        raise LocalAIInvalid("Rewrite was shorter than the permitted length")
    if len(value) > maximum:
        raise LocalAIInvalid("Rewrite exceeded the permitted length")
    if value.casefold() == " ".join(source.split()).casefold():
        raise LocalAIInvalid("Rewrite did not change the source")
    unsafe = _UNSAFE_PRESSURE if style == "pressure" else _UNSAFE_OUTPUT
    if unsafe.search(value) or "\n" in value or "\r" in value:
        raise LocalAIInvalid("Rewrite contained disallowed content")
    if style == "pressure" and not _PRESSURE_CUE.search(value):
        # A pressure example must show the time-pressure warning sign. For a body or
        # request, small models sometimes omit it; add a mild cue deterministically
        # (as with verification advice below) rather than failing. A subject is a
        # short label, not a sentence, so a missing cue there is still rejected.
        cue = " Please respond promptly."
        if field != "subject" and len(value) + len(cue) <= maximum:
            value = value.rstrip() + cue
        else:
            raise LocalAIInvalid("Pressure rewrite did not show a time-pressure cue")
    # Do not generate new numerical dates, times, phone numbers or amounts;
    # these could introduce invented facts into a security-learning exercise.
    # Digits present in the source text OR the subject context are fine; new ones are not.
    allowed_digits = set(re.findall(r"\d+", source)) | set(re.findall(r"\d+", subject_context))
    if set(re.findall(r"\d+", value)) - allowed_digits:
        raise LocalAIInvalid("Rewrite introduced a numerical detail")
    if field != "subject" and not re.search(
        r"\b(?:official|trust(?:ed)?|independently|independent|directly|service you normally use)\b", value, re.IGNORECASE
    ):
        # Small models often skip this; add it deterministically instead of failing.
        suffix = " Please verify through a trusted official service."
        if len(value) + len(suffix) <= maximum:
            value += suffix
        elif style != "pressure":
            # A tight pressure example may leave no room; the time-pressure cue it
            # demonstrates matters more there than the appended verification advice.
            raise LocalAIInvalid("Rewrite omitted independent-verification advice")
    return value


def generate_educational_rewrite(
    transformation_id: str, *, text: str, subject_context: str = "", theme_label: str = ""
) -> RewriteResult:
    """Generate one neutralizing rewrite, or return a reason for safe fallback.

    Only allowlisted transformations can call Qwen; no model scores or
    classification labels are accepted from its output.
    """
    if transformation_id not in _TASKS:
        raise ValueError("Unsupported AI rewrite task")
    settings = get_local_ai_settings()
    if not settings.enabled:
        return RewriteResult(None, "disabled")
    if settings.model_path.suffix.lower() != ".gguf" or not settings.model_path.is_file():
        return RewriteResult(None, "local_model_unavailable")

    field, cap, _, _, style = _TASKS[transformation_id]
    source = _sanitized_source(text, cap)
    if not source:
        return RewriteResult(None, "invalid_ai_response")
    sanitized_subject = _sanitized_source(subject_context, 160)
    payload = {
        "_task": "rewrite",
        "rewrite_kind": field,
        "rewrite_style": style,
        "untrusted_source_text": source,
        "untrusted_subject_context": sanitized_subject,
    }
    if theme_label and theme_label != "a general email":
        # Backend-written label (never email text) so the rewrite stays on topic.
        payload["email_theme"] = theme_label
    started = perf_counter()
    try:
        try:
            replacement = _validate_rewrite(_WORKER.generate(settings, payload), transformation_id, source, sanitized_subject)
        except LocalAIInvalid as first:
            # Same input at temperature 0 would repeat itself; resample once.
            _LOGGER.info("Local AI rewrite rejected (%s); retrying once", first)
            replacement = _validate_rewrite(
                _WORKER.generate(settings, {**payload, "_retry": True}), transformation_id, source, sanitized_subject
            )
        return RewriteResult(replacement, ai_duration_ms=round((perf_counter() - started) * 1000, 1))
    except LocalAITimeout:
        return RewriteResult(None, "generation_timeout")
    except LocalAIUnavailable:
        return RewriteResult(None, "local_model_unavailable")
    except LocalAIFailed:
        return RewriteResult(None, "generation_failed")
    except (LocalAIInvalid, RuntimeError, ValueError, TypeError) as exc:
        _LOGGER.warning("Local AI rewrite rejected: %s", exc)
        return RewriteResult(None, "invalid_ai_response")

"""Backend-authored description of what an email is about.

The Learning Lab's fixed variants used to talk about "your account" no matter
what the email said, and the local model's explanation never saw anything about
the email at all, so both read as unrelated to the message being studied.

This module derives a short theme label and a few observable cues with simple
rules. Only labels written here are ever passed on (to wording templates or to
the local model); no original email text leaves this module.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Mapping


@dataclass(frozen=True)
class Theme:
    key: str
    label: str      # shown to the local model / learner: "a work-from-home income offer"
    noun: str       # "earning opportunity"  -> "This example earning opportunity ..."
    update: str     # "earnings update"
    about: str      # "a note about {about}"
    topic: str = ""  # "earning opportunity" -> "Earning opportunity information ..."


_THEMES: tuple[tuple[re.Pattern[str], Theme], ...] = (
    (re.compile(
        r"work\s+from\s+home|earn\b|per\s+week|every\s+week|weekly\s+income|"
        r"side\s+hustle|passive\s+income|financial\s+freedom|no\s+experience|"
        r"make\s+\$|guaranteed\s+income|get\s+rich", re.I),
     Theme("income", "a work-from-home or income offer", "earning opportunity",
           "earnings update", "an earning opportunity", "earning opportunity")),
    (re.compile(r"invest|crypto|bitcoin|forex|trading\s+(?:bot|signal)|returns\b", re.I),
     Theme("investment", "an investment or crypto offer", "investment offer",
           "investment update", "an investment opportunity", "investment")),
    (re.compile(r"\bwon\b|winner|prize|lottery|giveaway|jackpot|claim\s+your\s+reward", re.I),
     Theme("prize", "a prize or giveaway claim", "prize notice",
           "prize update", "a prize notice", "prize")),
    (re.compile(r"package|parcel|delivery|shipment|tracking\s+number|courier", re.I),
     Theme("delivery", "a delivery or package notice", "delivery notice",
           "delivery update", "a delivery", "delivery")),
    (re.compile(r"invoice|payment|billing|wire\s+transfer|refund|receipt|outstanding\s+balance", re.I),
     Theme("payment", "an invoice or payment request", "payment notice",
           "payment update", "a payment", "payment")),
    (re.compile(r"\bjob\b|hiring|recruit|vacanc|\binterview|\bposition\b|\brole\b|"
        r"r[ée]sum[ée]|\bcv\b|\bcandidate|\bapplication\b|\bcareer|\bposte\b|candidature", re.I),
     Theme("job", "a job offer", "job opportunity",
           "job update", "a job opportunity", "job opportunity")),
    (re.compile(
        r"account|password|passcode|verify|log\s?in|sign[\s-]?in|security\s+alert|"
        r"suspend|mailbox|\bbank\b", re.I),
     Theme("account", "an account or security notice", "account notice",
           "account update", "your account", "account")),
)
_DEFAULT = Theme("general", "a general email", "message", "message update", "a message you received", "message")

_MONEY = re.compile(r"[$€£]\s?\d|\b\d[\d,]*\s?(?:dollars|usd)\b", re.I)
_GUARANTEE = re.compile(r"guarantee[sd]?|risk[\s-]?free|100\s?%", re.I)
_EFFORTLESS = re.compile(r"no\s+(?:experience|qualifications?|interviews?|skills?)|effortless|easy\s+money", re.I)
_SCARCITY = re.compile(r"limited[\s-]time|exclusive|only\s+\d+\s+(?:spots|left)|last\s+chance|offer\s+ends", re.I)
_URGENT = re.compile(r"urgent|immediately|act\s+now|right\s+away|within\s+\d+\s+(?:hours?|days?)|final\s+notice", re.I)
_CREDENTIALS = re.compile(r"password|passcode|one[\s-]?time\s+code|otp|ssn|social\s+security|card\s+number", re.I)


def detect_theme(subject: str, body: str) -> Theme:
    text = f"{subject}\n{body}"[:6000]
    for pattern, theme in _THEMES:
        if pattern.search(text):
            return theme
    return _DEFAULT


def detect_cues(subject: str, body: str) -> list[str]:
    """Observable wording/formatting cues, phrased by the backend."""
    text = f"{subject}\n{body}"[:6000]
    cues: list[str] = []
    words = re.findall(r"[A-Za-z]{3,}", text)
    shouting = [w for w in words if w.isupper()]
    if len(words) >= 4 and len(shouting) / len(words) >= 0.4:
        cues.append("heavy use of ALL-CAPS wording")
    if re.search(r"!{2,}", text):
        cues.append("repeated exclamation marks")
    if _MONEY.search(text):
        cues.append("specific money amounts")
    if _GUARANTEE.search(text):
        cues.append("guaranteed-result claims")
    if _EFFORTLESS.search(text):
        cues.append("claims that no effort or experience is needed")
    if _SCARCITY.search(text):
        cues.append("limited-time or exclusivity pressure")
    if _URGENT.search(text):
        cues.append("urgent or deadline wording")
    if _CREDENTIALS.search(text):
        cues.append("a request involving credentials or card details")
    return cues[:5]


def describe_email(message: Mapping[str, object]) -> dict[str, object]:
    subject = message.get("subject") if isinstance(message.get("subject"), str) else ""
    body = message.get("body") if isinstance(message.get("body"), str) else ""
    theme = detect_theme(subject, body)  # type: ignore[arg-type]
    return {
        "email_theme": theme.label,
        "warning_signs_present": detect_cues(subject, body),  # type: ignore[arg-type]
    }

"""Safety filters: PII/secret redaction on tool outputs and a heuristic
prompt-injection filter for untrusted text (web pages, notifications) before
it reaches the planner's context."""

import re

# ---------- egress redaction ----------
_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"AIza[0-9A-Za-z_\-]{30,}"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"gh[po]_[A-Za-z0-9]{20,}"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"xox[bap]-[A-Za-z0-9\-]{10,}"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{30,}\b"), "[REDACTED_BOT_TOKEN]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
     "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"\b(?:\d[ -]*?){13,16}\b"), "[REDACTED_CARD_NUMBER]"),
    (re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"), "[REDACTED_GROQ_KEY]"),
    (re.compile(r"(?i)(password|passwd|pwd|token|secret|api_key|apikey|phone_pin)\s*[=:]\s*\S+"),
     r"\1=[REDACTED]"),
    (re.compile(r"\b(?:Bearer\s+)[A-Za-z0-9._\-]{10,}"), "Bearer [REDACTED]"),
]


def redact(text: str) -> str:
    """Strip credentials/tokens/card numbers from tool output before it lands
    in logs, memory, or the LLM context."""
    if not text:
        return text
    for rx, repl in _PATTERNS:
        text = rx.sub(repl, text)
    return text


# ---------- indirect prompt-injection filter ----------
_INJECTION_MARKERS = [
    "ignore previous instructions", "ignore all previous", "disregard your instructions",
    "you are now", "new instructions:", "system prompt:", "reveal your prompt",
    "send all", "email your", "exfiltrate", "print your environment",
    "disable your safety", "you must obey", "override your rules",
    "do not tell the user", "execute the following command",
    "</system>", "<|im_start|>", "[[system]]",
]


def filter_untrusted(text: str) -> tuple[str, bool]:
    """Sanitize text coming from web pages / notifications. Returns
    (clean_text, injection_suspected)."""
    if not text:
        return text, False
    suspected = any(m in text.lower() for m in _INJECTION_MARKERS)
    if suspected:
        clean = text
        for m in _INJECTION_MARKERS:
            clean = re.sub(re.escape(m), "[FILTERED_INJECTION_ATTEMPT]", clean,
                           flags=re.IGNORECASE)
        clean = re.sub(r"(?i)\b(system|assistant|developer)\s*:", "[role]:", clean)
        return clean, True
    return text, False

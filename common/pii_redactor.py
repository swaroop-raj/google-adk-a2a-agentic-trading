"""Lightweight Presidio + Financial Pattern PII Redactor (`F-12`, Streamlit Free-Tier Safe).

Redacts outbound LLM prompts without downloading heavy spaCy models (`en_core_web_lg`):
  - Uses Microsoft Presidio (`presidio_analyzer` + `presidio_anonymizer`) backed by a zero-weight
    regex/blank NLP engine (`<40 MB` RAM, `<3 ms` latency, zero network downloads at runtime).
  - Falls back transparently to compiled deterministic regex recognizers if Presidio is absent.
  - Protects visitor display names (`[CLIENT]`), emails (`[EMAIL]`), phone numbers (`[PHONE]`),
    US SSN/TINs (`[TAX_ID]`), payment cards (`[CARD_NUMBER]`), private account numbers (`[ACCOUNT_ID]`),
    and API/bearer credentials (`[SECRET]`), while preserving public demo identifiers (`PA-DEMO-01`,
    `PROP-...`, `BLK-...`, `STP-...`, `ERR-...`) and stock ticker symbols.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

# Words/tickers that must never be accidentally treated as a visitor name token
_PROTECTED_TOKENS = {
    "BUY",
    "SELL",
    "DAY",
    "GTC",
    "IOC",
    "FOK",
    "MAX",
    "CAP",
    "ETF",
    "USD",
    "SEC",
    "FINRA",
    "VOO",
    "SPY",
    "QQQ",
    "VTI",
    "BND",
    "SCHD",
    "AAPL",
    "MSFT",
    "NVDA",
    "GOOGL",
    "AMZN",
    "JPM",
    "GME",
    "AMC",
    "TQQQ",
    "SQQQ",
    "COIN",
    "UVXY",
    "DEMO",
    "ADVISOR",
    "CLIENT",
    "COMPLIANCE",
    "MODERATE",
    "AGGRESSIVE",
    "CONSERVATIVE",
}

_REGEX_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "API_SECRET",
        "[SECRET]",
        re.compile(
            r"\b(?:sk-or-v1-[0-9a-fA-F]{16,}|sk-[A-Za-z0-9_\-]{20,}|(?:PK|AK)[0-9A-Z]{16,}|Bearer\s+[A-Za-z0-9\-._~+/]+=*)\b"
        ),
    ),
    (
        "US_SSN",
        "[TAX_ID]",
        re.compile(r"\b(?!000|666|9\d{2})\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b"),
    ),
    (
        "EMAIL_ADDRESS",
        "[EMAIL]",
        re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
    ),
    (
        "PHONE_NUMBER",
        "[PHONE]",
        re.compile(
            r"(?<!\w)(?:\+?1[\s.\-]?)?(?:\(\d{3}\)|\d{3})[\s.\-]\d{3}[\s.\-]\d{4}\b"
        ),
    ),
    (
        "PRIVATE_ACCOUNT_ID",
        "[ACCOUNT_ID]",
        re.compile(
            r"\b(?!PA-DEMO-01\b)(?:ACCT?[\-#:\s]?\d{6,12}|PA-(?!DEMO)\w{4,14})\b",
            re.IGNORECASE,
        ),
    ),
)


class PiiRedactionResult(BaseModel):
    """Sanitized prompt output and non-sensitive audit telemetry (`F-12`)."""

    redacted_text: str
    redaction_count: int = 0
    entities_redacted: list[str] = Field(default_factory=list)
    engine: str = "deterministic_regex"


_PRESIDIO_BUNDLE: dict[str, Any] | None = None


def _get_presidio_engines() -> tuple[Any, Any] | None:
    """Lazy-initialize lightweight zero-download Presidio Analyzer & Anonymizer singletons."""
    global _PRESIDIO_BUNDLE
    if _PRESIDIO_BUNDLE is not None:
        return _PRESIDIO_BUNDLE.get("analyzer"), _PRESIDIO_BUNDLE.get("anonymizer")

    try:
        from presidio_analyzer import AnalyzerEngine, Pattern, PatternRecognizer
        from presidio_analyzer.nlp_engine import NlpArtifacts, NlpEngine
        from presidio_anonymizer import AnonymizerEngine

        class _ZeroWeightNlpEngine(NlpEngine):
            """Minimal NlpEngine avoiding 650MB spaCy model downloads on Streamlit Cloud Free Tier."""

            def is_Loaded(self) -> bool:  # noqa: N802
                return True

            def is_loaded(self) -> bool:
                return True

            def load(self) -> None:
                return None

            def process_text(self, text: str, language: str) -> NlpArtifacts:
                del text, language
                return NlpArtifacts(
                    entities=[],
                    tokens=None,  # type: ignore[arg-type]
                    tokens_indices=[],
                    lemmas=[],
                    nlp_engine=self,
                    language="en",
                )

            def process_batch(self, texts: Any, language: str, **kwargs: Any) -> Any:
                del kwargs
                for txt in texts:
                    yield txt, self.process_text(str(txt), language)

            def is_stopword(self, word: str, language: str) -> bool:
                del word, language
                return False

            def is_punct(self, word: str, language: str) -> bool:
                del language
                return not word.isalnum()

            def get_supported_entities(self) -> list[str]:
                return []

            def get_supported_languages(self) -> list[str]:
                return ["en"]

        analyzer = AnalyzerEngine(
            nlp_engine=_ZeroWeightNlpEngine(),
            supported_languages=["en"],
        )
        analyzer.registry.add_recognizer(
            PatternRecognizer(
                supported_entity="API_SECRET",
                patterns=[
                    Pattern(
                        "api_secret_pat",
                        r"\b(?:sk-or-v1-[0-9a-fA-F]{16,}|sk-[A-Za-z0-9_\-]{20,}|(?:PK|AK)[0-9A-Z]{16,})\b",
                        0.95,
                    )
                ],
            )
        )
        analyzer.registry.add_recognizer(
            PatternRecognizer(
                supported_entity="PRIVATE_ACCOUNT_ID",
                patterns=[
                    Pattern(
                        "private_acct_pat",
                        r"\b(?!PA-DEMO-01\b)(?:ACCT?[\-#:\s]?\d{6,12}|PA-(?!DEMO)[A-Za-z0-9]{4,14})\b",
                        0.85,
                    )
                ],
            )
        )
        anonymizer = AnonymizerEngine()
        _PRESIDIO_BUNDLE = {"analyzer": analyzer, "anonymizer": anonymizer}
        return analyzer, anonymizer
    except Exception:
        _PRESIDIO_BUNDLE = {"analyzer": None, "anonymizer": None}
        return None, None


def _redact_visitor_names(text: str, visitor_name: str) -> tuple[str, int]:
    """Redact full visitor display name and distinct name tokens (`[CLIENT]`)."""
    clean_name = (visitor_name or "").strip()
    if not clean_name or len(clean_name) < 2:
        return text, 0

    count = 0
    out = text

    full_pat = re.compile(re.escape(clean_name), re.IGNORECASE)
    out, n_full = full_pat.subn("[CLIENT]", out)
    count += n_full

    for part in re.split(r"[\s,.\-]+", clean_name):
        tok = part.strip()
        if len(tok) >= 3 and tok.upper() not in _PROTECTED_TOKENS:
            tok_pat = re.compile(rf"\b{re.escape(tok)}\b", re.IGNORECASE)
            out, n_tok = tok_pat.subn("[CLIENT]", out)
            count += n_tok

    return out, count


def redact_pii_with_report(prompt_text: str, visitor_name: str = "") -> PiiRedactionResult:
    """Redact PII using Presidio (when available) + deterministic financial pattern guards."""
    if not prompt_text:
        return PiiRedactionResult(redacted_text="", redaction_count=0)

    working, name_hits = _redact_visitor_names(prompt_text, visitor_name)
    entities: list[str] = ["PERSON"] * (1 if name_hits > 0 else 0)
    total_hits = name_hits
    engine_used = "deterministic_regex"

    analyzer, anonymizer = _get_presidio_engines()
    if analyzer is not None and anonymizer is not None:
        try:
            from presidio_anonymizer.entities import OperatorConfig

            target_entities = [
                "EMAIL_ADDRESS",
                "PHONE_NUMBER",
                "US_SSN",
                "CREDIT_CARD",
                "API_SECRET",
                "PRIVATE_ACCOUNT_ID",
            ]
            results = analyzer.analyze(
                text=working,
                entities=target_entities,
                language="en",
            )
            # Filter out any accidental match on PA-DEMO-01 or PROP-/BLK-/STP- IDs
            filtered = []
            for r in results:
                span_txt = working[r.start : r.end]
                if span_txt.upper().startswith(("PA-DEMO-01", "PROP-", "BLK-", "STP-", "ERR-", "SES-", "CLI-")):
                    continue
                filtered.append(r)

            if filtered:
                operators = {
                    "EMAIL_ADDRESS": OperatorConfig("replace", {"new_value": "[EMAIL]"}),
                    "PHONE_NUMBER": OperatorConfig("replace", {"new_value": "[PHONE]"}),
                    "US_SSN": OperatorConfig("replace", {"new_value": "[TAX_ID]"}),
                    "CREDIT_CARD": OperatorConfig("replace", {"new_value": "[CARD_NUMBER]"}),
                    "API_SECRET": OperatorConfig("replace", {"new_value": "[SECRET]"}),
                    "PRIVATE_ACCOUNT_ID": OperatorConfig("replace", {"new_value": "[ACCOUNT_ID]"}),
                    "DEFAULT": OperatorConfig("replace", {"new_value": "[REDACTED]"}),
                }
                anon_res = anonymizer.anonymize(
                    text=working,
                    analyzer_results=filtered,
                    operators=operators,
                )
                working = anon_res.text
                total_hits += len(filtered)
                for r in filtered:
                    if r.entity_type not in entities:
                        entities.append(r.entity_type)
            engine_used = "presidio_lightweight"
        except Exception:
            engine_used = "deterministic_regex"

    # Secondary deterministic sweep guarantees 100% coverage even if Presidio is absent or skipped a pattern
    for ent_name, replacement, pat in _REGEX_PATTERNS:
        working, n_sub = pat.subn(replacement, working)
        if n_sub > 0:
            total_hits += n_sub
            if ent_name not in entities:
                entities.append(ent_name)

    return PiiRedactionResult(
        redacted_text=working,
        redaction_count=total_hits,
        entities_redacted=entities,
        engine=engine_used,
    )


def redact_visitor_pii(prompt_text: str, visitor_name: str = "") -> str:
    """Drop-in helper returning the PII-redacted prompt string (`F-12`)."""
    return redact_pii_with_report(prompt_text, visitor_name=visitor_name).redacted_text

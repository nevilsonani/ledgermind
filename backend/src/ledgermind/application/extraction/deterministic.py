"""Deterministic invoice extraction.

A real, rule-based parser that pulls structured fields out of invoice text --
no model required. It exists for three reasons:

1. **It makes the platform usable with zero AI spend.** Most invoice documents
   are highly templated; a good rule-based pass handles the common shapes.
2. **It is the ground floor under the LLM.** When a model *is* configured, its
   output is reconciled against this parser (see ``service.py``); agreement
   raises confidence, disagreement lowers it and routes to a human. That cross
   check is what keeps a hallucinated total from being paid.
3. **It is deterministic and auditable** -- the same document always yields the
   same fields, which a financial auditor can re-run.

Every field carries a confidence derived from *how* it was found: an explicitly
labelled "Invoice Number: X" is high confidence; a bare number guessed from
position is low and will be sent for human review.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from ledgermind.core.money import Money, minor_units
from ledgermind.domain.invoices.models import ExtractionField, ExtractionResult, InvoiceLine

# --------------------------------------------------------------------------- #
# Patterns
# --------------------------------------------------------------------------- #
_LABEL = r"[ \t]*[:#]?[ \t]*"
_AMOUNT = r"(-?[$£€₹]?\s?[\d,]+(?:\.\d{1,2})?)"

# NOTE: these use [ \t]* (never \s*) between the label and the value, so a
# pattern cannot jump a newline and capture the *next* line's label word --
# e.g. a standalone "INVOICE" heading followed by "Invoice Number: INV-1".
# The bare-token fallbacks are deliberately case-SENSITIVE: a case-insensitive
# \b(PO...) happily matches inside "Portland".
_INVOICE_NO = [
    re.compile(rf"\binvoice[ \t]*(?:number|no\.?|num|#)?{_LABEL}([A-Za-z0-9][A-Za-z0-9\-/_]{{2,30}})\b", re.I),
    re.compile(r"\b(INV[-/]?[A-Z0-9][A-Z0-9\-]{2,20})\b"),
]
_PO_NO = [
    re.compile(rf"\b(?:purchase[ \t]*order|p\.?o\.?)[ \t]*(?:number|no\.?|num|#)?{_LABEL}([A-Za-z0-9][A-Za-z0-9\-/_]{{2,30}})\b", re.I),
    re.compile(r"\b(PO[-/]?[0-9][A-Z0-9\-]{1,20})\b"),
]

# Words that are labels, not identifiers -- never accept them as a value.
_LABEL_WORDS = frozenset({
    "invoice", "number", "no", "num", "date", "due", "total", "order", "purchase",
    "bill", "billed", "from", "to", "terms", "net", "amount", "payment", "ref", "reference",
})


def _looks_like_identifier(value: str) -> bool:
    """Reject label words and pure prose; a real document number contains a digit."""
    if not value:
        return False
    if value.strip().lower() in _LABEL_WORDS:
        return False
    return any(ch.isdigit() for ch in value)


_TOTAL = [
    re.compile(rf"\b(?:amount\s+due|total\s+due|balance\s+due|grand\s+total|invoice\s+total)\b{_LABEL}{_AMOUNT}", re.I),
    re.compile(rf"\btotal\b{_LABEL}{_AMOUNT}", re.I),
]
_SUBTOTAL = [re.compile(rf"\b(?:sub\s*-?\s*total|net\s+amount)\b{_LABEL}{_AMOUNT}", re.I)]
_TAX = [re.compile(rf"\b(?:tax|vat|gst|sales\s+tax)\b(?:\s*\([^)]*\))?{_LABEL}{_AMOUNT}", re.I)]
_INVOICE_DATE = [
    re.compile(rf"\b(?:invoice\s+date|date\s+of\s+issue|issued?(?:\s+on)?|bill\s+date)\b{_LABEL}([A-Za-z0-9 ,/\-\.]{{6,24}})", re.I),
]
_DUE_DATE = [
    re.compile(rf"\b(?:due\s+date|payment\s+due|due\s+on)\b{_LABEL}([A-Za-z0-9 ,/\-\.]{{6,24}})", re.I),
]
_TERMS = [re.compile(r"\b(?:terms|payment\s+terms)\b[: \t]*net[ \t]*(\d{1,3})\b", re.I)]
_VENDOR = [
    re.compile(r"^\s*(?:from|vendor|supplier|bill(?:ed)?\s+from|remit\s+to)\s*[:\-]\s*(.+)$", re.I | re.M),
]
# Presence of a "Bill To" / "Billed To" block addressed to someone else means the
# letterhead at the top is the supplier, which makes the header-line fallback a
# much safer guess.
_BILL_TO = re.compile(r"\bbill(?:ed)?\s*to\b", re.I)
_CURRENCY_SYMBOL = {"$": "USD", "£": "GBP", "€": "EUR", "₹": "INR"}
_CURRENCY_CODE = re.compile(r"\b(USD|EUR|GBP|INR|CAD|AUD|JPY|CHF)\b")

_DATE_FORMATS = (
    "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%m-%d-%Y",
    "%d %B %Y", "%d %b %Y", "%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y",
    "%d.%m.%Y", "%Y/%m/%d",
)

# A line-item row: description ... qty ... unit price ... amount
_LINE_ROW = re.compile(
    rf"^\s*(?P<desc>.+?)\s{{2,}}(?P<qty>\d+(?:\.\d+)?)\s+{_AMOUNT}\s+{_AMOUNT}\s*$",
    re.M,
)


@dataclass(frozen=True, slots=True)
class ParsedInvoice:
    fields: dict[str, ExtractionField]
    lines: list[InvoiceLine]
    currency: str
    reasons: tuple[str, ...]

    @property
    def confidence(self) -> float:
        if not self.fields:
            return 0.0
        # Weight the fields that actually gate a payment decision.
        weights = {"invoice_number": 2.0, "total": 3.0, "invoice_date": 1.5, "vendor_name": 1.5,
                   "po_number": 1.0, "subtotal": 0.5, "tax": 0.5, "due_date": 0.5}
        num = sum(weights.get(k, 0.5) * f.confidence for k, f in self.fields.items())
        den = sum(weights.get(k, 0.5) for k in ("invoice_number", "total", "invoice_date", "vendor_name"))
        den += sum(weights.get(k, 0.5) for k in self.fields if k not in ("invoice_number", "total", "invoice_date", "vendor_name"))
        return round(min(1.0, num / den), 4) if den else 0.0


def detect_currency(text: str) -> str:
    code = _CURRENCY_CODE.search(text)
    if code:
        return code.group(1).upper()
    for symbol, cur in _CURRENCY_SYMBOL.items():
        if symbol in text:
            return cur
    return "USD"


def parse_amount(raw: str, currency: str) -> Money | None:
    cleaned = re.sub(r"[^\d.\-]", "", raw or "")
    if not cleaned or cleaned in ("-", "."):
        return None
    try:
        return Money.from_major(cleaned, currency)
    except Exception:  # noqa: BLE001 - malformed numeral
        return None


def parse_date(raw: str) -> date | None:
    cleaned = (raw or "").strip().strip(".,").strip()
    cleaned = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", cleaned, flags=re.I)
    cleaned = re.sub(r"\s+", " ", cleaned)
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _search(
    patterns: list[re.Pattern[str]],
    text: str,
    *,
    validator: "Callable[[str], bool] | None" = None,
) -> tuple[str | None, float]:
    """Return (value, confidence). Earlier patterns are more explicit => higher confidence.

    When a ``validator`` is given, a match that fails it is skipped and the
    search continues -- so a pattern that latched onto a label word keeps
    looking for the real value instead of returning nonsense.
    """
    for index, pattern in enumerate(patterns):
        for match in pattern.finditer(text):
            value = match.group(1).strip()
            if validator is not None and not validator(value):
                continue
            return value, 0.95 if index == 0 else 0.75
    return None, 0.0


def extract_invoice_text(text: str) -> ParsedInvoice:
    """Parse invoice text into fields + line items. Pure and deterministic."""
    fields: dict[str, ExtractionField] = {}
    reasons: list[str] = []
    currency = detect_currency(text)

    def put(name: str, value: str | None, confidence: float) -> None:
        if value:
            fields[name] = ExtractionField(value=value, confidence=confidence, source="rule")

    inv_no, c = _search(_INVOICE_NO, text, validator=_looks_like_identifier)
    put("invoice_number", inv_no, c)
    if not inv_no:
        reasons.append("invoice number not found")

    po_no, c = _search(_PO_NO, text, validator=_looks_like_identifier)
    put("po_number", po_no, c)

    total_raw, c_total = _search(_TOTAL, text)
    total = parse_amount(total_raw, currency) if total_raw else None
    if total is not None:
        put("total", str(total.major), c_total)
    else:
        reasons.append("invoice total not found")

    sub_raw, c_sub = _search(_SUBTOTAL, text)
    subtotal = parse_amount(sub_raw, currency) if sub_raw else None
    if subtotal is not None:
        put("subtotal", str(subtotal.major), c_sub)

    tax_raw, c_tax = _search(_TAX, text)
    tax = parse_amount(tax_raw, currency) if tax_raw else None
    if tax is not None:
        put("tax", str(tax.major), c_tax)

    inv_date_raw, c_date = _search(_INVOICE_DATE, text)
    inv_date = parse_date(inv_date_raw) if inv_date_raw else None
    if inv_date:
        put("invoice_date", inv_date.isoformat(), c_date)
    else:
        reasons.append("invoice date not found")

    due_raw, c_due = _search(_DUE_DATE, text)
    due_date = parse_date(due_raw) if due_raw else None
    if due_date:
        put("due_date", due_date.isoformat(), c_due)

    terms, c_terms = _search(_TERMS, text)
    if terms:
        put("payment_terms_days", terms, c_terms)

    vendor, c_vendor = _search(_VENDOR, text)
    if not vendor:
        # Fall back to the first non-empty line, which on most invoices is the
        # supplier's letterhead -- but mark it low confidence, because it is a
        # guess and a wrong vendor means paying the wrong company.
        first = next((ln.strip() for ln in text.splitlines() if ln.strip()), None)
        if first and len(first) < 80:
            # If the document also addresses a *different* party as "Bill To",
            # the letterhead is almost certainly the supplier.
            has_bill_to = _BILL_TO.search(text) is not None
            vendor, c_vendor = first, (0.70 if has_bill_to else 0.45)
            if not has_bill_to:
                reasons.append("vendor inferred from document header (low confidence)")
    put("vendor_name", vendor, c_vendor)

    lines = _extract_lines(text, currency)
    if not lines:
        reasons.append("no line items parsed")

    # Cross-check: do the parsed lines reconcile to the parsed total?
    if lines and total is not None:
        line_sum = Money.zero(currency)
        for line in lines:
            line_sum = line_sum + line.amount
        target = subtotal if subtotal is not None else total
        if not line_sum.within(target, abs_tol=Money(max(2, len(lines)), currency)):
            reasons.append(f"line items ({line_sum}) do not reconcile to {('subtotal' if subtotal else 'total')} ({target})")

    return ParsedInvoice(fields=fields, lines=lines, currency=currency, reasons=tuple(reasons))


def _extract_lines(text: str, currency: str) -> list[InvoiceLine]:
    lines: list[InvoiceLine] = []
    for index, match in enumerate(_LINE_ROW.finditer(text), start=1):
        desc = match.group("desc").strip()
        # Skip summary rows that look like totals rather than items.
        if re.match(r"^(sub\s*-?\s*total|total|tax|vat|gst|balance|amount\s+due)\b", desc, re.I):
            continue
        try:
            qty = float(match.group("qty"))
        except ValueError:
            continue
        unit = parse_amount(match.group(3), currency)
        amount = parse_amount(match.group(4), currency)
        if unit is None or amount is None:
            continue
        lines.append(InvoiceLine(line_no=index, description=desc, quantity=qty,
                                 unit_price=unit, amount=amount))
    return lines


def to_extraction_result(parsed: ParsedInvoice, *, model: str = "offline-rules") -> ExtractionResult:
    return ExtractionResult(
        fields=parsed.fields,
        overall_confidence=parsed.confidence,
        model=model,
        needs_review_reasons=parsed.reasons,
    )

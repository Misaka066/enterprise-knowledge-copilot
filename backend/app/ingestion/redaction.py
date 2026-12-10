"""Local deterministic PII detection and stable in-document redaction.

A redaction allowlist (Q-01) names corporate contact details that are not
personal information: company email domains, internal networks, service
phone numbers and shared service accounts. Values on it are kept verbatim;
everything else is still replaced before it reaches chunks, providers, logs
or audit. Names and addresses are never allowlisted.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import hashlib
import ipaddress
import json
import re
from typing import Any

from app.ingestion.base import Block, ParsedDocument

# v2: allowlist support, card numbers need card context, no trailing separator.
POLICY_VERSION = "pii-local-v2"

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("EMAIL", re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+(?![\w.-])")),
    (
        "PHONE",
        re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)"),
    ),
    (
        "ID_CARD",
        re.compile(r"(?<!\d)\d{17}[\dXx](?![\dXx])"),
    ),
    (
        "BANK_CARD",
        re.compile(r"(?<!\d)\d(?:[ -]?\d){14,18}(?!\d)"),
    ),
    (
        "IP_ADDRESS",
        re.compile(
            r"(?<![\d.])(?:25[0-5]|2[0-4]\d|1?\d?\d)"
            r"(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}(?![\d.])"
        ),
    ),
    (
        "ACCOUNT",
        re.compile(
            r"(?i)(?P<label>账号|账户|account(?:\s+id)?)[：:\s]+"
            r"(?P<value>[A-Za-z0-9][A-Za-z0-9_.-]{5,31})"
        ),
    ),
    (
        "NAME",
        re.compile(r"(?P<label>姓名|联系人)[：:\s]+(?P<value>[\u3400-\u9fff·]{2,12})"),
    ),
    (
        "ADDRESS",
        re.compile(
            r"(?P<label>地址|住址|收货地址)[：:\s]+"
            r"(?P<value>[\u3400-\u9fffA-Za-z0-9\-号室栋单元路街区县市省]{4,80})"
        ),
    ),
)
_CONTEXT_REVIEW_TYPES = {"NAME", "ADDRESS"}
# A Luhn-valid number is only a card number when card wording is nearby;
# purchase orders and ticket numbers pass the checksum by chance.
_CARD_CONTEXT = re.compile(
    r"(?i)卡|银行|银联|信用|借记|储蓄|开户|card|visa|mastercard|amex|unionpay"
)
_CARD_CONTEXT_WINDOW = 16

ALLOWLIST_KEYS = ("email_domains", "ip_cidrs", "phone_numbers", "service_accounts")
MAX_ALLOWLIST_ENTRIES = 100
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_SERVICE_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@-]{1,63}$")


class AllowlistError(ValueError):
    def __init__(self, key: str, value: str) -> None:
        self.key = key
        self.value = value
        super().__init__(f"invalid {key} entry")


def _phone_digits(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    if len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    return digits


def _normalize_entry(key: str, raw: Any) -> str:
    value = str(raw or "").strip()
    if key == "email_domains":
        domain = value.lstrip("@").rstrip(".").lower()
        if not _DOMAIN_RE.fullmatch(domain):
            raise AllowlistError(key, value)
        return domain
    if key == "ip_cidrs":
        try:
            network = ipaddress.ip_network(value, strict=False)
        except ValueError as exc:
            raise AllowlistError(key, value) from exc
        if network.version != 4:
            # Only IPv4 addresses are detected; an IPv6 entry would never match.
            raise AllowlistError(key, value)
        return str(network)
    if key == "phone_numbers":
        digits = _phone_digits(value)
        if not 5 <= len(digits) <= 20:
            raise AllowlistError(key, value)
        return digits
    if not _SERVICE_ACCOUNT_RE.fullmatch(value):
        raise AllowlistError(key, value)
    return value


def normalize_allowlist(value: Mapping[str, Any] | None, *, strict: bool = True) -> dict[str, list[str]]:
    """Canonical allowlist: every key present, entries normalized, sorted, unique.

    ``strict`` rejects invalid entries (API input); otherwise they are dropped
    so a stored value written by an older rule never breaks ingestion.
    """

    result: dict[str, list[str]] = {key: [] for key in ALLOWLIST_KEYS}
    if not isinstance(value, Mapping):
        return result
    for key in value:
        if key not in ALLOWLIST_KEYS and strict:
            raise AllowlistError(str(key), "")
    for key in ALLOWLIST_KEYS:
        entries = value.get(key) or []
        if isinstance(entries, str) or not isinstance(entries, Iterable):
            if strict:
                raise AllowlistError(key, str(entries))
            continue
        normalized: set[str] = set()
        for entry in entries:
            if not str(entry or "").strip():
                continue
            try:
                normalized.add(_normalize_entry(key, entry))
            except AllowlistError:
                if strict:
                    raise
        if strict and len(normalized) > MAX_ALLOWLIST_ENTRIES:
            raise AllowlistError(key, f"more than {MAX_ALLOWLIST_ENTRIES} entries")
        result[key] = sorted(normalized)
    return result


@dataclass(frozen=True)
class RedactionAllowlist:
    email_domains: tuple[str, ...] = ()
    ip_networks: tuple[ipaddress.IPv4Network, ...] = ()
    phone_numbers: frozenset[str] = frozenset()
    service_accounts: frozenset[str] = frozenset()
    _canonical: tuple[tuple[str, tuple[str, ...]], ...] = field(default=(), compare=False, repr=False)

    @classmethod
    def from_mappings(cls, *values: Mapping[str, Any] | None) -> "RedactionAllowlist":
        """Union of several allowlists, e.g. the platform default and one knowledge base."""

        merged: dict[str, set[str]] = {key: set() for key in ALLOWLIST_KEYS}
        for value in values:
            for key, entries in normalize_allowlist(value, strict=False).items():
                merged[key].update(entries)
        canonical = tuple((key, tuple(sorted(merged[key]))) for key in ALLOWLIST_KEYS)
        return cls(
            email_domains=tuple(sorted(merged["email_domains"])),
            ip_networks=tuple(ipaddress.IPv4Network(item) for item in sorted(merged["ip_cidrs"])),
            phone_numbers=frozenset(merged["phone_numbers"]),
            service_accounts=frozenset(item.casefold() for item in merged["service_accounts"]),
            _canonical=canonical,
        )

    def __bool__(self) -> bool:
        return bool(self.email_domains or self.ip_networks or self.phone_numbers or self.service_accounts)

    def digest(self) -> str:
        """Stable identity for ingestion fingerprints; empty when nothing is allowlisted."""

        if not self:
            return ""
        payload = json.dumps(dict(self._canonical), ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def allows(self, kind: str, raw: str) -> bool:
        if kind == "EMAIL":
            domain = raw.rsplit("@", 1)[-1].lower()
            return any(domain == item or domain.endswith("." + item) for item in self.email_domains)
        if kind == "IP_ADDRESS":
            try:
                address = ipaddress.IPv4Address(raw)
            except ValueError:
                return False
            return any(address in network for network in self.ip_networks)
        if kind == "PHONE":
            return _phone_digits(raw) in self.phone_numbers
        if kind == "ACCOUNT":
            return raw.casefold() in self.service_accounts
        return False


EMPTY_ALLOWLIST = RedactionAllowlist()


@dataclass(frozen=True)
class RedactionReport:
    status: str
    counts: dict[str, int]
    redacted_values: int
    allowlisted: dict[str, int] = field(default_factory=dict)
    allowlist_sha256: str = ""

    def as_metadata(self) -> dict:
        metadata = {
            "policy_version": POLICY_VERSION,
            "status": self.status,
            "counts": dict(sorted(self.counts.items())),
            "redacted_values": self.redacted_values,
        }
        if self.allowlist_sha256:
            metadata["allowlist_sha256"] = self.allowlist_sha256
            metadata["allowlisted"] = dict(sorted(self.allowlisted.items()))
        return metadata


def _valid_luhn(value: str) -> bool:
    digits = [int(char) for char in value if char.isdigit()]
    if not 16 <= len(digits) <= 19:
        return False
    checksum = 0
    parity = len(digits) % 2
    for index, digit in enumerate(digits):
        if index % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        checksum += digit
    return checksum % 10 == 0


def _valid_cn_id(value: str) -> bool:
    value = value.upper()
    if not re.fullmatch(r"\d{17}[\dX]", value):
        return False
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    checks = "10X98765432"
    return checks[sum(int(digit) * weight for digit, weight in zip(value[:17], weights)) % 11] == value[-1]


def _card_context(match: re.Match[str]) -> bool:
    text = match.string
    start, end = match.span()
    window = text[max(0, start - _CARD_CONTEXT_WINDOW):start] + text[end:end + _CARD_CONTEXT_WINDOW]
    return bool(_CARD_CONTEXT.search(window))


def redact_parsed_document(
    parsed: ParsedDocument, allowlist: RedactionAllowlist | None = None
) -> RedactionReport:
    """Redact PII in place; raw-to-placeholder mapping stays in this stack frame."""

    allowlist = allowlist or EMPTY_ALLOWLIST
    placeholders: dict[tuple[str, str], str] = {}
    counters: defaultdict[str, int] = defaultdict(int)
    counts: defaultdict[str, int] = defaultdict(int)
    allowlisted: defaultdict[str, int] = defaultdict(int)

    def placeholder(kind: str, raw: str) -> str:
        key = (kind, raw.casefold())
        existing = placeholders.get(key)
        if existing is not None:
            return existing
        counters[kind] += 1
        value = f"[{kind}_{counters[kind]}]"
        placeholders[key] = value
        return value

    def redact_text(value: str) -> str:
        text = value
        for kind, pattern in _PATTERNS:
            def replace(match: re.Match[str], *, entity_kind: str = kind) -> str:
                raw = (
                    match.group("value")
                    if entity_kind in {"ACCOUNT", "NAME", "ADDRESS"}
                    else match.group(0)
                )
                compact = re.sub(r"[ -]", "", raw)
                if entity_kind == "ID_CARD" and not _valid_cn_id(compact):
                    return match.group(0)
                if entity_kind == "BANK_CARD" and not (
                    _valid_luhn(compact) and _card_context(match)
                ):
                    return match.group(0)
                if allowlist.allows(entity_kind, raw):
                    allowlisted[entity_kind] += 1
                    return match.group(0)
                counts[entity_kind] += 1
                token = placeholder(entity_kind, raw)
                if entity_kind in {"ACCOUNT", "NAME", "ADDRESS"}:
                    return match.group("label") + "：" + token
                return token

            text = pattern.sub(replace, text)
        return text

    for block in parsed.blocks:
        block.text = redact_text(block.text)
        block.heading_path = [redact_text(value) for value in block.heading_path]
        block.source_ref = redact_text(block.source_ref)
        if block.asset_ref:
            block.asset_ref = redact_text(block.asset_ref)

    # MinerU may return extracted asset text outside the Block list. Redact
    # textual fields before pipeline persistence; binary payloads stay intact.
    for metadata_key in ("mineru_assets", "mineru_artifacts"):
        items = parsed.metadata.get(metadata_key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            for text_key in ("text", "content"):
                if isinstance(item.get(text_key), str):
                    item[text_key] = redact_text(item[text_key])

    total = len(placeholders)
    image_review_required = any(
        block.block_type in {"image", "figure", "chart"} for block in parsed.blocks
    )
    contextual_review_required = any(counts.get(kind, 0) for kind in _CONTEXT_REVIEW_TYPES)
    return RedactionReport(
        status=(
            "review_required"
            if image_review_required or contextual_review_required
            else ("redacted" if total else "not_needed")
        ),
        counts=dict(counts),
        redacted_values=total,
        allowlisted=dict(allowlisted),
        allowlist_sha256=allowlist.digest(),
    )


def redact_text_value(
    value: str, allowlist: RedactionAllowlist | None = None
) -> tuple[str, RedactionReport]:
    """Redact a standalone user-supplied text field before persistence."""

    parsed = ParsedDocument(blocks=[Block(text=value)])
    report = redact_parsed_document(parsed, allowlist)
    return parsed.blocks[0].text, report


# Answers quote evidence, and evidence carries the placeholders above. A user
# should read that a value was withheld, not an internal marker such as
# "[PHONE_1]" (mf-dev-d01-8, 2026-09-25).
REDACTED_LABEL = "（已脱敏）"
_KINDS = "|".join(kind for kind, _ in _PATTERNS)
_PLACEHOLDER_RE = re.compile(rf"\[(?:{_KINDS})_\d+\]")
# A trailing fragment that may still grow into a placeholder.
_PLACEHOLDER_PREFIX_RE = re.compile(r"\[(?:[A-Z_]{0,12}\d{0,6})$")


def mask_redaction_placeholders(text: str) -> str:
    return _PLACEHOLDER_RE.sub(REDACTED_LABEL, text)


class PlaceholderStreamMasker:
    """Masks placeholders in streamed text, holding back a possibly split one."""

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, piece: str) -> str:
        text = mask_redaction_placeholders(self._pending + piece)
        tail = _PLACEHOLDER_PREFIX_RE.search(text)
        cut = tail.start() if tail else len(text)
        self._pending = text[cut:]
        return text[:cut]

    def flush(self) -> str:
        text, self._pending = mask_redaction_placeholders(self._pending), ""
        return text

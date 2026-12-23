from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import tempfile
import time
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from itertools import combinations
from pathlib import Path
from typing import Any

from .name_sequences import GivenNameSequence, name_part

PHONE_CANDIDATE_RE = re.compile(r"(?<!\w)(?:\+|00)?\d(?:[\s()./-]*\d){5,}(?!\w)")
PLACEHOLDER_RE = re.compile(r"^\[[A-Z][A-Z0-9_]*\]$")
NAME_END_RE = re.compile(r"(?![^\W_]|_(?=\w))")
NAME_EMPHASIS_END_RE = re.compile(r"(?:_{1,2}(?!\w))?(?![^\W_]|_(?=\w))")

# Bump when a change alters which content is redacted or how it is transformed.
# The fingerprint invalidates previously published sanitized output on the next
# ingest cycle without requiring users to edit their redaction configuration.
REDACTION_ALGORITHM_VERSION = 4


class PrivacyValidationError(ValueError):
    """The candidate output is not safe to publish."""


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"{name} is required")
    return value


def interval_seconds(value: str) -> int:
    """Parse a whole-second duration such as ``90``, ``90s``, ``15m``, or ``1h``."""
    units = {"s": 1, "m": 60, "h": 3600}
    try:
        amount, unit = float(value[:-1]), value[-1].lower()
        seconds = amount * units[unit]
    except (KeyError, ValueError, IndexError):
        seconds = float(value)
    whole = int(seconds)
    # Reject fractions so no interval can silently truncate to zero and turn
    # the daemon wait into a busy loop.
    if seconds != whole or whole <= 0:
        raise ValueError("interval must be a whole number of seconds greater than zero")
    return whole


def write_health(path: Path, failed: int, metrics: dict[str, Any] | None = None) -> None:
    """Write the shared health record consumed by the healthcheck module.

    Optional ``metrics`` (for example durable queue depth and oldest job age)
    are merged into the record; the healthcheck reads only the known fields.
    """
    record: dict[str, Any] = {"checked_at": int(time.time()), "failed": failed}
    if metrics:
        record["metrics"] = metrics
    atomic_write(path, json.dumps(record) + "\n")


@dataclass(frozen=True)
class LiteralRule:
    category: str
    replacement: str
    pattern: re.Pattern[str]
    length: int


@dataclass(frozen=True)
class GivenNameRule:
    replacement: str
    starts: list[tuple[re.Pattern[str], bool]]
    middle_names: list[tuple[re.Pattern[str], int]]
    surnames: list[re.Pattern[str]]
    sequence: GivenNameSequence

    @classmethod
    def compile(
        cls, replacement: str, first_name: str, middle_names: list[str], surnames: list[str]
    ) -> GivenNameRule:
        first = literal_body(first_name)
        surname_bodies = [literal_body(surname) for surname in surnames]
        middle_by_lowercase = {name.lower(): name for name in middle_names}
        middle_counts = Counter(name.lower() for name in middle_names)
        prefixes = [(first, False)]
        for surname in surname_bodies:
            prefixes.append((surname + r"(?:,\s*|\s+)" + first, True))
        return cls(
            replacement,
            [
                (re.compile(r"(?<!\w)(?=(_{1,2})?(" + prefix + r"))", re.IGNORECASE), prefixed)
                for prefix, prefixed in prefixes
            ],
            [
                (re.compile(r"\s+" + literal_body(name), re.IGNORECASE), middle_counts[key])
                for key, name in middle_by_lowercase.items()
            ],
            [re.compile(r"\s+" + surname, re.IGNORECASE) for surname in surname_bodies],
            GivenNameSequence(
                name_part(first_name),
                tuple(name_part(name) for name in middle_by_lowercase.values()),
                tuple(middle_counts[key] for key in middle_by_lowercase),
                tuple(name_part(surname) for surname in surnames),
            ),
        )

    def spans(self, text: str) -> Iterator[tuple[int, int]]:
        initial_remaining = tuple(count for _, count in self.middle_names)
        for pattern, prefixed in self.starts:
            for start_match in pattern.finditer(text):
                start = start_match.start()
                first_end = start_match.end(2)
                end_boundary = NAME_EMPHASIS_END_RE if start_match.group(1) else NAME_END_RE
                pending = [(first_end, initial_remaining)]
                seen = set(pending)
                ends: set[int] = set()
                # Follow only name parts present in the input, keeping their configured
                # multiplicities. Multi-word parts can share a prefix, so try both.
                while pending:
                    position, remaining = pending.pop()
                    if position != first_end:
                        boundary = end_boundary.match(text, position)
                        if boundary:
                            ends.add(boundary.end())
                        if not prefixed:
                            for surname in self.surnames:
                                match = surname.match(text, position)
                                if match:
                                    boundary = end_boundary.match(text, match.end())
                                    if boundary:
                                        ends.add(boundary.end())
                    for index, (middle_name, _) in enumerate(self.middle_names):
                        if not remaining[index]:
                            continue
                        match = middle_name.match(text, position)
                        if match:
                            next_remaining = (
                                remaining[:index] + (remaining[index] - 1,) + remaining[index + 1 :]
                            )
                            state = (match.end(), next_remaining)
                            if state not in seen:
                                seen.add(state)
                                pending.append(state)
                for end in sorted(ends, reverse=True):
                    yield start, end


@dataclass(frozen=True)
class DenyMatch:
    """One deny-list match with original coordinates and configured rule priority."""

    start: int
    end: int
    replacement: str
    category: str
    priority: tuple[int, int]
    derived_name: bool = False
    coverage_only: bool = False


def replace_matches(text: str, matches: list[DenyMatch]) -> str:
    """Apply non-overlapping matches to ``text`` in original coordinates."""
    parts: list[str] = []
    position = 0
    for match in sorted(matches, key=lambda match: match.start):
        parts.append(text[position : match.start])
        parts.append(match.replacement)
        position = match.end
    parts.append(text[position:])
    return "".join(parts)


class TargetedAnonymizer:
    CATEGORIES = {
        "people": "PERSON",
        "addresses": "ADDRESS",
        "phones": "PHONE",
        "emails": "EMAIL",
        "birth_dates": "BIRTH_DATE",
    }

    def __init__(
        self,
        literal_rules: list[LiteralRule],
        phone_replacements: dict[str, str],
        person_name_patterns: list[re.Pattern[str]],
        given_name_rules: list[GivenNameRule],
        fingerprint: str,
    ) -> None:
        self.literal_rules = literal_rules
        self.phone_replacements = phone_replacements
        self.person_name_patterns = person_name_patterns
        self.given_name_rules = given_name_rules
        self.fingerprint = fingerprint

    @classmethod
    def from_file(cls, path: Path) -> TargetedAnonymizer:
        try:
            configuration = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError("REDACTIONS_FILE is not readable JSON") from error
        return cls.from_config(configuration)

    @classmethod
    def from_config(cls, configuration: Any) -> TargetedAnonymizer:
        if not isinstance(configuration, dict):
            raise ValueError("redaction configuration must be a JSON object")
        unknown = set(configuration) - set(cls.CATEGORIES)
        if unknown:
            raise ValueError(f"unknown redaction categories: {', '.join(sorted(unknown))}")

        literals: list[tuple[str, str, str]] = []
        phone_replacements: dict[str, str] = {}
        seen_literals: dict[str, str] = {}
        person_names: set[str] = set()
        structured_first_names: set[str] = set()
        structured_last_names: set[str] = set()
        standalone_surnames: dict[str, tuple[str, str]] = {}
        given_name_rules: list[GivenNameRule] = []

        def add_literal(category: str, replacement: str, value: str) -> None:
            normalized = " ".join(value.lower().split())
            previous = seen_literals.get(normalized)
            if previous and previous != replacement:
                raise ValueError("one literal value has multiple replacements")
            if previous is None:
                seen_literals[normalized] = replacement
                literals.append((category, replacement, value.strip()))

        def add_standalone_surname(value: str, replacement: str) -> None:
            normalized = " ".join(value.lower().split())
            previous = standalone_surnames.get(normalized)
            if previous is None:
                standalone_surnames[normalized] = (value, replacement)
            elif previous[1] != replacement:
                standalone_surnames[normalized] = (value, "[PERSON]")

        for section, category in cls.CATEGORIES.items():
            entries = configuration.get(section, [])
            if not isinstance(entries, list):
                raise ValueError(f"redaction category {section} must be an array")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError(f"entries in {section} must be JSON objects")
                replacement = entry.get("replacement")
                if not isinstance(replacement, str) or not PLACEHOLDER_RE.fullmatch(replacement):
                    raise ValueError(f"replacement in {section} must look like [PERSON_1]")
                values = entry.get("values", [])
                aliases = entry.get("aliases", [])
                if not isinstance(values, list) or not isinstance(aliases, list):
                    raise ValueError(f"values and aliases in {section} must be arrays")
                if section == "phones" and (aliases or not values):
                    raise ValueError("phones require a non-empty values array")
                for value in values:
                    if not isinstance(value, str) or not value.strip():
                        raise ValueError(f"values in {section} must be non-empty strings")
                    if section == "phones":
                        canonical = canonical_phone(value)
                        if len(canonical) < 7:
                            raise ValueError("configured phone numbers are too short")
                        previous = phone_replacements.get(canonical)
                        if previous and previous != replacement:
                            raise ValueError("one phone number has multiple replacements")
                        phone_replacements[canonical] = replacement
                    else:
                        add_literal(category, replacement, value)
                        if section == "people":
                            person_names.add(value.strip())
                for alias in aliases:
                    if not isinstance(alias, str) or not alias.strip():
                        raise ValueError(f"aliases in {section} must be non-empty strings")
                    add_literal(category, replacement, alias)
                    if section == "people":
                        person_names.add(alias.strip())

                has_structured_fields = False
                if section == "people" and any(
                    key in entry
                    for key in (
                        "first_name",
                        "middle_names",
                        "last_name",
                        "previous_last_name",
                    )
                ):
                    first_name = required_entry_text(entry, "first_name", section)
                    middle_names = optional_entry_texts(entry, "middle_names", section)
                    last_name = required_entry_text(entry, "last_name", section)
                    last_names = [last_name]
                    if "previous_last_name" in entry:
                        last_names.append(required_entry_text(entry, "previous_last_name", section))
                    if middle_names:
                        given_name_rules.append(
                            GivenNameRule.compile(replacement, first_name, middle_names, last_names)
                        )
                    person_names.update(
                        (*first_name_variants(first_name), *last_names, *middle_names)
                    )
                    structured_first_names.add(first_name)
                    structured_last_names.update(last_names)
                    for configured_last_name in last_names:
                        variants = name_variants(first_name, middle_names, configured_last_name)
                        person_names.update(variants)
                        for variant in variants:
                            add_literal(category, replacement, variant)
                        add_standalone_surname(configured_last_name, replacement)
                    for variant in first_name_variants(first_name):
                        add_literal(category, replacement, variant)
                    has_structured_fields = True
                elif section == "addresses" and any(
                    key in entry for key in ("street", "house_number", "postal_code", "city")
                ):
                    street = required_entry_text(entry, "street", section)
                    house_number = required_entry_text(entry, "house_number", section)
                    postal_code = required_entry_text(entry, "postal_code", section)
                    cities = required_entry_texts(entry, "city", section)
                    if not re.fullmatch(r"\d{5}", postal_code):
                        raise ValueError("postal_code in addresses must contain five digits")
                    for variant in address_variants(street, house_number, postal_code, cities):
                        add_literal(category, replacement, variant)
                    has_structured_fields = True
                elif section == "birth_dates" and "date" in entry:
                    configured_date = required_entry_text(entry, "date", section)
                    for variant in birth_date_variants(configured_date):
                        add_literal(category, replacement, variant)
                    has_structured_fields = True
                if section != "phones" and not values and not has_structured_fields:
                    raise ValueError(f"entries in {section} require structured fields or values")

        for surname, replacement in standalone_surnames.values():
            if " ".join(surname.lower().split()) not in seen_literals:
                add_literal(cls.CATEGORIES["people"], replacement, surname)

        if not literals and not phone_replacements:
            raise ValueError("at least one redaction value must be configured")
        structured_names = structured_first_names | structured_last_names
        for _, replacement, value in literals:
            if any(
                rule.replacement != replacement
                and rule.sequence.overlaps_literal(value, structured=value in structured_names)
                for rule in given_name_rules
            ):
                raise ValueError("one literal value has multiple replacements")
        if any(
            left.replacement != right.replacement and left.sequence.overlaps(right.sequence)
            for left, right in combinations(given_name_rules, 2)
        ):
            raise ValueError("one literal value has multiple replacements")
        literal_rules = [
            LiteralRule(
                category,
                replacement,
                first_name_pattern(value)
                if value in structured_first_names
                else surname_pattern(value)
                if value in structured_last_names
                else literal_pattern(value),
                len(value),
            )
            for category, replacement, value in sorted(
                literals, key=lambda item: len(item[2]), reverse=True
            )
        ]
        encoded = json.dumps(
            {
                "algorithm_version": REDACTION_ALGORITHM_VERSION,
                "configuration": configuration,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        person_name_patterns = [
            first_name_pattern(value)
            if value in structured_first_names
            else surname_pattern(value)
            if value in structured_last_names
            else literal_pattern(value)
            for value in sorted(person_names, key=len, reverse=True)
        ]
        return cls(
            literal_rules,
            phone_replacements,
            person_name_patterns,
            given_name_rules,
            hashlib.sha256(encoded).hexdigest(),
        )

    def anonymize(self, text: str) -> tuple[str, Counter[str]]:
        counts: Counter[str] = Counter()
        output = text
        given_names = self.given_name_matches(text)
        if given_names:
            matches = self.locate_literals(text, given_names)
            output = replace_matches(text, matches)
            counts.update(match.category for match in matches)
        else:
            for rule in self.literal_rules:
                output, replacements = rule.pattern.subn(rule.replacement, output)
                if replacements:
                    counts[rule.category] += replacements

        def replace_phone(match: re.Match[str]) -> str:
            replacement = self.phone_replacements.get(canonical_phone(match.group()))
            if replacement is None:
                return match.group()
            counts["PHONE"] += 1
            return replacement

        output = PHONE_CANDIDATE_RE.sub(replace_phone, output)
        if any(rule.pattern.search(output) for rule in self.literal_rules) or any(
            next(rule.spans(output), None) is not None for rule in self.given_name_rules
        ):
            raise PrivacyValidationError("configured literal remains after redaction")
        if any(
            canonical_phone(match.group()) in self.phone_replacements
            for match in PHONE_CANDIDATE_RE.finditer(output)
        ):
            raise PrivacyValidationError("configured phone number remains after redaction")
        return output, counts

    def contains_person_name(self, text: str) -> bool:
        return any(pattern.search(text) for pattern in self.person_name_patterns) or any(
            next(rule.spans(text), None) is not None for rule in self.given_name_rules
        )

    def given_name_matches(self, text: str) -> list[DenyMatch]:
        replacements_by_span: dict[tuple[int, int], str] = {}
        selected: list[DenyMatch] = []
        # At equal length, prefer a parsed name over a fixed literal that may
        # be another ordering of the same words across two full mentions.
        for index, rule in enumerate(self.given_name_rules, start=-len(self.given_name_rules)):
            # Keep the leftmost complete parse per rule, and use competing
            # parses only to check that no private tail remains unredacted.
            covered_until = 0
            spans = sorted(set(rule.spans(text)), key=lambda span: (span[0], -span[1]))
            for start, end in spans:
                previous = replacements_by_span.setdefault((start, end), rule.replacement)
                if previous != rule.replacement:
                    raise PrivacyValidationError("one name matches multiple replacements")
                coverage_only = start < covered_until
                if not coverage_only:
                    covered_until = end
                length = len(" ".join(text[start:end].split()))
                selected.append(
                    DenyMatch(
                        start,
                        end,
                        rule.replacement,
                        "PERSON",
                        (-length, index),
                        derived_name=True,
                        coverage_only=coverage_only,
                    )
                )
        return selected

    def locate_literals(self, text: str, given_names: list[DenyMatch]) -> list[DenyMatch]:
        candidates = [
            DenyMatch(
                match.start(),
                match.end(),
                rule.replacement,
                rule.category,
                (-rule.length, index),
            )
            for index, rule in enumerate(self.literal_rules)
            for match in rule.pattern.finditer(text)
        ]
        matches: list[DenyMatch] = []
        group: list[DenyMatch] = []
        right_edge = 0
        for candidate in sorted(candidates + given_names, key=lambda match: match.start):
            if group and candidate.start >= right_edge:
                matches.extend(resolve_literal_group(text, group, right_edge))
                group = []
            group.append(candidate)
            right_edge = max(right_edge, candidate.end)
        if group:
            matches.extend(resolve_literal_group(text, group, right_edge))
        return sorted(matches, key=lambda match: match.priority)

    def locate(self, text: str) -> list[DenyMatch]:
        """Return every deny-list match in the coordinates of ``text``.

        Longer literal and name rules win over shorter ones, then phone
        candidates whose canonical form is configured. A group overlapping an
        expanded name retains coverage of every literal in the group. Callers
        can project matches onto other views of the text (for example timed
        transcript segments). Smaller ``priority`` values win on overlap.
        """
        matches = self.locate_literals(text, self.given_name_matches(text))

        def phone_match(match: re.Match[str]) -> DenyMatch | None:
            replacement = self.phone_replacements.get(canonical_phone(match.group()))
            if replacement is None:
                return None
            return DenyMatch(
                start=match.start(),
                end=match.end(),
                replacement=replacement,
                category="PHONE",
                priority=(0, 0),
            )

        for match in PHONE_CANDIDATE_RE.finditer(text):
            candidate = phone_match(match)
            if candidate is not None and not any(
                candidate.start < prior.end and prior.start < candidate.end for prior in matches
            ):
                matches.append(candidate)
        return matches


def is_name_separator(character: str) -> bool:
    return character.isspace() or character == ","


def covers_name_text(text: str, spans: list[DenyMatch], start: int, end: int) -> bool:
    for span in spans:
        if span.start < start or not all(map(is_name_separator, text[start : span.start])):
            return False
        start = span.end
    return all(map(is_name_separator, text[start:end]))


def resolve_literal_group(text: str, group: list[DenyMatch], right_edge: int) -> list[DenyMatch]:
    ranked = sorted(
        (match for match in group if not match.coverage_only), key=lambda match: match.priority
    )
    parsed = [match for match in group if match.derived_name and not match.coverage_only]
    left_edge = group[0].start
    if (
        len(parsed) > 1
        and all(match.replacement == parsed[0].replacement for match in group)
        and covers_name_text(text, parsed, left_edge, right_edge)
    ):
        # A reversed name can bridge two complete mentions, and can even be
        # longer than either one because it includes the separating comma.
        return parsed

    accepted: list[DenyMatch] = []
    for candidate in ranked:
        index = bisect_left(accepted, candidate.start, key=lambda match: match.start)
        if index > 0 and candidate.start < accepted[index - 1].end:
            continue
        if index < len(accepted) and accepted[index].start < candidate.end:
            continue
        accepted.insert(index, candidate)

    if parsed:
        # A shorter match may bridge two complete mentions with only separators
        # left between them. Merge only when private text would remain exposed.
        if covers_name_text(text, accepted, left_edge, right_edge):
            return [replace(match, derived_name=True) for match in accepted]
        return [replace(ranked[0], start=left_edge, end=right_edge, derived_name=True)]

    return accepted


def literal_pattern(value: str) -> re.Pattern[str]:
    return re.compile(r"(?<!\w)" + literal_body(value) + r"(?!\w)", re.IGNORECASE)


def literal_body(value: str) -> str:
    return "".join(
        r"\s*" if symbol is None else r"\s+" if symbol == " " else re.escape(symbol)
        for symbol in name_part(value)
    )


def first_name_pattern(value: str) -> re.Pattern[str]:
    name = re.escape(value)
    end = r"(?![^\W_]|_(?=\w))"
    if value.casefold().endswith(("s", "x", "z", "ß")):
        end = r"(?![^\W_]|_(?=\w)|['’]s\b)"

    # Underscores are word characters to Python's regex engine, but a leading
    # underscore can be Markdown emphasis syntax. Consume that delimiter only
    # when it starts at a real boundary, so identifiers such as ``foo_Anton``
    # remain untouched. A closing emphasis delimiter is allowed after a name,
    # including when the emphasis began before other words in the phrase.
    standard = r"(?<!\w)" + name + end
    markdown = r"(?<!\w)_{1,2}" + name + r"(?:_{1,2}(?!\w))?" + end
    return re.compile(r"(?:" + markdown + r"|" + standard + r")", re.IGNORECASE)


def surname_pattern(value: str) -> re.Pattern[str]:
    name = re.escape(value)
    end = r"(?![^\W_]|_(?=\w))"
    standard = r"(?<!\w)" + name + end
    markdown = r"(?<!\w)_{1,2}" + name + r"(?:_{1,2}(?!\w))?" + end
    return re.compile(r"(?:" + markdown + r"|" + standard + r")", re.IGNORECASE)


def required_entry_text(entry: dict[str, Any], key: str, section: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} in {section} must be a non-empty string")
    return " ".join(value.split())


def optional_entry_texts(entry: dict[str, Any], key: str, section: str) -> list[str]:
    values = entry.get(key, [])
    if not isinstance(values, list) or any(
        not isinstance(value, str) or not value.strip() for value in values
    ):
        raise ValueError(f"{key} in {section} must be an array of non-empty strings")
    return [" ".join(value.split()) for value in values]


def required_entry_texts(entry: dict[str, Any], key: str, section: str) -> list[str]:
    values = optional_entry_texts(entry, key, section)
    if not values:
        raise ValueError(f"{key} in {section} must be a non-empty array")
    return values


def name_variants(first_name: str, middle_names: list[str], last_name: str) -> set[str]:
    given_name_variants = {first_name, *middle_names}
    if middle_names:
        given_name_variants.add(" ".join((first_name, *middle_names)))
    return {
        variant
        for given_names in given_name_variants
        for variant in (
            f"{given_names} {last_name}",
            f"{last_name} {given_names}",
            f"{last_name}, {given_names}",
            f"{given_names.replace(' ', '')}{last_name}",
            f"{last_name}{given_names.replace(' ', '')}",
        )
    }


def first_name_variants(first_name: str) -> set[str]:
    if first_name.casefold().endswith(("s", "x", "z", "ß")):
        return {first_name, f"{first_name}'", f"{first_name}’"}
    return {first_name, f"{first_name}s", f"{first_name}'s", f"{first_name}’s"}


def birth_date_variants(value: str) -> set[str]:
    try:
        parsed = datetime.date.fromisoformat(value)
    except ValueError as error:
        raise ValueError("date in birth_dates must use YYYY-MM-DD") from error
    day = str(parsed.day)
    month = str(parsed.month)
    day_padded = f"{parsed.day:02d}"
    month_padded = f"{parsed.month:02d}"
    year = str(parsed.year)
    short_year = f"{parsed.year % 100:02d}"
    variants = {value}
    for separator in (".", "/", "-"):
        variants.update(
            {
                separator.join((day, month, year)),
                separator.join((day_padded, month_padded, year)),
                separator.join((day, month, short_year)),
                separator.join((day_padded, month_padded, short_year)),
            }
        )
    return variants


def street_variants(street: str) -> set[str]:
    suffixes = ("straße", "strasse", "str.", "str")
    lowered = street.lower()
    for suffix in suffixes:
        if lowered.endswith(suffix):
            base = street[: -len(suffix)].rstrip()
            if base:
                separator = " " if street[: -len(suffix)].endswith(" ") else ""
                return {
                    f"{base}{separator}{variant}"
                    for variant in ("Straße", "Strasse", "Str.", "Str")
                }
    return {street}


def address_variants(
    street: str, house_number: str, postal_code: str, cities: list[str]
) -> set[str]:
    locations = {
        location
        for city in cities
        for location in (f"{postal_code} {city}", f"{city} {postal_code}")
    }
    variants: set[str] = set()
    for street_name in street_variants(street):
        street_address = f"{street_name} {house_number}"
        for location in locations:
            variants.update(
                {
                    f"{street_address}, {location}",
                    f"{street_address} {location}",
                    f"{location}, {street_address}",
                    f"{location} {street_address}",
                }
            )
    return variants


def canonical_phone(value: str) -> str:
    digits = "".join(character for character in value if character.isdigit())
    if digits.startswith("0049"):
        digits = "49" + digits[4:]
    if digits.startswith("490"):
        return "49" + digits[3:]
    if digits.startswith("0"):
        return "49" + digits[1:]
    return digits


# This module is copied into the time-series image, which runs Python 3.11.
WriteFence = Callable[[], AbstractContextManager[None]]


def atomic_write(
    path: Path, content: str, mode: int | None = None, *, fence: WriteFence = nullcontext
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        if mode is not None:
            os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        with fence():
            os.replace(temporary_name, path)
    except Exception:
        Path(temporary_name).unlink(missing_ok=True)
        raise

"""Check whether two configured name sequences can describe the same text."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from itertools import product

# Every separator is either literal, one or more whitespace characters, or
# optional whitespace. A single space represents any nonempty whitespace run
# when checking whether there exists a spelling accepted by both rules.
NamePart = tuple[str | None, ...]


def name_part(value: str) -> NamePart:
    words = value.split()
    part: list[str | None] = list(words[0])
    for previous, word in zip(words, words[1:], strict=False):
        part.append(None if previous.endswith(",") else " ")
        part.extend(word)
    return tuple(part)


@dataclass(frozen=True)
class NamePath:
    part: NamePart
    remaining: tuple[int, ...] | None
    allow_surname: bool
    emphasized: bool

    @property
    def finished(self) -> bool:
        return not self.part and self.remaining is None


@dataclass(frozen=True)
class GivenNameSequence:
    first: NamePart
    middles: tuple[NamePart, ...]
    limits: tuple[int, ...]
    surnames: tuple[NamePart, ...]

    def starts(self) -> Iterator[NamePath]:
        prefixes = [(self.first, True)]
        for surname in self.surnames:
            prefixes.append((surname + (" ",) + self.first, False))
            prefixes.append((surname + (",", None) + self.first, False))
        for part, allow_surname in prefixes:
            for emphasis in ((), ("_",), ("_", "_")):
                yield NamePath(emphasis + part, self.limits, allow_surname, bool(emphasis))

    def transitions(self, path: NamePath) -> Iterator[tuple[str | None, NamePath]]:
        """One character of a spelling, or an edge that consumes nothing."""
        if path.part:
            symbol, *rest = path.part
            advanced = replace(path, part=tuple(rest))
            yield symbol, advanced
            if symbol is None:
                yield " ", advanced
            return

        remaining = path.remaining
        if remaining is None:
            return
        if remaining != self.limits:
            endings: list[NamePart] = [()]
            if path.allow_surname:
                endings.extend((" ",) + surname for surname in self.surnames)
            emphasis = ((), ("_",), ("_", "_")) if path.emphasized else ((),)
            for ending, closing in product(endings, emphasis):
                yield None, replace(path, part=ending + closing, remaining=None)

        for index, count in enumerate(remaining):
            if count:
                next_remaining = remaining[:index] + (count - 1,) + remaining[index + 1 :]
                yield (
                    None,
                    replace(path, part=(" ",) + self.middles[index], remaining=next_remaining),
                )

    def overlaps(self, other: GivenNameSequence) -> bool:
        return self._overlaps(other, other.starts())

    def overlaps_literal(self, value: str, *, structured: bool) -> bool:
        # Standalone first/surname rules use exact spacing and support Markdown
        # emphasis. Other literals use the same flexible separators as names.
        starts = [NamePath(tuple(value) if structured else name_part(value), None, False, False)]
        if structured:
            for opening, closing in product(("_", "__"), ("", "_", "__")):
                starts.append(NamePath(tuple(opening + value + closing), None, False, False))
        return self._overlaps(self, starts)

    def _overlaps(self, other: GivenNameSequence, other_starts: Iterable[NamePath]) -> bool:
        # Explore only spellings that the two rules can consume together,
        # remembering visited pairs instead of listing name permutations.
        pending = list(product(self.starts(), other_starts))
        seen = set(pending)
        while pending:
            left, right = pending.pop()
            if left.finished and right.finished:
                return True
            right_steps = list(other.transitions(right))
            next_pairs = [(left, after) for symbol, after in right_steps if symbol is None]
            for left_symbol, left_after in self.transitions(left):
                if left_symbol is None:
                    next_pairs.append((left_after, right))
                    continue
                for right_symbol, right_after in right_steps:
                    if right_symbol is not None and (
                        left_symbol == right_symbol
                        or re.fullmatch(re.escape(left_symbol), right_symbol, re.IGNORECASE)
                    ):
                        next_pairs.append((left_after, right_after))
            for pair in next_pairs:
                if pair not in seen:
                    seen.add(pair)
                    pending.append(pair)
        return False

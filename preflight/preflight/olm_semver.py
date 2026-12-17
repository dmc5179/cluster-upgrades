"""Small SemVer 2.0 implementation for OLM graph ranges."""

from dataclasses import dataclass
from functools import total_ordering
import re


_VERSION = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_COMPARATOR = re.compile(r"^(>=|<=|!=|>|<|=)?(.+)$")


@total_ordering
@dataclass(frozen=True)
class Version:
    major: int
    minor: int
    patch: int
    prerelease: tuple = ()
    build: tuple = ()

    @classmethod
    def parse(cls, value):
        if isinstance(value, cls):
            return value
        match = _VERSION.fullmatch(str(value).strip())
        if not match:
            raise ValueError(f"invalid semantic version: {value!r}")
        pre = tuple(match.group(4).split(".")) if match.group(4) else ()
        for identifier in pre:
            if identifier.isdigit() and len(identifier) > 1 and identifier[0] == "0":
                raise ValueError(f"invalid semantic version (leading zero): {value!r}")
        build = tuple(match.group(5).split(".")) if match.group(5) else ()
        return cls(*(int(match.group(i)) for i in range(1, 4)), pre, build)

    def _precedence(self):
        return self.major, self.minor, self.patch

    def __eq__(self, other):
        try:
            other = Version.parse(other)
        except (TypeError, ValueError):
            return NotImplemented
        return self._precedence() == other._precedence() and self.prerelease == other.prerelease

    def __hash__(self):
        # SemVer build metadata does not participate in version equality.
        return hash((self.major, self.minor, self.patch, self.prerelease))

    def __lt__(self, other):
        other = Version.parse(other)
        if self._precedence() != other._precedence():
            return self._precedence() < other._precedence()
        if not self.prerelease:
            return False
        if not other.prerelease:
            return True
        for left, right in zip(self.prerelease, other.prerelease):
            if left == right:
                continue
            left_num, right_num = left.isdigit(), right.isdigit()
            if left_num and right_num:
                return int(left) < int(right)
            if left_num != right_num:
                return left_num
            return left < right
        return len(self.prerelease) < len(other.prerelease)

    def __str__(self):
        value = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            value += "-" + ".".join(self.prerelease)
        if self.build:
            value += "+" + ".".join(self.build)
        return value


def parse(value):
    return Version.parse(value)


def matches(version, expression):
    """Match blang/semver's comparator-only range subset used by OLM."""
    candidate = Version.parse(version)
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("semantic version range must not be empty")
    for group in expression.split("||"):
        terms = group.strip().split()
        if not terms:
            raise ValueError(f"unsupported semantic version range: {expression!r}")
        if all(_matches_term(candidate, term, expression) for term in terms):
            return True
    return False


def _matches_term(candidate, term, expression):
    match = _COMPARATOR.fullmatch(term)
    if not match:
        raise ValueError(f"unsupported semantic version range syntax: {expression!r}")
    operator = match.group(1) or "="
    try:
        expected = Version.parse(match.group(2))
    except ValueError as exc:
        raise ValueError(f"unsupported semantic version range syntax: {expression!r}: {exc}") from exc
    return {
        "=": candidate == expected,
        "!=": candidate != expected,
        ">": candidate > expected,
        ">=": candidate >= expected,
        "<": candidate < expected,
        "<=": candidate <= expected,
    }[operator]

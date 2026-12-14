"""Repository-relative POSIX paths and anchored, segment-aware glob patterns."""

import re
from functools import lru_cache


def is_explicit_relative_path(value: str) -> bool:
    return value.startswith(("./", "../"))


def relative_path(value: str) -> str:
    if (
        "\\" in value
        or "\0" in value
        or re.match(r"^[A-Za-z]:", value)
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        raise ValueError(f"expected a repository-relative POSIX path: {value!r}")
    return value


@lru_cache(maxsize=512)
def _glob(pattern: str) -> re.Pattern[str]:
    base = relative_path(pattern.removesuffix("/"))
    parts = base.split("/")
    if any("**" in part and part != "**" for part in parts):
        raise ValueError(f"glob ** must be a complete path segment: {pattern!r}")
    if "*" not in base and "?" not in base:
        prefix = re.escape(base)
        return re.compile(prefix + (r"/.+" if pattern.endswith("/") else r"(?:/.+)?"))
    # Each ordinary segment owns its following separator. A globstar can
    # consume zero segments, including at the start or end of the path.
    expression: list[str] = []
    for i, part in enumerate(parts):
        if part == "**":
            expression.append(
                r"(?:[^/]+/)*" if i < len(parts) - 1 else r"(?:[^/]+(?:/|$))*"
            )
        else:
            expression.append(
                "".join(
                    r"[^/]*"
                    if char == "*"
                    else r"[^/]"
                    if char == "?"
                    else re.escape(char)
                    for char in part
                )
            )
            if i < len(parts) - 1:
                # A terminal globstar also matches its containing path.
                expression.append(
                    r"(?:/|$)" if all(p == "**" for p in parts[i + 1 :]) else "/"
                )
    if pattern.endswith("/"):
        # Directory patterns match descendants of the matched directory.
        return re.compile("".join(expression) + r"/.+")
    return re.compile("".join(expression))


def validate_pattern(value: str) -> str:
    _glob(value)
    return value


def matches_path(pattern: str, path: str) -> bool:
    relative_path(path)
    if pattern.endswith("/") and ("*" in pattern or "?" in pattern):
        # Match a complete ancestor for wildcard directory patterns.
        compiled = _glob(pattern[:-1])
        return any(
            compiled.fullmatch(path[: m.start()]) for m in re.finditer("/", path)
        )
    return _glob(pattern).fullmatch(path) is not None


def matches_directory(pattern: str, path: str) -> bool:
    return (
        pattern.endswith("/")
        and _glob(pattern[:-1]).fullmatch(relative_path(path)) is not None
    )

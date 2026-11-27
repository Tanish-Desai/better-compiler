"""Extract expected and observed LLVM IR from lit FileCheck diagnostics."""

from __future__ import annotations

import re

_TEST = re.compile(r"^FAIL: LLVM :: (.+?)(?: \(\d+ of \d+\))?$")
_MISSING = re.compile(r"^.+\.ll:(\d+):\d+: error: ([\w-]+): expected string not found in input$")
_ERROR = re.compile(r"^.+:\d+:\d+: error:")
_OBSERVED = re.compile(r"^.+:\d+:\d+: note: possible intended match here$")
_BINDING = re.compile(r'^.+:\d+:\d+: note: with "([^"]+)" equal to "([^"]*)"$')


def filecheck_failure(log: str) -> tuple[str, list[dict]] | None:
    """Recognize missing-string checks and retain exactly what FileCheck reported."""
    lines = [line.lstrip().removeprefix("# |").strip() for line in log.splitlines()]
    first_test = next((i for i, line in enumerate(lines) if _TEST.fullmatch(line)), None)
    if first_test is None:
        return None
    test = _TEST.fullmatch(lines[first_test]).group(1)
    checks = []
    current = None
    for i in range(first_test + 1, len(lines) - 1):
        line, following = lines[i], lines[i + 1]
        if _TEST.fullmatch(line):
            break
        missing = _MISSING.fullmatch(line)
        if _ERROR.match(line):
            current = None
        if missing:
            number, directive = missing.groups()
            prefix = f"; {directive}:"
            if following.startswith(prefix):
                expected = following.removeprefix(prefix).strip()
                if expected:
                    current = {"line": int(number), "directive": directive, "expected": expected,
                               "observed": None, "bindings": []}
                    checks.append(current)
        if current is None:
            continue
        if binding := _BINDING.fullmatch(line):
            current["bindings"].append(binding.groups())
        if _OBSERVED.fullmatch(line) and following and not following.startswith("^"):
            current["observed"] = following
    return (test, checks) if checks else None


def render_regression_feedback(log: str) -> str:
    """Summarize recognized checks and retain the original log as a fallback."""
    failure = filecheck_failure(log)
    if failure is None:
        return log
    test, checks = failure
    lines = ["The patch passed the Alive2 reproducer and failed an LLVM regression test.",
             f"Failing test: {test}"]
    for check in checks:
        lines.append(f"\nLine {check['line']} ({check['directive']})")
        lines.append(f"Expected IR pattern: {check['expected']}")
        if check["bindings"]:
            bindings = ", ".join(f"{name} = {value}" for name, value in check["bindings"])
            lines.append(f"FileCheck bindings: {bindings}")
        if check["observed"] is not None:
            lines.append(f"Closest IR reported by FileCheck: {check['observed']}")
    lines.append("\nRevise the patch to preserve the expected optimization and still fix the original witness.")
    return "\n".join(lines)

"""Trim verification errors before they are fed back to the model.

``TEST_FEEDBACK_MAX_LINES`` caps how much test-command output is resent on
retry. Prefer the trailing lines (failure summaries usually land at the end).

Suite failures that triggered a batch revert are kept sticky across later
propose attempts in the same site call: a RecheckError or PatchError must not
erase the ``Test output:`` section the model still needs.
"""

from __future__ import annotations

# Max lines of test-command stdout/stderr included in the next propose prompt.
TEST_FEEDBACK_MAX_LINES = 40

#: Batch-retry prefix when a rewrite passed static checks but the suite failed.
SUITE_TEST_FEEDBACK_PREFIX = (
    "Your previous rewrite passed the static check but the tests failed:"
)


def trim_test_feedback(
    text: str, *, max_lines: int = TEST_FEEDBACK_MAX_LINES
) -> str:
    """Return the last ``max_lines`` lines of ``text`` (stripped)."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    lines = cleaned.splitlines()
    if len(lines) <= max_lines:
        return cleaned
    omitted = len(lines) - max_lines
    body = "\n".join(lines[-max_lines:])
    return f"… ({omitted} earlier lines omitted)\n{body}"


def is_test_failure_feedback(text: str) -> bool:
    """True when ``text`` carries suite / per-site test failure context for retries."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if "Test output:" in cleaned:
        return True
    return cleaned.startswith(SUITE_TEST_FEEDBACK_PREFIX)


def keep_test_failure_feedback(sticky: str, current: str) -> str:
    """Keep suite test failure text when a later static error replaces ``feedback``.

    ``sticky`` is the suite / test failure from a prior attempt (or the batch
    revert message). ``current`` is the new RecheckError / PatchError text.
    """
    sticky_text = (sticky or "").strip()
    current_text = (current or "").strip()
    if not sticky_text:
        return current_text
    if not current_text:
        return sticky_text
    if sticky_text in current_text:
        return current_text
    return f"{sticky_text}\n\nThen a later attempt failed:\n{current_text}"

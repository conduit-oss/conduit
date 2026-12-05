from __future__ import annotations

TEST_FEEDBACK_MAX_LINES = 40


def trim_test_feedback(
    text: str,
    *,
    max_lines: int = TEST_FEEDBACK_MAX_LINES,
    selection_note: str = "",
) -> str:
    cleaned = (text or "").strip()
    body = ""
    if cleaned:
        lines = cleaned.splitlines()
        if len(lines) <= max_lines:
            body = cleaned
        else:
            omitted = len(lines) - max_lines
            body = f"… ({omitted} earlier lines omitted)\n" + "\n".join(
                lines[-max_lines:]
            )
    note = (selection_note or "").strip()
    if note and body:
        return f"{note}\n\n{body}"
    return note or body

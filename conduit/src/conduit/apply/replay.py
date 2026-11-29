"""Fast replay of the apply propose step against saved site fixtures.

Rebuilds ``propose_messages`` from an ``apply.json`` ``replay`` block or a
minimal site-fixture JSON, then either prints the messages (``--dry``) or
calls the configured LLM with the real import gate and splice logic
(``--live``) without running map/impact or the full repo test suite.

Usage::

    python -m conduit.apply.replay --dry path/to/fixture.json
    python -m conduit.apply.replay --live path/to/fixtures/ --attempts 3
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from conduit.apply.client import ChatMessage, ModelClient, TokenFactoryClient
from conduit.apply.config import TokenFactorySettings
from conduit.apply.inventory import import_feedback, unknown_sdk_imports
from conduit.apply.models import ContextPack
from conduit.apply.prompts import propose_messages
from conduit.apply.splice import (
    PatchError,
    parse_model_edit,
    resolve_line_edits,
    splice_edit_with_span,
    unified_diff_for,
)
from conduit.apply.unused import drop_unused_imports


@dataclass
class AttemptRecord:
    attempt: int
    gate_passed: bool
    gate_feedback: str = ""
    function_diff: str = ""
    tokens: int = 0
    error: str = ""
    tests_ok: bool | None = None


@dataclass
class SiteReplayResult:
    site: str
    mode: str
    attempts: int = 0
    gate_passed: bool = False
    tokens: int = 0
    messages: list[tuple[str, str]] = field(default_factory=list)
    attempt_records: list[AttemptRecord] = field(default_factory=list)
    error: str = ""

    @property
    def label(self) -> str:
        return self.site


def estimate_tokens(messages: list[tuple[str, str]]) -> int:
    """Rough prompt token estimate (~4 chars / token), matching FakeModelClient."""
    chars = sum(len(content) for _role, content in messages)
    return max(1, chars // 4) if chars else 0


def reject_unknown_sdk_imports(pack: ContextPack, patched: str) -> None:
    """Raise ``PatchError`` when the rewrite imports unknown SDK names."""
    allowlist = pack.sdk_allowlist
    if not allowlist:
        return
    unknown = unknown_sdk_imports(patched, pack.site.dependency, allowlist)
    if not unknown:
        return
    raise PatchError(
        import_feedback(
            unknown,
            pack.sdk_inventory,
            dependency=pack.site.dependency,
            allowlist=allowlist,
        )
    )


def load_packs(path: Path) -> list[tuple[str, ContextPack]]:
    """Load one or more context packs from a fixture file or directory."""
    path = path.expanduser().resolve()
    if path.is_dir():
        files = sorted(path.glob("*.json"))
        if not files:
            raise FileNotFoundError(f"no *.json fixtures in {path}")
        out: list[tuple[str, ContextPack]] = []
        for file in files:
            out.extend(load_packs(file))
        return out
    if not path.is_file():
        raise FileNotFoundError(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    return _packs_from_payload(data, default_id=path.stem)


def _packs_from_payload(
    data: Any, *, default_id: str
) -> list[tuple[str, ContextPack]]:
    if isinstance(data, list):
        packs: list[tuple[str, ContextPack]] = []
        for index, item in enumerate(data):
            packs.extend(_packs_from_payload(item, default_id=f"{default_id}[{index}]"))
        return packs
    if not isinstance(data, dict):
        raise ValueError("fixture must be a JSON object or list of objects")

    # Full apply.json: each result may carry a replay block.
    results = data.get("results")
    if isinstance(results, list):
        packs = []
        for index, item in enumerate(results):
            if not isinstance(item, dict):
                continue
            replay = item.get("replay")
            if not isinstance(replay, dict):
                continue
            label = (
                str(item.get("path") or replay.get("file_path") or default_id)
                + f":{item.get('line') or replay.get('site', {}).get('line') or index}"
            )
            packs.append((label, ContextPack.from_replay(replay)))
        if packs:
            return packs
        raise ValueError(
            "apply.json has no results[].replay blocks; re-run conduit apply "
            "with a build that writes the replay artifact"
        )

    # Directory-style wrapper: {"sites":[...]} or {"fixtures":[...]}.
    for key in ("sites", "fixtures"):
        if isinstance(data.get(key), list):
            return _packs_from_payload(data[key], default_id=default_id)

    label = str(data.get("id") or data.get("file_path") or default_id)
    site = data.get("site") if isinstance(data.get("site"), dict) else {}
    if "line" in site or "flagged_line" in data or "function_source" in data or "replay" in data:
        line = site.get("line") or data.get("flagged_line") or data.get("line")
        if line is not None:
            label = f"{data.get('file_path') or site.get('path') or label}:{line}"
        return [(label, ContextPack.from_replay(data))]

    raise ValueError(
        f"unrecognized fixture shape in {default_id!r}: need a site fixture "
        "or apply.json with results[].replay"
    )


def dry_run(pack: ContextPack, *, feedback: str = "") -> SiteReplayResult:
    messages = propose_messages(pack, feedback=feedback)
    tokens = estimate_tokens(messages)
    return SiteReplayResult(
        site=pack.site.key,
        mode="dry",
        attempts=0,
        gate_passed=False,
        tokens=tokens,
        messages=messages,
    )


def live_run(
    pack: ContextPack,
    client: ModelClient,
    *,
    settings: TokenFactorySettings | None = None,
    max_attempts: int = 3,
    with_tests: bool = False,
    test_cmd: str | None = None,
    root: Path | None = None,
) -> SiteReplayResult:
    """Call the LLM up to ``max_attempts``, running splice + import gate each time."""
    settings = settings or TokenFactorySettings.from_env()
    max_attempts = max(1, int(max_attempts))
    feedback = ""
    records: list[AttemptRecord] = []
    total_tokens = 0
    last_messages: list[tuple[str, str]] = []

    with tempfile.TemporaryDirectory(prefix="conduit-replay-") as tmp:
        scratch = Path(tmp)
        work_root = root or scratch / "repo"
        work_root.mkdir(parents=True, exist_ok=True)
        target = work_root / pack.file_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(pack.full_source, encoding="utf-8")

        for attempt in range(1, max_attempts + 1):
            messages = propose_messages(pack, feedback=feedback)
            last_messages = messages
            turns = [ChatMessage(role=role, content=content) for role, content in messages]
            remaining = settings.max_tokens_per_site - total_tokens
            if remaining <= 0:
                records.append(
                    AttemptRecord(
                        attempt=attempt,
                        gate_passed=False,
                        error="token budget exhausted for this site",
                    )
                )
                break
            result = client.chat(
                model=settings.model,
                turns=turns,
                max_tokens=min(2048, remaining),
                enable_thinking=settings.enable_thinking,
            )
            total_tokens += result.total_tokens
            try:
                edit = resolve_line_edits(pack, parse_model_edit(result.content))
                patched, diff, span = splice_edit_with_span(pack, edit)
                cleaned, span = drop_unused_imports(
                    pack.full_source, patched, span, pack.file_path, work_root
                )
                if cleaned != patched:
                    patched, diff = cleaned, unified_diff_for(
                        pack.file_path, pack.full_source, cleaned
                    )
                reject_unknown_sdk_imports(pack, patched)
            except PatchError as exc:
                feedback = str(exc)
                records.append(
                    AttemptRecord(
                        attempt=attempt,
                        gate_passed=False,
                        gate_feedback=feedback,
                        function_diff="",
                        tokens=result.total_tokens,
                        error=feedback,
                    )
                )
                continue
            except Exception as exc:  # noqa: BLE001 — surface to next attempt
                feedback = str(exc)
                records.append(
                    AttemptRecord(
                        attempt=attempt,
                        gate_passed=False,
                        gate_feedback=feedback,
                        tokens=result.total_tokens,
                        error=feedback,
                    )
                )
                continue

            tests_ok: bool | None = None
            test_err = ""
            if with_tests:
                tests_ok, test_err = _run_optional_tests(
                    work_root, pack.file_path, patched, test_cmd
                )
                if not tests_ok:
                    feedback = test_err or "tests failed"
                    records.append(
                        AttemptRecord(
                            attempt=attempt,
                            gate_passed=True,
                            gate_feedback="",
                            function_diff=diff,
                            tokens=result.total_tokens,
                            tests_ok=False,
                            error=feedback,
                        )
                    )
                    continue

            records.append(
                AttemptRecord(
                    attempt=attempt,
                    gate_passed=True,
                    gate_feedback="",
                    function_diff=diff,
                    tokens=result.total_tokens,
                    tests_ok=tests_ok,
                )
            )
            return SiteReplayResult(
                site=pack.site.key,
                mode="live",
                attempts=attempt,
                gate_passed=True,
                tokens=total_tokens,
                messages=last_messages,
                attempt_records=records,
            )

    return SiteReplayResult(
        site=pack.site.key,
        mode="live",
        attempts=len(records),
        gate_passed=False,
        tokens=total_tokens,
        messages=last_messages,
        attempt_records=records,
        error=(records[-1].error if records else "max attempts exhausted"),
    )


def _run_optional_tests(
    root: Path, rel_path: str, patched: str, test_cmd: str | None
) -> tuple[bool, str]:
    if not test_cmd:
        return False, "--with-tests requires --test-cmd"
    target = root / rel_path
    original = target.read_text(encoding="utf-8") if target.exists() else None
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(patched, encoding="utf-8")
    try:
        proc = subprocess.run(
            test_cmd,
            shell=True,
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        if original is None:
            target.unlink(missing_ok=True)
        else:
            target.write_text(original, encoding="utf-8")
    if proc.returncode == 0:
        return True, ""
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return False, out or f"test-cmd exited {proc.returncode}"


def format_messages(messages: list[tuple[str, str]]) -> str:
    parts: list[str] = []
    for role, content in messages:
        parts.append(f"===== {role} =====\n{content.rstrip()}\n")
    return "\n".join(parts)


def format_summary(results: list[SiteReplayResult]) -> str:
    headers = ("site", "attempts", "gate", "tokens")
    rows = [
        (
            item.site,
            str(item.attempts),
            "pass" if item.gate_passed else ("—" if item.mode == "dry" else "fail"),
            str(item.tokens),
        )
        for item in results
    ]
    widths = [len(h) for h in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    sep = "  ".join("-" * widths[i] for i in range(len(headers)))
    body = [
        "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)) for row in rows
    ]
    return "\n".join([line, sep, *body])


def _build_client(settings: TokenFactorySettings) -> TokenFactoryClient:
    return TokenFactoryClient(base_url=settings.base_url, api_key=settings.api_key)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m conduit.apply.replay",
        description=(
            "Replay the apply propose step from a saved apply.json replay block "
            "or a minimal site-fixture JSON. Never prints API keys."
        ),
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry",
        action="store_true",
        help="Print propose messages and a token estimate; no LLM call",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="Call the configured LLM; run import gate + splice in a temp copy",
    )
    parser.add_argument(
        "path",
        type=Path,
        help="Site fixture JSON, apply.json with results[].replay, or a directory of fixtures",
    )
    parser.add_argument(
        "--attempts",
        type=int,
        default=3,
        help="Max propose attempts in --live mode (default 3)",
    )
    parser.add_argument(
        "--with-tests",
        action="store_true",
        help="Also run --test-cmd after a gate-passing splice (off by default)",
    )
    parser.add_argument(
        "--test-cmd",
        default=None,
        help="Shell command for --with-tests (cwd = temp repo copy)",
    )
    parser.add_argument(
        "--feedback",
        default="",
        help="Optional prior-attempt feedback string for --dry message rebuild",
    )
    args = parser.parse_args(argv)

    try:
        packs = load_packs(args.path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    results: list[SiteReplayResult] = []
    if args.dry:
        for _label, pack in packs:
            item = dry_run(pack, feedback=args.feedback)
            results.append(item)
            print(f"### {item.site}")
            print(format_messages(item.messages))
            print(f"token_estimate: {item.tokens}")
            print()
    else:
        settings = TokenFactorySettings.from_env()
        client = _build_client(settings)
        try:
            for _label, pack in packs:
                item = live_run(
                    pack,
                    client,
                    settings=settings,
                    max_attempts=args.attempts,
                    with_tests=args.with_tests,
                    test_cmd=args.test_cmd,
                )
                results.append(item)
                print(f"### {item.site}")
                for record in item.attempt_records:
                    status = "pass" if record.gate_passed else "fail"
                    print(f"attempt {record.attempt}: gate={status} tokens={record.tokens}")
                    if record.gate_feedback:
                        print(f"  gate_feedback:\n{record.gate_feedback}")
                    if record.function_diff:
                        print(f"  function_source diff:\n{record.function_diff}")
                    if record.error and not record.gate_feedback:
                        print(f"  error: {record.error}")
                if item.error and not item.gate_passed:
                    print(f"final: {item.error}")
                print()
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()

    if len(results) > 1 or args.live:
        print("summary")
        print(format_summary(results))
    return 0 if all(r.mode == "dry" or r.gate_passed for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import asdict, dataclass, field, is_dataclass
from pathlib import Path
from typing import Any

from conduit.apply.api_diff import build_api_diff, format_api_diff
from conduit.apply.client import ChatMessage, ModelClient
from conduit.apply.config import TokenFactorySettings, apply_budget_seconds
from conduit.apply.context_bundle import (
    BundleChange,
    BundleGuide,
    BundleSite,
    ContextBundle,
    SignatureInfo,
    ordered_prompt_sections,
)
from conduit.apply.feedback import trim_test_feedback
from conduit.apply.inventory import build_inventory, format_inventory_line
from conduit.apply.models import ContextPack, ImpactSite, SiteResult, SiteStatus
from conduit.apply.scratch import _SCRATCH_IGNORE, scratch_temp_parent
from conduit.apply.signatures import (
    format_usage_example_block,
    new_release_wheel,
    usage_examples_for,
)
from conduit.apply.splice import PatchError, unified_diff_for
from conduit.apply.testmap import (
    changed_line_numbers,
    importing_test_files,
    module_names_for_paths,
)
from conduit.apply.testrun import Baseline, focus, judge, run_tests

ENV_LOOP_MAX_STEPS = "CONDUIT_LOOP_MAX_STEPS"
ENV_LOOP_MAX_ITERATIONS = "CONDUIT_APPLY_LOOP_MAX_ITERATIONS"
ENV_LOOP_REASONING = "CONDUIT_LOOP_REASONING"
ENV_LOOP_SITE_SECONDS = "CONDUIT_LOOP_SITE_SECONDS"
ENV_LOOP_SITE_TOKENS = "CONDUIT_LOOP_SITE_TOKENS"
DEFAULT_MAX_STEPS = 12
DEFAULT_SITE_SECONDS = 300.0
DEFAULT_SITE_TOKENS = 60_000
THINKING_TOKEN_BUDGET = 4_000

_TEST_NAME = re.compile(r"(?:^|/)(test_[^/]+\.py|[^/]+_test\.py)$")
_NEEDS_HUMAN_KINDS = frozenset(
    {"missing_api", "human_decision", "preexisting_failures", "needs_human"}
)
_READ_MAX_CHARS = 12_000
_SEARCH_MAX_HITS = 20
_SEARCH_CONTEXT = 2


@dataclass
class _BestCandidate:
    files: dict[str, str]
    last_diff: str
    failing_count: int
    has_covering_tests: bool
    sdk_still_imported: bool
    test_scope: str
    guards_passed: bool = True


@dataclass
class _LoopState:
    originals: dict[str, str] = field(default_factory=dict)
    current: dict[str, str] = field(default_factory=dict)
    plan_text: str = ""
    justified_paths: set[str] = field(default_factory=set)
    last_diff: str = ""
    last_error: str = ""
    failure_fingerprints: list[str] = field(default_factory=list)
    tokens_used: int = 0
    attempts: int = 0
    escalate_reason: str = ""
    test_scope: str = ""
    edit_checked_by_tests: bool = False
    guards_passed: bool = False
    has_covering_tests: bool = False
    sdk_still_imported: bool = False
    last_failing_count: int = 0
    best: _BestCandidate | None = None


def loop_reasoning_enabled() -> bool:
    raw = os.environ.get(ENV_LOOP_REASONING)
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def loop_site_seconds() -> float:
    raw = os.environ.get(ENV_LOOP_SITE_SECONDS)
    if raw is None or not str(raw).strip():
        return DEFAULT_SITE_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_SITE_SECONDS
    return value if value > 0 else DEFAULT_SITE_SECONDS


def loop_site_tokens() -> int:
    return _env_int(ENV_LOOP_SITE_TOKENS, DEFAULT_SITE_TOKENS)


def loop_max_steps(default: int | None = None) -> int:
    if default is not None:
        return max(1, int(default))
    if os.environ.get(ENV_LOOP_MAX_STEPS):
        return _env_int(ENV_LOOP_MAX_STEPS, DEFAULT_MAX_STEPS)
    if os.environ.get(ENV_LOOP_MAX_ITERATIONS):
        return _env_int(ENV_LOOP_MAX_ITERATIONS, DEFAULT_MAX_STEPS)
    return DEFAULT_MAX_STEPS


def _charge_tokens(result: Any) -> int:
    total = int(getattr(result, "total_tokens", 0) or 0)
    thinking = max(0, int(getattr(result, "thinking_tokens", 0) or 0))
    excess = max(0, thinking - THINKING_TOKEN_BUDGET)
    return max(0, total - excess)


def run_apply_loop(
    bundle: ContextBundle,
    *,
    root: Path,
    client: ModelClient,
    settings: TokenFactorySettings,
    baseline: Baseline | None = None,
    write: bool = False,
    dry_run: bool = False,
    time_limit_seconds: float | None = None,
    max_iterations: int | None = None,
    max_steps: int | None = None,
    token_budget: int | None = None,
    targeted_tests: bool = True,
    impact_sites: list[ImpactSite] | None = None,
) -> Any:
    from conduit.apply.engine import ApplyReport

    site_limit = loop_site_seconds()
    global_limit = (
        time_limit_seconds if time_limit_seconds is not None else apply_budget_seconds()
    )
    steps = loop_max_steps(max_steps if max_steps is not None else max_iterations)
    budget = token_budget if token_budget is not None else loop_site_tokens()
    sites = impact_sites if impact_sites is not None else _sites_from_bundle(bundle)
    report = ApplyReport()
    if dry_run:
        for site in sites:
            report.results.append(
                SiteResult(
                    site=site,
                    status=SiteStatus.DRY_RUN,
                    why="context bundle only (--dry-run); model not called",
                )
            )
        return report
    if not sites:
        return report

    state = _LoopState()
    allowed = _bundle_paths(bundle, sites)
    protected = set(bundle.protected_paths) | _discover_test_paths(root)
    test_cmd = (bundle.test_command or "").strip()
    started = time.monotonic()
    enable_thinking = loop_reasoning_enabled()
    if baseline is not None and baseline.usable:
        report.preexisting = sorted(baseline.failing)

    with tempfile.TemporaryDirectory(
        prefix="conduit-apply-loop-", dir=str(scratch_temp_parent(root))
    ) as tmp:
        scratch = Path(tmp) / "tree"
        shutil.copytree(root, scratch, ignore=shutil.ignore_patterns(*_SCRATCH_IGNORE))
        for rel in allowed:
            path = scratch / rel
            if path.is_file():
                state.originals[rel] = path.read_text(encoding="utf-8")
                state.current[rel] = state.originals[rel]

        feedback = ""
        for step in range(1, steps + 1):
            state.attempts = step
            elapsed = time.monotonic() - started
            if elapsed >= site_limit:
                return _finish_or_escalate(
                    report,
                    sites,
                    state,
                    scratch,
                    root,
                    write=write,
                    test_cmd=test_cmd,
                    reason=_cap_reason(state, "per-site time budget exhausted"),
                )
            if global_limit and elapsed >= global_limit:
                report.timed_out = True
                report.status = "timeout"
                return _finish_or_escalate(
                    report,
                    sites,
                    state,
                    scratch,
                    root,
                    write=write,
                    test_cmd=test_cmd,
                    reason=_cap_reason(state, "apply budget exhausted"),
                )
            if state.tokens_used >= budget:
                return _finish_or_escalate(
                    report,
                    sites,
                    state,
                    scratch,
                    root,
                    write=write,
                    test_cmd=test_cmd,
                    reason=_cap_reason(state, "token budget exhausted"),
                )

            payload, used = _step(
                client,
                settings,
                bundle,
                sites,
                state,
                feedback,
                enable_thinking=enable_thinking,
                has_tests=bool(test_cmd),
            )
            state.tokens_used += used
            report.tokens_used = state.tokens_used
            state.plan_text = str(payload.get("think") or payload.get("plan") or "")
            justified = (
                payload.get("justify_paths") or payload.get("justified_paths") or []
            )
            if isinstance(justified, list):
                state.justified_paths = {
                    str(item).replace("\\", "/") for item in justified if item
                }

            escalate = _human_signal(payload)
            if escalate:
                if state.edit_checked_by_tests:
                    return _finish_or_escalate(
                        report,
                        sites,
                        state,
                        scratch,
                        root,
                        write=write,
                        test_cmd=test_cmd,
                        reason=escalate,
                    )
                feedback = _early_giveup_feedback(escalate, has_tests=bool(test_cmd))
                state.last_error = escalate
                continue

            action = _action_name(payload)
            if action in {"run_tests", "test", "tests"}:
                if not test_cmd:
                    feedback = (
                        "this project has no test command; propose an edit instead"
                    )
                    state.last_error = feedback
                    continue
                ok, output, scope, failing_count = _tool_run_tests(
                    scratch,
                    state,
                    bundle,
                    sites,
                    test_cmd=test_cmd,
                    baseline=baseline,
                    targeted_tests=targeted_tests,
                    selection=payload.get("selection"),
                )
                state.test_scope = scope
                report.test_scope = scope
                state.edit_checked_by_tests = True
                state.last_failing_count = failing_count
                changed = any(
                    state.current.get(path) != state.originals.get(path)
                    for path in state.current
                )
                if state.guards_passed and changed:
                    _remember_candidate(state, failing_count=failing_count)
                if ok and changed and state.guards_passed:
                    covering = _site_has_covering_tests(
                        scratch,
                        state,
                        test_cmd=test_cmd,
                        baseline=baseline,
                        sites=sites,
                    )
                    state.has_covering_tests = covering
                    return _finish_success(
                        report,
                        sites,
                        state,
                        scratch,
                        root,
                        write=write,
                        verified=covering,
                    )
                trimmed = trim_test_feedback(output) if not ok else "tests passed"
                state.last_error = trimmed if not ok else state.last_error
                feedback = _feedback_blob(
                    state,
                    trimmed
                    if not ok
                    else "tests passed; continue with an edit if needed",
                    test_scope=scope,
                )
                continue

            if action in {"read", "read_file"}:
                feedback = _tool_read(scratch, root, payload.get("path") or "")
                state.last_error = ""
                continue

            if action in {"search", "search_symbol"}:
                feedback = _tool_search(
                    scratch,
                    root,
                    str(payload.get("symbol") or payload.get("query") or ""),
                )
                state.last_error = ""
                continue

            if (
                action not in {"edit", "propose_edit", "files", ""}
                and "files" not in payload
            ):
                allowed_actions = (
                    "edit, run_tests, read, or search"
                    if test_cmd
                    else "edit, read, or search"
                )
                feedback = f"unknown action {action!r}; use {allowed_actions}"
                state.last_error = feedback
                continue

            applied, apply_error = _apply_edits(
                scratch, state, payload, allowed, protected
            )
            if apply_error:
                feedback = apply_error
                state.last_error = apply_error
                if _repeated_failure(state, apply_error):
                    return _finish_or_escalate(
                        report,
                        sites,
                        state,
                        scratch,
                        root,
                        write=write,
                        test_cmd=test_cmd,
                        reason=f"same failure repeated: {apply_error}",
                    )
                continue

            check_errors = _universal_checks(
                scratch, state, allowed, protected, applied
            )
            if check_errors:
                msg = "\n".join(check_errors)
                state.last_error = msg
                feedback = _feedback_blob(state, msg, test_scope="")
                if _repeated_failure(state, msg):
                    return _finish_or_escalate(
                        report,
                        sites,
                        state,
                        scratch,
                        root,
                        write=write,
                        test_cmd=test_cmd,
                        reason=f"same failure repeated: {msg}",
                    )
                continue

            guard_error, rewritten = _run_loop_guards(
                scratch, state, sites, applied, bundle
            )
            if guard_error:
                state.guards_passed = False
                state.last_error = guard_error
                feedback = _feedback_blob(state, guard_error, test_scope="guards")
                if _repeated_failure(state, guard_error):
                    return _finish_or_escalate(
                        report,
                        sites,
                        state,
                        scratch,
                        root,
                        write=write,
                        test_cmd=test_cmd,
                        reason=f"same failure repeated: {guard_error}",
                    )
                continue
            if rewritten:
                applied |= rewritten
            state.guards_passed = True
            state.sdk_still_imported = _edit_imports_sdk(state, sites)

            if not test_cmd:
                state.has_covering_tests = False
                state.last_failing_count = 0
                _remember_candidate(state, failing_count=0)
                return _finish_success(
                    report,
                    sites,
                    state,
                    scratch,
                    root,
                    write=write,
                    verified=False,
                )

            final = step == steps
            ok, output, scope, failing_count = _observe(
                scratch,
                state,
                test_cmd=test_cmd,
                baseline=baseline,
                targeted_tests=targeted_tests,
                final=final,
                sites=sites,
            )
            state.edit_checked_by_tests = True
            state.test_scope = scope
            report.test_scope = scope
            state.last_failing_count = failing_count
            covering = _site_has_covering_tests(
                scratch, state, test_cmd=test_cmd, baseline=baseline, sites=sites
            )
            state.has_covering_tests = covering
            _remember_candidate(state, failing_count=failing_count)
            if ok:
                if not final:
                    ok_full, output_full, scope_full, failing_full = _observe(
                        scratch,
                        state,
                        test_cmd=test_cmd,
                        baseline=baseline,
                        targeted_tests=targeted_tests,
                        final=True,
                        sites=sites,
                    )
                    state.test_scope = scope_full
                    report.test_scope = scope_full
                    state.last_failing_count = failing_full
                    _remember_candidate(state, failing_count=failing_full)
                    if ok_full:
                        return _finish_success(
                            report,
                            sites,
                            state,
                            scratch,
                            root,
                            write=write,
                            verified=covering,
                        )
                    output = output_full
                    scope = scope_full
                    failing_count = failing_full
                    ok = False
                else:
                    return _finish_success(
                        report,
                        sites,
                        state,
                        scratch,
                        root,
                        write=write,
                        verified=covering,
                    )

            trimmed = trim_test_feedback(output)
            state.last_error = trimmed
            feedback = _feedback_blob(state, trimmed, test_scope=scope)
            if baseline is not None:
                report.preexisting = sorted(
                    set(report.preexisting or [])
                    | (baseline.failing & _failing_ids(output))
                )
            if _repeated_failure(state, trimmed):
                return _finish_or_escalate(
                    report,
                    sites,
                    state,
                    scratch,
                    root,
                    write=write,
                    test_cmd=test_cmd,
                    reason=f"same failure repeated: {trimmed}",
                )

        return _finish_or_escalate(
            report,
            sites,
            state,
            scratch,
            root,
            write=write,
            test_cmd=test_cmd,
            reason=_cap_reason(state, f"max steps ({steps}) exhausted"),
        )


def run_apply_loop_from_sites(sites: list[ImpactSite], config: Any) -> Any:
    from conduit.apply.engine import ApplyReport

    client = config.client
    owns_client = False
    if client is None and not config.dry_run:
        from conduit.apply.client import TokenFactoryClient

        client = TokenFactoryClient(
            base_url=config.settings.base_url,
            api_key=config.settings.api_key,
        )
        owns_client = True
    try:
        selected = sites if config.max_sites is None else sites[: config.max_sites]
        bundle = _bundle_from_apply(selected, config)
        if client is None and not config.dry_run:
            report = ApplyReport()
            for site in selected:
                report.results.append(
                    SiteResult(
                        site=site,
                        status=SiteStatus.NEEDS_HUMAN,
                        error="no model client available",
                    )
                )
            return report
        assert client is not None or config.dry_run
        return run_apply_loop(
            bundle,
            root=config.root,
            client=client,  # type: ignore[arg-type]
            settings=config.settings,
            baseline=config.baseline,
            write=config.write,
            dry_run=config.dry_run,
            time_limit_seconds=config.time_limit_seconds,
            targeted_tests=config.targeted_tests,
            impact_sites=selected,
        )
    finally:
        if owns_client and client is not None and hasattr(client, "close"):
            client.close()


def _bundle_from_apply(sites: list[ImpactSite], config: Any) -> ContextBundle:
    if sites:
        first = sites[0]
        change = BundleChange(
            kind=first.kind or "migration",
            old=first.old_signature or first.symbol or "",
            new=first.new_signature or "",
            detail=first.change
            or f"{first.dependency} {first.from_version} -> {first.to_version}".strip(),
        )
    else:
        change = BundleChange(kind="", old="", new="")
    old_signatures = {
        site.symbol: SignatureInfo(signature=site.old_signature)
        for site in sites
        if site.symbol and site.old_signature
    }
    new_signatures = {
        site.symbol: SignatureInfo(signature=site.new_signature)
        for site in sites
        if site.symbol and site.new_signature
    }
    protected = tuple(sorted(_discover_test_paths(config.root)))
    guide_parts = [site.change for site in sites if site.change]
    guide = BundleGuide(text="\n".join(dict.fromkeys(guide_parts)))
    bundle_sites = tuple(
        BundleSite(
            path=site.path,
            line=site.line,
            expr=site.expr,
            symbol=site.symbol,
            edited=True,
            call_site_snippet=_snippet_from_root(config.root, site.path, site.line),
            test_files=tuple(
                sorted(
                    rel
                    for rel in protected
                    if rel.startswith("tests/") or "/tests/" in rel
                )[:12]
            ),
        )
        for site in sites
    )
    sdk_inventory, new_usage_example, api_diff_text, api_diff = _sdk_context_from_sites(
        sites, config
    )
    blob = (
        f"{change!r}\n{guide!r}\n{old_signatures!r}\n{new_signatures!r}\n"
        f"{sdk_inventory!r}\n{new_usage_example!r}\n{api_diff_text!r}"
    )
    return ContextBundle(
        change=change,
        guide=guide,
        sites=bundle_sites,
        old_signatures=old_signatures,
        new_signatures=new_signatures,
        test_command=config.test_cmd or "",
        protected_paths=protected,
        approx_tokens=max(1, len(blob) // 4),
        sdk_inventory=sdk_inventory,
        new_usage_example=new_usage_example,
        api_diff=api_diff,
        api_diff_text=api_diff_text,
    )


def _snippet_from_root(root: Path, rel: str, line: int) -> str:
    path = root / rel
    if not path.is_file() or line <= 0:
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    start = max(1, line - 15)
    end = min(len(lines), line + 15)
    return "\n".join(
        f"{start + index}: {text}" for index, text in enumerate(lines[start - 1 : end])
    )


def _sdk_context_from_sites(
    sites: list[ImpactSite], config: Any
) -> tuple[tuple[str, ...], str, str, tuple]:
    if not sites:
        return (), "", "", ()
    package = sites[0].dependency or ""
    related = []
    symbols: list[str] = []
    for site in sites:
        related.extend(
            [
                site.symbol,
                site.expr,
                site.old_signature,
                site.new_signature,
                site.change,
            ]
        )
        if site.symbol:
            symbols.append(site.symbol)
        if site.new_signature:
            symbols.append(site.new_signature)
        if site.old_signature:
            symbols.append(site.old_signature)
    inventory: tuple[str, ...] = ()
    if package:
        try:
            inventory = tuple(
                build_inventory(
                    package,
                    related=related,
                    file_imports="",
                )
            )
        except Exception:  # noqa: BLE001
            inventory = ()
    usage = ""
    search_path: list[Path] = []
    try:
        wheel = new_release_wheel(
            package,
            sites[0].to_version,
            fixtures=getattr(config, "fixtures", None),
            allow_network=bool(getattr(config, "allow_network", False)),
        )
        if wheel is not None:
            search_path.append(wheel)
        usage = format_usage_example_block(usage_examples_for(wheel, symbols))
    except Exception:  # noqa: BLE001
        usage = ""
    old_sigs = {
        site.symbol: site.old_signature
        for site in sites
        if site.symbol and site.old_signature
    }
    try:
        api_diff = build_api_diff(
            old_symbols=symbols,
            old_signatures=old_sigs,
            package=package,
            new_search_path=search_path or None,
            new_inventory=inventory,
        )
        api_diff_text = format_api_diff(api_diff)
    except Exception:  # noqa: BLE001
        api_diff = ()
        api_diff_text = ""
    return inventory, usage, api_diff_text, api_diff


def _sites_from_bundle(bundle: ContextBundle) -> list[ImpactSite]:
    out: list[ImpactSite] = []
    for item in bundle.sites:
        if isinstance(item, ImpactSite):
            out.append(item)
        elif isinstance(item, BundleSite):
            out.append(
                ImpactSite(
                    path=item.path,
                    line=item.line,
                    expr=item.expr,
                    dependency="",
                    from_version="",
                    to_version="",
                    change=bundle.change.detail or bundle.guide.text,
                    confidence="high",
                    source="loop",
                    kind=bundle.change.kind,
                    symbol=item.symbol,
                    old_signature=(
                        bundle.old_signatures[item.symbol].signature
                        if item.symbol in bundle.old_signatures
                        else ""
                    ),
                    new_signature=(
                        bundle.new_signatures[item.symbol].signature
                        if item.symbol in bundle.new_signatures
                        else ""
                    ),
                )
            )
        elif isinstance(item, dict):
            out.append(
                ImpactSite(
                    path=str(item.get("path") or ""),
                    line=int(item.get("line") or 0),
                    expr=str(item.get("expr") or ""),
                    dependency=str(item.get("dependency") or ""),
                    from_version=str(item.get("from_version") or ""),
                    to_version=str(item.get("to_version") or ""),
                    change=str(item.get("change") or ""),
                    confidence=str(item.get("confidence") or "high"),
                    source=str(item.get("source") or "loop"),
                    kind=str(item.get("kind") or ""),
                    symbol=str(item.get("symbol") or ""),
                    old_signature=str(item.get("old_signature") or ""),
                    new_signature=str(item.get("new_signature") or ""),
                )
            )
    return out


def _bundle_paths(bundle: ContextBundle, sites: list[ImpactSite]) -> set[str]:
    paths: set[str] = set()
    for site in sites:
        if site.path:
            paths.add(site.path.replace("\\", "/"))
    for item in bundle.sites:
        if isinstance(item, dict) and item.get("path"):
            paths.add(str(item["path"]).replace("\\", "/"))
        elif isinstance(item, (ImpactSite, BundleSite)) and item.path:
            paths.add(item.path.replace("\\", "/"))
    return paths


def _jsonable(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return {key: _jsonable(item) for key, item in asdict(value).items()}
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _discover_test_paths(root: Path) -> set[str]:
    found: set[str] = set()
    for path in root.rglob("*.py"):
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            continue
        if (
            rel.startswith(("tests/", "checks/"))
            or "/tests/" in rel
            or _TEST_NAME.search(rel)
        ):
            found.add(rel)
    return found


def _step(
    client: ModelClient,
    settings: TokenFactorySettings,
    bundle: ContextBundle,
    sites: list[ImpactSite],
    state: _LoopState,
    feedback: str,
    *,
    enable_thinking: bool,
    has_tests: bool = True,
) -> tuple[dict[str, Any], int]:
    sections = ordered_prompt_sections(bundle)
    actions = [
        '{"think":"...","action":"edit","files":{"path.py":"<full file>"}}',
        '{"think":"...","action":"read","path":"relative/path.py"}',
        '{"think":"...","action":"search","symbol":"Name"}',
        '{"think":"...","action":"needs_human","kind":"missing_api","reason":"..."}',
    ]
    if has_tests:
        actions.insert(
            1,
            '{"think":"...","action":"run_tests","selection":[]}',
        )
    system = (
        "You migrate Python call sites to a new SDK. Each reply is one step.\n"
        "Respond with JSON only. Always include a think field, then one action.\n"
        "Actions:\n" + "\n".join(actions) + "\n"
    )
    if has_tests:
        system += (
            "run_tests with an empty selection runs the full test command; a non-empty "
            "selection narrows via the targeted-test path. Prefer real new-SDK APIs "
            "from sdk_api_diff; do not invent local stub classes for removed symbols."
        )
    else:
        system += (
            "This project has no test command configured; do not call run_tests. "
            "Propose an edit that uses the real new-SDK APIs from sdk_api_diff; "
            "do not invent local stub classes for removed symbols."
        )
    inventory_line = format_inventory_line(bundle.sdk_inventory)
    if inventory_line:
        system += (
            " When target_sdk_inventory is present, prefer those real public names."
        )
    user = {
        "task": sections["task"],
        "api_diff": sections["api_diff"],
        "call_sites": sections["call_sites"],
        "tests": sections["tests"],
        "examples": sections["examples"],
        "files": {path: state.current.get(path, "") for path in sorted(state.current)},
        "feedback": feedback,
        "old_signatures": _jsonable(bundle.old_signatures),
        "new_signatures": _jsonable(bundle.new_signatures),
        "sites": [_site_brief(site) for site in sites],
        "has_tests": has_tests,
    }
    if inventory_line:
        user["target_sdk_inventory"] = inventory_line
        user["sdk_inventory"] = list(bundle.sdk_inventory)
    if bundle.new_usage_example:
        user["target_sdk_usage_example"] = bundle.new_usage_example
    result = client.chat(
        model=settings.model,
        turns=[
            ChatMessage(role="system", content=system),
            ChatMessage(role="user", content=json.dumps(user, ensure_ascii=False)),
        ],
        max_tokens=min(4096, settings.max_tokens_per_site),
        temperature=0.2,
        enable_thinking=enable_thinking,
    )
    return _parse_json_object(result.content), _charge_tokens(result)


def _action_name(payload: dict[str, Any]) -> str:
    if payload.get("needs_human") or payload.get("needs-human"):
        return "needs_human"
    action = str(payload.get("action") or "").strip().lower()
    if action:
        return action
    if isinstance(payload.get("files"), dict) and payload.get("files"):
        return "edit"
    if payload.get("selection") is not None:
        return "run_tests"
    if payload.get("path") and not payload.get("files"):
        return "read"
    if payload.get("symbol") or payload.get("query"):
        return "search"
    return ""


def _early_giveup_feedback(reason: str, *, has_tests: bool = True) -> str:
    next_step = "edit or run_tests first" if has_tests else "propose a real edit first"
    return (
        f"Previous reply gave up ({reason}). Do not give up yet: {next_step}. "
        "The new SDK's exports are listed in api_diff / target_sdk_inventory."
    )


def _site_brief(site: ImpactSite) -> dict[str, Any]:
    return {
        "path": site.path,
        "line": site.line,
        "expr": site.expr,
        "change": site.change,
        "kind": site.kind,
        "symbol": site.symbol,
        "old_signature": site.old_signature,
        "new_signature": site.new_signature,
        "dependency": site.dependency,
    }


def _apply_edits(
    scratch: Path,
    state: _LoopState,
    payload: dict[str, Any],
    allowed: set[str],
    protected: set[str],
) -> tuple[set[str], str]:
    files = payload.get("files")
    if not isinstance(files, dict) or not files:
        edits = payload.get("edits")
        files = {}
        if isinstance(edits, list):
            for item in edits:
                if isinstance(item, dict) and item.get("path") and "content" in item:
                    files[str(item["path"])] = str(item["content"])
    if not files:
        return set(), "model reply missing files"

    permitted = set(allowed) | set(state.justified_paths)
    applied: set[str] = set()
    diffs: list[str] = []
    for raw_path, content in files.items():
        rel = str(raw_path).replace("\\", "/").lstrip("./")
        if rel in protected or _is_test_path(rel, protected):
            return set(), f"edit targets protected test path: {rel}"
        if rel not in permitted:
            return set(), f"edit outside bundle files without plan justification: {rel}"
        before = state.current.get(rel)
        if before is None:
            path = scratch / rel
            before = path.read_text(encoding="utf-8") if path.is_file() else ""
            state.originals.setdefault(rel, before)
        text = content if content.endswith("\n") or content == "" else content + "\n"
        target = scratch / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        state.current[rel] = text
        applied.add(rel)
        diffs.append(unified_diff_for(rel, before, text))
    state.last_diff = "".join(diffs)
    return applied, ""


def _universal_checks(
    scratch: Path,
    state: _LoopState,
    allowed: set[str],
    protected: set[str],
    applied: set[str],
) -> list[str]:
    errors: list[str] = []
    permitted = set(allowed) | set(state.justified_paths)
    for rel in sorted(applied):
        if rel in protected or _is_test_path(rel, protected):
            errors.append(f"test file edited: {rel}")
        if rel not in permitted:
            errors.append(f"edit outside bundle files: {rel}")
        text = state.current.get(rel, "")
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            errors.append(f"{rel} does not compile: {exc}")
            continue
        errors.extend(_import_errors(scratch, rel, tree))
        errors.extend(_duplicate_import_errors(rel, tree))
    return errors


def _run_loop_guards(
    scratch: Path,
    state: _LoopState,
    sites: list[ImpactSite],
    applied: set[str],
    bundle: ContextBundle,
) -> tuple[str, set[str]]:
    from conduit.apply.engine import (
        _drop_fresh_literal_kwargs,
        _reject_dropped_exception_candidate,
        _reject_incomplete_return_shape,
        _reject_leftover_removed_symbol,
        _reject_missing_await,
        _reject_unknown_sdk_imports,
    )

    rewritten: set[str] = set()
    for site in sites:
        rel = site.path.replace("\\", "/")
        if rel not in applied and rel not in state.current:
            continue
        before = state.originals.get(rel, "")
        patched = state.current.get(rel, "")
        stub_error = _reject_local_sdk_stub(site, before, patched)
        if stub_error:
            _revert_files(scratch, state, applied)
            return stub_error, set()
        pack = _pack_for_site(site, before, patched, bundle)
        span = _edit_span(before, patched, site.line)
        try:
            stripped = _drop_fresh_literal_kwargs(pack, patched, span, enforce=True)
            if stripped != patched:
                (scratch / rel).write_text(stripped, encoding="utf-8")
                state.current[rel] = stripped
                state.last_diff = unified_diff_for(rel, before, stripped)
                patched = stripped
                rewritten.add(rel)
            _reject_unknown_sdk_imports(pack, patched)
            _reject_leftover_removed_symbol(site, patched, span, enforce=True)
            _reject_missing_await(pack, patched, span, enforce=True)
            _reject_dropped_exception_candidate(pack, patched, enforce=True)
            _reject_incomplete_return_shape(pack, patched, span, enforce=True)
        except PatchError as exc:
            _revert_files(scratch, state, applied | rewritten)
            return str(exc), set()
    return "", rewritten


def _reject_local_sdk_stub(site: ImpactSite, before: str, after: str) -> str:
    dependency = (site.dependency or "").strip()
    if not dependency:
        return ""
    top = dependency.lower().replace("-", "_")
    symbols = {
        name
        for name in {
            (site.symbol or "").rsplit(".", 1)[-1],
            (site.expr or "").split("(", 1)[0].rsplit(".", 1)[-1],
            (site.old_signature or "").split("(", 1)[0].rsplit(".", 1)[-1],
        }
        if name and name[:1].isupper()
    }
    if not symbols:
        return ""
    removed = _sdk_imports(before, top) - _sdk_imports(after, top)
    if not removed:
        return ""
    defined = _local_defs(after)
    offenders = sorted(symbols & removed & defined)
    if not offenders:
        leaf_removed = {name.rsplit(".", 1)[-1] for name in removed}
        offenders = sorted(symbols & leaf_removed & defined)
    if not offenders:
        return ""
    names = ", ".join(offenders)
    return (
        f"edit removed the {top} import of {names} and defined a local stub "
        f"with the same name; import and use the new SDK API instead"
    )


def _sdk_imports(source: str, top: str) -> set[str]:
    try:
        tree = ast.parse(source or "")
    except SyntaxError:
        return set()
    found: set[str] = set()
    for node in getattr(tree, "body", []):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == top or alias.name.startswith(top + "."):
                    found.add(alias.asname or alias.name.rsplit(".", 1)[-1])
                    found.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module != top and not module.startswith(top + "."):
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                found.add(alias.asname or alias.name)
                found.add(alias.name)
                if module:
                    found.add(f"{module}.{alias.name}")
    return found


def _local_defs(source: str) -> set[str]:
    try:
        tree = ast.parse(source or "")
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in getattr(tree, "body", []):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
    return names


def _pack_for_site(
    site: ImpactSite, before: str, patched: str, bundle: ContextBundle
) -> ContextPack:
    return ContextPack(
        site=site,
        file_path=site.path,
        imports="",
        function_name="",
        function_source="",
        function_start_line=max(1, site.line - 20),
        function_end_line=max(site.line + 20, site.line),
        full_source=before,
        release_diff={
            "return_shape": dict(site.return_shape or {}),
            "old": bundle.change.old,
            "new": bundle.change.new,
        },
        new_signature=site.new_signature,
        new_docstring=site.new_docstring,
        candidates=list(site.candidates or []),
        sdk_inventory=list(bundle.sdk_inventory),
        sdk_allowlist=list(bundle.sdk_inventory),
    )


def _edit_span(before: str, after: str, site_line: int) -> tuple[int, int]:
    before_lines = (before or "").splitlines()
    after_lines = (after or "").splitlines()
    if before_lines == after_lines:
        line = max(1, site_line)
        return line, line
    start = 1
    while (
        start <= len(before_lines)
        and start <= len(after_lines)
        and before_lines[start - 1] == after_lines[start - 1]
    ):
        start += 1
    end_before = len(before_lines)
    end_after = len(after_lines)
    while (
        end_before >= start
        and end_after >= start
        and before_lines[end_before - 1] == after_lines[end_after - 1]
    ):
        end_before -= 1
        end_after -= 1
    end = max(start, end_after, site_line)
    start = min(start, max(1, site_line))
    return start, max(end, start)


def _revert_files(scratch: Path, state: _LoopState, paths: set[str]) -> None:
    for rel in paths:
        original = state.originals.get(rel)
        if original is None:
            continue
        target = scratch / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(original, encoding="utf-8")
        state.current[rel] = original
    state.last_diff = ""


def _edit_imports_sdk(state: _LoopState, sites: list[ImpactSite]) -> bool:
    deps = {(site.dependency or "").strip() for site in sites if site.dependency}
    deps = {dep for dep in deps if dep}
    if not deps:
        return True
    required = False
    for rel, before in state.originals.items():
        for dep in deps:
            top = dep.lower().replace("-", "_")
            if _sdk_imports(before, top):
                required = True
                after = state.current.get(rel, "")
                if not _sdk_imports(after, top) and not re.search(
                    rf"\b{re.escape(top)}\b", after
                ):
                    return False
    if not required:
        return True
    for rel, text in state.current.items():
        for dep in deps:
            top = dep.lower().replace("-", "_")
            if _sdk_imports(text, top) or re.search(rf"\b{re.escape(top)}\b", text):
                return True
    return False


def _import_errors(scratch: Path, rel: str, tree: ast.AST) -> list[str]:
    errors: list[str] = []
    for node in getattr(tree, "body", []):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name.split(".", 1)[0]
                if _stdlib_name(name):
                    continue
                present = (scratch / f"{name}.py").exists() or (scratch / name).exists()
                if present and not _local_module_exists(scratch, name):
                    errors.append(f"{rel}: import does not resolve: {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.level:
            base = Path(rel).parent
            for _ in range(node.level - 1):
                base = base.parent
            module = node.module or ""
            candidate = base.joinpath(*module.split(".")) if module else base
            py_file = scratch / Path(str(candidate) + ".py")
            pkg = scratch / candidate / "__init__.py"
            dir_mod = scratch / candidate
            if not py_file.is_file() and not pkg.is_file() and not dir_mod.is_dir():
                label = ("." * node.level) + (module or "")
                errors.append(f"{rel}: relative import does not resolve: {label}")
    return errors


def _duplicate_import_errors(rel: str, tree: ast.AST) -> list[str]:
    seen: dict[str, int] = {}
    errors: list[str] = []
    for node in getattr(tree, "body", []):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        key = ast.unparse(node)
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            errors.append(f"{rel}: duplicate import: {key}")
    return errors


def _local_module_exists(scratch: Path, name: str) -> bool:
    if not name:
        return False
    return (scratch / f"{name}.py").is_file() or (
        scratch / name / "__init__.py"
    ).is_file()


def _stdlib_name(name: str) -> bool:
    if not name:
        return False
    try:
        import sys

        if name in sys.stdlib_module_names:
            return True
    except Exception:  # noqa: BLE001, S110
        pass
    return name in {
        "abc",
        "ast",
        "asyncio",
        "collections",
        "contextlib",
        "copy",
        "dataclasses",
        "datetime",
        "enum",
        "functools",
        "importlib",
        "io",
        "json",
        "logging",
        "math",
        "os",
        "pathlib",
        "re",
        "sys",
        "threading",
        "time",
        "typing",
        "unittest",
        "uuid",
        "warnings",
    }


def _tool_run_tests(
    scratch: Path,
    state: _LoopState,
    bundle: ContextBundle,
    sites: list[ImpactSite],
    *,
    test_cmd: str,
    baseline: Baseline | None,
    targeted_tests: bool,
    selection: Any,
) -> tuple[bool, str, str, int]:
    if not test_cmd:
        return False, "no test command configured", "none", 0
    requested = _selection_list(selection)
    command = test_cmd
    scope = "full"
    if requested or (targeted_tests and state.current != state.originals):
        narrowed, reason = _loop_targeted_command(
            scratch,
            state,
            test_cmd=test_cmd,
            baseline=baseline,
            sites=sites,
            requested=requested or None,
        )
        if narrowed:
            command = narrowed
            scope = "targeted"
        elif requested:
            scope = f"full({reason})"
        elif not targeted_tests:
            scope = "full"
        else:
            scope = f"full({reason})"
    if baseline is None:
        run = run_tests(command, scratch)
        ok = run.ok
        output = "" if ok else (run.output or "tests failed")
        failing = 0 if ok else max(1, len(run.failing or []))
        return ok, output, scope, failing
    run = run_tests(command, scratch)
    verdict = judge(run, baseline)
    if scope.startswith("targeted"):
        ok = not verdict.new
        output = "" if ok else focus(run, verdict)
        failing = len(verdict.new)
    else:
        ok = verdict.passed
        output = "" if ok else focus(run, verdict)
        failing = len(verdict.new) + len(verdict.missing)
    if not ok and not output:
        output = "tests failed"
    if not ok and failing == 0:
        failing = 1
    return ok, output, scope, failing


def _selection_list(selection: Any) -> list[str]:
    if selection is None:
        return []
    if isinstance(selection, str):
        text = selection.strip()
        return [text] if text else []
    if isinstance(selection, (list, tuple)):
        return [str(item).strip() for item in selection if str(item).strip()]
    return []


def _tool_read(scratch: Path, root: Path, raw_path: str) -> str:
    rel = str(raw_path or "").replace("\\", "/").lstrip("./")
    if not rel or rel.startswith("../") or "/../" in rel:
        return "read error: path must be inside the project"
    for base in (scratch, root):
        path = (base / rel).resolve()
        try:
            path.relative_to(base.resolve())
        except ValueError:
            continue
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return f"read error: {exc}"
        if len(text) > _READ_MAX_CHARS:
            text = text[:_READ_MAX_CHARS] + "\n… (truncated)"
        return f"read {rel}:\n{text}"
    return f"read error: file not found: {rel}"


def _tool_search(scratch: Path, root: Path, symbol: str) -> str:
    query = (symbol or "").strip()
    if not query:
        return "search error: symbol required"
    hits: list[str] = []
    bases = [scratch]
    if root.resolve() != scratch.resolve():
        bases.append(root)
    seen: set[tuple[str, int]] = set()
    for base in bases:
        for path in sorted(base.rglob("*.py")):
            try:
                rel = path.relative_to(base).as_posix()
            except ValueError:
                continue
            if any(part.startswith(".") for part in path.parts):
                continue
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for index, line in enumerate(lines, start=1):
                if query not in line:
                    continue
                key = (rel, index)
                if key in seen:
                    continue
                seen.add(key)
                start = max(1, index - _SEARCH_CONTEXT)
                end = min(len(lines), index + _SEARCH_CONTEXT)
                chunk = "\n".join(
                    f"{start + offset}: {lines[start + offset - 1]}"
                    for offset in range(end - start + 1)
                )
                hits.append(f"{rel}:{index}\n{chunk}")
                if len(hits) >= _SEARCH_MAX_HITS:
                    return "search hits:\n\n" + "\n\n".join(hits)
    if not hits:
        return f"search: no hits for {query!r}"
    return "search hits:\n\n" + "\n\n".join(hits)


def _observe(
    scratch: Path,
    state: _LoopState,
    *,
    test_cmd: str,
    baseline: Baseline | None,
    targeted_tests: bool,
    final: bool,
    sites: list[ImpactSite],
) -> tuple[bool, str, str, int]:
    command = test_cmd
    scope = "full"
    if not final and targeted_tests:
        narrowed, reason = _loop_targeted_command(
            scratch, state, test_cmd=test_cmd, baseline=baseline, sites=sites
        )
        if narrowed:
            command = narrowed
            scope = "targeted"
        else:
            scope = f"full({reason})"

    if baseline is None:
        run = run_tests(command, scratch)
        ok = run.ok
        output = "" if ok else (run.output or "tests failed")
        failing = 0 if ok else max(1, len(run.failing or []))
        return ok, output, scope, failing

    run = run_tests(command, scratch)
    verdict = judge(run, baseline)
    if scope.startswith("targeted"):
        ok = not verdict.new
        output = "" if ok else focus(run, verdict)
        failing = len(verdict.new)
    else:
        ok = verdict.passed
        output = "" if ok else focus(run, verdict)
        failing = len(verdict.new) + len(verdict.missing)
    if not ok and not output:
        output = "tests failed"
    if not ok and failing == 0:
        failing = 1
    return ok, output, scope, failing


def _loop_targeted_command(
    scratch: Path,
    state: _LoopState,
    *,
    test_cmd: str,
    baseline: Baseline | None,
    sites: list[ImpactSite],
    requested: list[str] | None = None,
) -> tuple[str | None, str]:
    from conduit.apply.engine import ApplyConfig, _targeted_command
    from conduit.apply.selection import select_iteration_tests

    if requested:
        selection = select_iteration_tests(
            test_cmd,
            scratch,
            changed_lines={
                path: changed_line_numbers(
                    state.originals.get(path, ""), state.current.get(path, "")
                )
                or set()
                for path in state.current
            },
            line_hits=baseline.line_hits if baseline is not None else None,
            changed_paths=set(state.current),
            requested=requested,
            known_nodes=set(baseline.outcomes) if baseline is not None else None,
        )
        return selection.command, selection.reason

    if baseline is None:
        return None, "map-missing"
    cov = baseline.line_hits
    if not cov.collected and not cov.lines:
        return None, "map-missing"
    accepted: dict[int, dict[str, Any]] = {}
    originals = dict(state.originals)
    for index, site in enumerate(sites):
        accepted[index] = {"site": site}
    config = ApplyConfig(
        root=scratch,
        settings=TokenFactorySettings(base_url="http://loop.invalid/", api_key=""),
        test_cmd=test_cmd,
        baseline=baseline,
        targeted_tests=True,
    )
    return _targeted_command(config, scratch, accepted, originals)


def _site_has_covering_tests(
    scratch: Path,
    state: _LoopState,
    *,
    test_cmd: str,
    baseline: Baseline | None,
    sites: list[ImpactSite],
) -> bool:
    if not test_cmd:
        return False
    if baseline is not None:
        covering = _covering_tests(baseline, scratch, state.originals, state.current)
        if covering:
            return True
    narrowed, _reason = _loop_targeted_command(
        scratch, state, test_cmd=test_cmd, baseline=baseline, sites=sites
    )
    if narrowed:
        return True
    for site in sites:
        stem = Path(site.path).stem
        for path in scratch.rglob("*.py"):
            try:
                rel = path.relative_to(scratch).as_posix()
            except ValueError:
                continue
            if not (
                rel.startswith("tests/")
                or "/tests/" in rel
                or path.name.startswith("test_")
                or path.name.endswith("_test.py")
            ):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if stem and (f"import {stem}" in text or f"from {stem}" in text):
                return True
    return False


def _covering_tests(
    baseline: Baseline,
    scratch: Path,
    originals: dict[str, str],
    current: dict[str, str],
) -> set[str]:
    changes: dict[str, set[int]] = {}
    for path, before in originals.items():
        after = current.get(path, before)
        linenos = changed_line_numbers(before, after) or set(
            range(1, before.count("\n") + 2)
        )
        if linenos:
            changes.setdefault(path.replace("\\", "/"), set()).update(linenos)
    nodes = set(baseline.line_hits.tests_for_changes(changes))
    modules = module_names_for_paths(set(changes))
    for prefix in importing_test_files(scratch, modules):
        for test in baseline.failing | set(baseline.outcomes):
            if test.startswith((prefix, prefix.rstrip(":"))):
                nodes.add(test)
    return nodes


def _cap_reason(state: _LoopState, cap: str) -> str:
    prior = (state.last_error or "").strip()
    if prior and prior != cap:
        return f"{prior}; {cap}"
    return cap


def _remember_candidate(state: _LoopState, *, failing_count: int) -> None:
    if not state.guards_passed or not state.sdk_still_imported:
        return
    changed = any(
        state.current.get(path) != state.originals.get(path) for path in state.current
    )
    if not changed:
        return
    candidate = _BestCandidate(
        files=dict(state.current),
        last_diff=state.last_diff,
        failing_count=max(0, int(failing_count)),
        has_covering_tests=state.has_covering_tests,
        sdk_still_imported=state.sdk_still_imported,
        test_scope=state.test_scope,
        guards_passed=True,
    )
    best = state.best
    if best is None or candidate.failing_count < best.failing_count:
        state.best = candidate


def _restore_candidate(
    scratch: Path, state: _LoopState, candidate: _BestCandidate
) -> None:
    for rel, text in candidate.files.items():
        target = scratch / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        state.current[rel] = text
    state.last_diff = candidate.last_diff
    state.guards_passed = candidate.guards_passed
    state.has_covering_tests = candidate.has_covering_tests
    state.sdk_still_imported = candidate.sdk_still_imported
    state.test_scope = candidate.test_scope
    state.last_failing_count = candidate.failing_count


def _finish_or_escalate(
    report: Any,
    sites: list[ImpactSite],
    state: _LoopState,
    scratch: Path,
    root: Path,
    *,
    write: bool,
    test_cmd: str,
    reason: str,
) -> Any:
    candidate = state.best
    if candidate is None:
        return _escalate_all(report, sites, state, reason)
    _restore_candidate(scratch, state, candidate)
    if not test_cmd:
        return _success(
            report,
            sites,
            state,
            scratch,
            root,
            write=write,
            verified=False,
        )
    if candidate.failing_count > 0:
        return _success(
            report,
            sites,
            state,
            scratch,
            root,
            write=write,
            verified=False,
            needs_review=True,
            review_reason=reason,
        )
    return _finish_success(
        report,
        sites,
        state,
        scratch,
        root,
        write=write,
        verified=candidate.has_covering_tests,
    )


def _finish_success(
    report: Any,
    sites: list[ImpactSite],
    state: _LoopState,
    scratch: Path,
    root: Path,
    *,
    write: bool,
    verified: bool,
) -> Any:
    if verified and state.has_covering_tests:
        return _success(
            report,
            sites,
            state,
            scratch,
            root,
            write=write,
            verified=True,
        )
    if state.guards_passed and state.sdk_still_imported:
        return _success(
            report,
            sites,
            state,
            scratch,
            root,
            write=write,
            verified=False,
        )
    reason = "no covering tests"
    if not state.guards_passed:
        reason = state.last_error or "guards did not pass"
    elif not state.sdk_still_imported:
        reason = "edit no longer imports the target SDK"
    return _escalate_all(report, sites, state, reason)


def _success(
    report: Any,
    sites: list[ImpactSite],
    state: _LoopState,
    scratch: Path,
    root: Path,
    *,
    write: bool,
    verified: bool,
    needs_review: bool = False,
    review_reason: str = "",
) -> Any:
    if needs_review:
        status = SiteStatus.FIXED_NEEDS_REVIEW
        why = "loop apply kept the best guard-passing edit; tests still fail"
        if review_reason:
            why = f"{why} ({review_reason})"
    elif verified:
        status = SiteStatus.FIXED_VERIFIED
        why = "loop apply verified by tests"
    else:
        status = SiteStatus.FIXED_UNVERIFIED
        why = "loop apply completed without covering tests"
    if write:
        for rel, text in state.current.items():
            if text != state.originals.get(rel):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
    for site in sites:
        report.results.append(
            SiteResult(
                site=site,
                status=status,
                why=why,
                diff=state.last_diff,
                attempts=state.attempts,
            )
        )
    report.tokens_used = state.tokens_used
    report.test_scope = state.test_scope
    return report


def _escalate_all(
    report: Any,
    sites: list[ImpactSite],
    state: _LoopState,
    reason: str,
) -> Any:
    state.escalate_reason = reason
    for site in sites:
        report.results.append(
            SiteResult(
                site=site,
                status=SiteStatus.NEEDS_HUMAN,
                why="",
                diff=state.last_diff,
                attempts=state.attempts,
                error=reason,
            )
        )
    report.tokens_used = state.tokens_used
    report.test_scope = state.test_scope
    return report


def _human_signal(payload: dict[str, Any]) -> str:
    action = str(payload.get("action") or "").strip().lower()
    if (
        action == "needs_human"
        or payload.get("needs_human")
        or payload.get("needs-human")
    ):
        kind = str(payload.get("kind") or "needs_human")
        reason = str(payload.get("reason") or payload.get("error") or "").strip()
        if kind == "missing_api":
            return reason or "replacement API is missing"
        if kind == "human_decision":
            return reason or "value needs a human decision"
        if kind == "preexisting_failures":
            return reason or "tests already failing before the change"
        return reason or "needs human review"
    kind = str(payload.get("kind") or "")
    if kind in _NEEDS_HUMAN_KINDS and not payload.get("files"):
        reason = str(payload.get("reason") or payload.get("error") or "").strip()
        if kind == "missing_api":
            return reason or "replacement API is missing"
        return reason or "needs human review"
    return ""


def _repeated_failure(state: _LoopState, message: str) -> bool:
    fingerprint = _fingerprint(message)
    if not fingerprint:
        return False
    state.failure_fingerprints.append(fingerprint)
    return state.failure_fingerprints.count(fingerprint) >= 2


def _fingerprint(message: str) -> str:
    text = re.sub(r"\s+", " ", (message or "").strip())
    if not text:
        return ""
    return text[:500]


def _feedback_blob(state: _LoopState, error: str, *, test_scope: str) -> str:
    parts = [
        f"test_scope: {test_scope or 'checks-only'}",
        "check/test errors:",
        error,
        "current diff:",
        state.last_diff or "(none)",
        "think:",
        state.plan_text or "(none)",
    ]
    return "\n".join(parts)


def _parse_json_object(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if not raw:
        return {}
    candidate = raw
    fenced = re.search(r"```(?:json)?\s*\n(.*?)```", raw, re.DOTALL | re.IGNORECASE)
    if fenced:
        candidate = fenced.group(1).strip()
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(candidate[start : end + 1])
            except json.JSONDecodeError:
                return {"think": raw, "plan": raw}
        else:
            return {"think": raw, "plan": raw}
    return data if isinstance(data, dict) else {"think": raw, "plan": raw}


def _is_test_path(rel: str, protected: set[str]) -> bool:
    if rel in protected:
        return True
    return bool(
        rel.startswith(("tests/", "checks/"))
        or "/tests/" in rel
        or _TEST_NAME.search(rel)
    )


def _failing_ids(output: str) -> set[str]:
    found: set[str] = set()
    for match in re.finditer(r"^(?:FAILED|ERROR) (\S+)", output or "", re.MULTILINE):
        found.add(match.group(1))
    return found


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default

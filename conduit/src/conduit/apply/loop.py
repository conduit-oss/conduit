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

from conduit.apply.client import ChatMessage, ModelClient
from conduit.apply.config import TokenFactorySettings, apply_budget_seconds
from conduit.apply.context_bundle import (
    BundleChange,
    BundleGuide,
    BundleSite,
    ContextBundle,
    SignatureInfo,
)
from conduit.apply.feedback import trim_test_feedback
from conduit.apply.inventory import build_inventory, format_inventory_line
from conduit.apply.models import ImpactSite, SiteResult, SiteStatus
from conduit.apply.scratch import _SCRATCH_IGNORE, scratch_temp_parent
from conduit.apply.signatures import (
    format_usage_example_block,
    new_release_wheel,
    usage_examples_for,
)
from conduit.apply.splice import unified_diff_for
from conduit.apply.testmap import (
    changed_line_numbers,
    importing_test_files,
    module_names_for_paths,
)
from conduit.apply.testrun import Baseline, focus, judge, run_tests

ENV_LOOP_MAX_ITERATIONS = "CONDUIT_APPLY_LOOP_MAX_ITERATIONS"
DEFAULT_MAX_ITERATIONS = 4

_TEST_NAME = re.compile(r"(?:^|/)(test_[^/]+\.py|[^/]+_test\.py)$")
_NEEDS_HUMAN_KINDS = frozenset(
    {"missing_api", "human_decision", "preexisting_failures", "needs_human"}
)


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
    token_budget: int | None = None,
    targeted_tests: bool = True,
    impact_sites: list[ImpactSite] | None = None,
) -> Any:
    from conduit.apply.engine import ApplyReport

    if time_limit_seconds is None:
        time_limit_seconds = apply_budget_seconds()
    iterations = (
        max_iterations
        if max_iterations is not None
        else _env_int(ENV_LOOP_MAX_ITERATIONS, DEFAULT_MAX_ITERATIONS)
    )
    budget = (
        token_budget
        if token_budget is not None
        else max(1, settings.max_tokens_per_site * max(1, len(bundle.sites) or 1))
    )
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

        if test_cmd and baseline is not None and baseline.usable and baseline.failing:
            covering = _covering_tests(
                baseline, scratch, state.originals, state.current
            )
            if covering and covering <= baseline.failing:
                return _escalate_all(
                    report,
                    sites,
                    state,
                    "tests already failing before the change",
                )

        feedback = ""
        for iteration in range(1, iterations + 1):
            state.attempts = iteration
            if (
                time_limit_seconds
                and (time.monotonic() - started) >= time_limit_seconds
            ):
                report.timed_out = True
                report.status = "timeout"
                return _escalate_all(
                    report, sites, state, state.last_error or "apply budget exhausted"
                )
            if state.tokens_used >= budget:
                return _escalate_all(
                    report,
                    sites,
                    state,
                    state.last_error or "token budget exhausted",
                )

            plan_payload, plan_tokens = _think(
                client, settings, bundle, sites, state, feedback
            )
            state.tokens_used += plan_tokens
            report.tokens_used = state.tokens_used
            escalate = _human_signal(plan_payload)
            if escalate:
                if state.edit_checked_by_tests:
                    return _escalate_all(report, sites, state, escalate)
                feedback = _early_giveup_feedback(escalate)
                state.last_error = escalate
                continue

            act_payload, act_tokens = _act(
                client, settings, bundle, sites, state, feedback
            )
            state.tokens_used += act_tokens
            report.tokens_used = state.tokens_used
            escalate = _human_signal(act_payload)
            if escalate:
                if state.edit_checked_by_tests:
                    return _escalate_all(report, sites, state, escalate)
                feedback = _early_giveup_feedback(escalate)
                state.last_error = escalate
                continue

            applied, apply_error = _apply_edits(
                scratch, state, act_payload, allowed, protected
            )
            if apply_error:
                feedback = apply_error
                state.last_error = apply_error
                if _repeated_failure(state, apply_error):
                    return _escalate_all(
                        report, sites, state, f"same failure repeated: {apply_error}"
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
                    return _escalate_all(
                        report, sites, state, f"same failure repeated: {msg}"
                    )
                continue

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

            final = iteration == iterations
            ok, output, scope = _observe(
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
            if ok:
                if not final:
                    ok_full, output_full, scope_full = _observe(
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
                    if ok_full:
                        return _success(
                            report,
                            sites,
                            state,
                            scratch,
                            root,
                            write=write,
                            verified=True,
                        )
                    output = output_full
                    scope = scope_full
                    ok = False
                else:
                    return _success(
                        report,
                        sites,
                        state,
                        scratch,
                        root,
                        write=write,
                        verified=True,
                    )

            trimmed = trim_test_feedback(output)
            state.last_error = trimmed
            feedback = _feedback_blob(state, trimmed, test_scope=scope)
            if baseline is not None:
                report.preexisting = list(baseline.failing & _failing_ids(output))
            if _repeated_failure(state, trimmed):
                return _escalate_all(
                    report, sites, state, f"same failure repeated: {trimmed}"
                )

        return _escalate_all(
            report,
            sites,
            state,
            state.last_error or f"max iterations ({iterations}) exhausted",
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
        )
        for site in sites
    )
    sdk_inventory, new_usage_example = _sdk_context_from_sites(sites, config)
    blob = (
        f"{change!r}\n{guide!r}\n{old_signatures!r}\n{new_signatures!r}\n"
        f"{sdk_inventory!r}\n{new_usage_example!r}"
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
    )


def _sdk_context_from_sites(
    sites: list[ImpactSite], config: Any
) -> tuple[tuple[str, ...], str]:
    if not sites:
        return (), ""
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
    try:
        wheel = new_release_wheel(
            package,
            sites[0].to_version,
            fixtures=getattr(config, "fixtures", None),
            allow_network=bool(getattr(config, "allow_network", False)),
        )
        usage = format_usage_example_block(usage_examples_for(wheel, symbols))
    except Exception:  # noqa: BLE001
        usage = ""
    return inventory, usage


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


def _sdk_prompt_bits(bundle: ContextBundle) -> tuple[str, dict[str, Any]]:
    inventory_line = format_inventory_line(bundle.sdk_inventory)
    usage_block = (bundle.new_usage_example or "").strip()
    system_extra = ""
    if inventory_line:
        system_extra += (
            " When target_sdk_inventory is present, prefer those real public names "
            "from the new SDK; do not invent import paths or names."
        )
    if usage_block:
        system_extra += (
            " When target_sdk_usage_example is present, mirror that new-SDK call "
            "pattern; do not invent a different usage style."
        )
    user_extra: dict[str, Any] = {}
    if inventory_line:
        user_extra["sdk_inventory"] = list(bundle.sdk_inventory)
        user_extra["target_sdk_inventory"] = inventory_line
    if usage_block:
        user_extra["new_usage_example"] = usage_block
        user_extra["target_sdk_usage_example"] = usage_block
    return system_extra, user_extra


def _think(
    client: ModelClient,
    settings: TokenFactorySettings,
    bundle: ContextBundle,
    sites: list[ImpactSite],
    state: _LoopState,
    feedback: str,
) -> tuple[dict[str, Any], int]:
    system_extra, user_extra = _sdk_prompt_bits(bundle)
    system = (
        "You plan a migration fix for one or more Python call sites.\n"
        "Respond with JSON only:\n"
        '{"plan": "<short per-site plan>", "justify_paths": ["extra/path.py"]}\n'
        "justify_paths lists files outside the bundle that must be edited, "
        "with reason in plan.\n"
        "If a replacement API is missing, respond "
        '{"needs_human": true, "kind": "missing_api", "reason": "..."}.\n'
        "If a value needs a human decision, respond "
        '{"needs_human": true, "kind": "human_decision", "reason": "..."}.'
        + system_extra
    )
    user = {
        "change": _jsonable(bundle.change),
        "guide": _jsonable(bundle.guide),
        "sites": [_site_brief(site) for site in sites],
        "old_signatures": _jsonable(bundle.old_signatures),
        "new_signatures": _jsonable(bundle.new_signatures),
        "files": {path: state.current.get(path, "") for path in sorted(state.current)},
        "feedback": feedback,
        **user_extra,
    }
    result = client.chat(
        model=settings.model,
        turns=[
            ChatMessage(role="system", content=system),
            ChatMessage(role="user", content=json.dumps(user, ensure_ascii=False)),
        ],
        max_tokens=min(1024, max(256, settings.max_tokens_per_site // 4)),
        temperature=0.2,
        enable_thinking=settings.enable_thinking,
    )
    payload = _parse_json_object(result.content)
    state.plan_text = str(payload.get("plan") or result.content or "")
    justified = payload.get("justify_paths") or payload.get("justified_paths") or []
    if isinstance(justified, list):
        state.justified_paths = {
            str(item).replace("\\", "/") for item in justified if item
        }
    return payload, result.total_tokens


def _act(
    client: ModelClient,
    settings: TokenFactorySettings,
    bundle: ContextBundle,
    sites: list[ImpactSite],
    state: _LoopState,
    feedback: str,
) -> tuple[dict[str, Any], int]:
    system_extra, user_extra = _sdk_prompt_bits(bundle)
    system = (
        "You apply a migration fix by returning full new file contents.\n"
        "Respond with JSON only:\n"
        '{"files": {"path.py": "<full new file text>"}}\n'
        "Only edit files listed in the request (plus justify_paths from the plan).\n"
        "If a replacement API is missing, respond "
        '{"needs_human": true, "kind": "missing_api", "reason": "..."}.\n'
        "If a value needs a human decision, respond "
        '{"needs_human": true, "kind": "human_decision", "reason": "..."}.'
        + system_extra
    )
    user = {
        "plan": state.plan_text,
        "justify_paths": sorted(state.justified_paths),
        "change": _jsonable(bundle.change),
        "guide": _jsonable(bundle.guide),
        "sites": [_site_brief(site) for site in sites],
        "old_signatures": _jsonable(bundle.old_signatures),
        "new_signatures": _jsonable(bundle.new_signatures),
        "files": {path: state.current.get(path, "") for path in sorted(state.current)},
        "feedback": feedback,
        **user_extra,
    }
    result = client.chat(
        model=settings.model,
        turns=[
            ChatMessage(role="system", content=system),
            ChatMessage(role="user", content=json.dumps(user, ensure_ascii=False)),
        ],
        max_tokens=min(4096, settings.max_tokens_per_site),
        temperature=0.2,
        enable_thinking=settings.enable_thinking,
    )
    return _parse_json_object(result.content), result.total_tokens


def _early_giveup_feedback(reason: str) -> str:
    return (
        f"Previous reply gave up ({reason}). Do not give up yet: propose a real "
        "edit and let tests check it first. The new SDK's exports are listed in "
        "the context (target_sdk_inventory / sdk_inventory)."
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


def _observe(
    scratch: Path,
    state: _LoopState,
    *,
    test_cmd: str,
    baseline: Baseline | None,
    targeted_tests: bool,
    final: bool,
    sites: list[ImpactSite],
) -> tuple[bool, str, str]:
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
        return ok, output, scope

    run = run_tests(command, scratch)
    verdict = judge(run, baseline)
    if scope.startswith("targeted"):
        ok = not verdict.new
        output = "" if ok else focus(run, verdict)
    else:
        ok = verdict.passed
        output = "" if ok else focus(run, verdict)
    if not ok and not output:
        output = "tests failed"
    return ok, output, scope


def _loop_targeted_command(
    scratch: Path,
    state: _LoopState,
    *,
    test_cmd: str,
    baseline: Baseline | None,
    sites: list[ImpactSite],
) -> tuple[str | None, str]:
    from conduit.apply.engine import ApplyConfig, _targeted_command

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
        for test in baseline.failing:
            if test.startswith((prefix, prefix.rstrip(":"))):
                nodes.add(test)
    return nodes


def _success(
    report: Any,
    sites: list[ImpactSite],
    state: _LoopState,
    scratch: Path,
    root: Path,
    *,
    write: bool,
    verified: bool,
) -> Any:
    status = SiteStatus.FIXED_VERIFIED if verified else SiteStatus.FIXED_UNVERIFIED
    why = (
        "loop apply verified by tests"
        if verified
        else "loop apply completed without running tests"
    )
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
    if not payload.get("needs_human") and not payload.get("needs-human"):
        kind = str(payload.get("kind") or "")
        if kind not in _NEEDS_HUMAN_KINDS:
            return ""
    kind = str(payload.get("kind") or "needs_human")
    reason = str(payload.get("reason") or payload.get("error") or "").strip()
    if kind == "missing_api":
        return reason or "replacement API is missing"
    if kind == "human_decision":
        return reason or "value needs a human decision"
    if kind == "preexisting_failures":
        return reason or "tests already failing before the change"
    return reason or "needs human review"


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
        "plan:",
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
                return {"plan": raw}
        else:
            return {"plan": raw}
    return data if isinstance(data, dict) else {"plan": raw}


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

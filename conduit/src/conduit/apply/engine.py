"""Propose → splice → verify loop for each impact site."""

from __future__ import annotations

import ast
import errno
import logging
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

log = logging.getLogger("conduit.apply.engine")


from conduit.apply.change_why import caught, caught_keys, change_why
from conduit.apply.client import ChatMessage, ModelClient
from conduit.apply.config import TokenFactorySettings
from conduit.apply.context import (
    ContextError,
    build_context_pack,
    class_body_field_span,
    enclosing_function,
    is_import_span,
    module_statement,
    name_uses,
    removed_names,
    span_consumes_call_result,
)
from conduit.apply.covered import (
    LineRecord,
    block_reach,
    describe,
    recording,
    tests_ran,
)
from conduit.apply.dropped import (
    DROPPED,
    content_dropped,
    delete_record_field,
    import_swap_why,
    record_field_use_sites,
    splat_record_field,
)
from conduit.apply.feedback import trim_test_feedback
from conduit.apply.inventory import (
    build_allowlist,
    build_inventory,
    import_feedback,
    inventory_token_estimate,
    is_imports_failure,
    package_root,
    unknown_sdk_imports,
)
from conduit.apply.models import ContextPack, ImpactSite, SiteResult, SiteStatus
from conduit.apply.nonecheck import NONE_CHECK
from conduit.apply.plain import plain_why
from conduit.apply.producers import repo_producers
from conduit.apply.prompts import propose_messages, summarize_messages
from conduit.apply.scratch import _SCRATCH_IGNORE, scratch_temp_parent
from conduit.apply.signatures import (
    _modules,
    literal_value,
    new_release_wheel,
    signatures_for,
)
from conduit.apply.splice import (
    ModelEdit,
    PatchError,
    dedupe_added_imports,
    parse_model_edit,
    resolve_line_edits,
    splice_edit_with_span,
    unified_diff_for,
)
from conduit.apply.surface import (
    clear_surface_cache,
    format_surface_feedback,
    surface_findings,
)
from conduit.apply.testmap import (
    LineHitMap,
    changed_line_numbers,
    importing_test_files,
    module_names_for_paths,
)
from conduit.apply.testrun import (
    Baseline,
    command_could_not_run,
    command_could_not_run_note,
    describe_preexisting,
    focus,
    isolate_pytest,
    judge,
    run_tests,
    select_pytest,
)
from conduit.apply.typecheck import FLOWS, parameter_brief, structured_requirements
from conduit.apply.unused import drop_unused_imports
from conduit.apply.verify import remaining_breaks

# Optional hook: given root + site + patched file text, return True if the site
# is no longer flagged. Unit tests inject this; the CLI uses impact re-check.
SiteClearedCheck = Callable[[Path, ImpactSite, str], bool]


@dataclass
class _RouteState:
    """Accepted batch rewrites, and recheck findings that belong to one of them.

    A masked or missing attribute read inside a helper is reported on the site
    being checked. When that read sits in another site's rewrite, it is that
    rewrite's finding: the site is retried with the text, and it is not verified
    while the read is still in its rewrite.
    """

    accepted: dict[int, dict[str, Any]]
    key: int = 0
    pending: dict[int, list[str]] = field(default_factory=dict)
    traced: dict[int, list[str]] = field(default_factory=dict)
    #: Sites not rewritten yet (key -> site, its original line text). A finding in
    #: one of their functions is that site's to fix, not the producer's.
    upcoming: dict[int, tuple[ImpactSite, str]] = field(default_factory=dict)
    #: Findings handed to an upcoming site; they go into its prompt.
    deferred: dict[int, list[str]] = field(default_factory=dict)
    #: Sites already given their one final-recheck retry.
    retried: set[int] = field(default_factory=set)
    #: key -> keys of the sites this one depends on (its callers, or the import
    #: or definition it uses), outside its own dependency cycle.
    feeders: dict[int, list[int]] = field(default_factory=dict)
    #: (consumer, producer) -> "call" or "import", for the reason text.
    edge_kind: dict[tuple[int, int], str] = field(default_factory=dict)
    #: key -> every site rewritten before it whose finished code it builds on.
    producers: dict[int, list[int]] = field(default_factory=dict)


@dataclass
class ApplyConfig:
    root: Path
    settings: TokenFactorySettings
    dry_run: bool = False
    write: bool = False
    test_cmd: str | None = None
    client: ModelClient | None = None
    site_cleared: SiteClearedCheck | None = None
    #: When True and ``site_cleared`` is unset, re-run ``collect_impacts`` on a
    #: scratch copy of the tree with the patch applied.
    recheck_impact: bool = False
    fixtures: Path | None = None
    allow_network: bool = False
    max_sites: int | None = None
    #: Batch only: cross-site recheck findings routed back to the rewrite that contains them.
    routes: _RouteState | None = None
    #: Per-test outcomes on the PR's base state; tests that failed there do not
    #: count against a rewrite (see ``conduit.apply.testrun``).
    baseline: Baseline | None = None
    #: Wall-clock budget for the whole apply. When hit, partial work is kept and
    #: the report is still produced with ``status: "timeout"``.
    time_limit_seconds: float | None = None
    #: When True (default), retry loops use the baseline line-hit map to run only
    #: tests that cover changed lines. The final verdict always uses the full suite.
    targeted_tests: bool = True
    #: path -> every impact line in this apply. An import-site rewrite must not
    #: edit another site's line; those keep their own prompt.
    site_lines: dict[str, frozenset[int]] = field(default_factory=dict)


@dataclass
class ApplyReport:
    results: list[SiteResult] = field(default_factory=list)
    tokens_used: int = 0
    #: Set only when a baseline was given: failures of the last test run that
    #: also failed on the base, and those that did not.
    preexisting: list[str] | None = None
    new_failures: list[str] | None = None
    #: Tests that passed on the base and did not run. Not serialized; bisection
    #: uses it so a collection error is not the same failure as a missing test
    #: that actually failed.
    missing: list[str] = field(default_factory=list)
    #: Model calls this run made: endpoint (host and path), model, thinking
    #: setting, call count and tokens, one entry per model and setting.
    model_calls: list[dict[str, Any]] = field(default_factory=list)
    #: Extra test runs used to separate a failing rewrite from the ones that pass,
    #: and how long those runs took. The first run of the whole batch is not counted.
    retest_runs: int = 0
    retest_seconds: float = 0.0
    #: New failures that passed when run once on their own, without the line recorder.
    flaky: list[str] = field(default_factory=list)
    #: Set when the traced run failed and the pass/fail run did not.
    trace_note: str = ""
    #: Why the test command never started (exit 126/127 or spawn error). Empty when
    #: the suite actually ran. Kept rewrites stay unverified / not covered.
    suite_blocked: str = ""
    #: True when ``time_limit_seconds`` stopped the run; partial edits are kept.
    timed_out: bool = False
    #: ``"timeout"`` when timed out; otherwise empty (success/failure from sites).
    status: str = ""
    #: How the last non-final ``_check`` chose tests: ``full`` or ``targeted``.
    test_scope: str = ""
    final_outcomes: dict[str, str] = field(default_factory=dict)

    @property
    def preexisting_note(self) -> str:
        return describe_preexisting(self.preexisting or [])

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "results": [item.to_dict() for item in self.results],
            "tokens_used": self.tokens_used,
            "summary": {
                status.value: sum(1 for r in self.results if r.status == status)
                for status in SiteStatus
            },
        }
        if self.status:
            data["status"] = self.status
        if self.timed_out:
            data["timed_out"] = True
        if self.test_scope:
            data["test_scope"] = self.test_scope
        if self.model_calls:
            data["model_calls"] = [dict(item) for item in self.model_calls]
        if self.preexisting is not None:
            data["preexisting_failures"] = list(self.preexisting)
            data["preexisting_note"] = self.preexisting_note
            data["new_failures"] = list(self.new_failures or [])
        if self.retest_runs:
            data["retest_runs"] = self.retest_runs
            data["retest_seconds"] = round(self.retest_seconds, 3)
        if self.flaky:
            data["flaky"] = list(self.flaky)
        if self.trace_note:
            data["trace_note"] = self.trace_note
        if self.suite_blocked:
            data["suite_blocked"] = self.suite_blocked
        return data


def apply_sites(sites: list[ImpactSite], config: ApplyConfig) -> ApplyReport:
    from conduit.apply.config import apply_budget_seconds
    from conduit.impact.run import clear_release_diff_cache

    clear_release_diff_cache()
    clear_surface_cache()
    if config.time_limit_seconds is None:
        budget = apply_budget_seconds()
        if budget is not None:
            config = replace(config, time_limit_seconds=budget)
    report = ApplyReport()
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
        config = replace(config, site_lines=_site_lines_by_path(selected))
        if config.test_cmd and not config.dry_run and client is not None:
            _apply_batch(selected, config, client, report)
            _fill_why(report)
            return report
        covered, texts = _one_per_function(config.root, selected)
        started = time.monotonic()
        # Lines that import or construct a removed class go first, so later
        # rechecks resolve calls through the new client instead of the old one.
        pending = sorted(selected, key=lambda item: not _names_removed_class(item))
        while pending:
            if _mark_timed_out(config, started, report):
                for rest in pending:
                    report.results.append(
                        SiteResult(
                            site=rest,
                            status=SiteStatus.SKIPPED,
                            why="skipped: apply budget exhausted",
                        )
                    )
                break
            site = pending.pop(0)
            if id(site) in covered:
                report.results.append(
                    SiteResult(
                        site=site, status=SiteStatus.SKIPPED, why=covered[id(site)]
                    )
                )
                continue
            moved = (
                _relocate(config.root, site, texts.get(id(site), ""))
                if config.write
                else site
            )
            if moved is None:
                why = "line rewritten by an earlier fix in this file"
                report.results.append(
                    SiteResult(site=site, status=SiteStatus.SKIPPED, why=why)
                )
                continue
            report.results.append(_apply_one(moved, config, client, report))
        _fill_why(report)
    finally:
        summary = getattr(client, "call_summary", None)
        if callable(summary):
            report.model_calls = summary()
        if owns_client and client is not None and hasattr(client, "close"):
            client.close()  # type: ignore[union-attr]
    return report


def _apply_batch(
    selected: list[ImpactSite],
    config: ApplyConfig,
    client: ModelClient,
    report: ApplyReport,
) -> None:
    """With a test command: rewrite every site (each must pass the static recheck),
    run the tests once, retry only the sites the failures point at, and revert
    the ones that cannot be cleared. A masked or missing attribute read inside
    another site's rewrite is retried on that rewrite, with the finding as
    feedback, before the tests run. Tests see the whole migration at once, so
    an import every module needs no longer fails each site on its own."""
    started = time.monotonic()
    with tempfile.TemporaryDirectory(
        prefix="conduit-apply-batch-", dir=str(scratch_temp_parent(config.root))
    ) as tmp:
        scratch = Path(tmp) / "tree"
        shutil.copytree(
            config.root, scratch, ignore=shutil.ignore_patterns(*_SCRATCH_IGNORE)
        )
        originals: dict[str, str] = {}
        lines = _Lines(paths=[])
        accepted: dict[
            int, dict[str, Any]
        ] = {}  # id(site) -> sink, in application order
        routes = _RouteState(accepted=accepted)
        work = replace(
            config,
            root=scratch,
            write=True,
            test_cmd=None,
            routes=routes,
            site_lines=config.site_lines or _site_lines_by_path(selected),
        )
        slots: dict[int, int] = {}
        texts_of: dict[int, str] = {}
        covered, texts = _one_per_function(config.root, selected)
        base = sorted(selected, key=lambda item: not _names_removed_class(item))
        ordered = _dependency_order(config.root, base, covered, routes)
        rank = {id(site): index for index, site in enumerate(base)}
        ranks: list[int] = []  # report order stays the usual one
        for site in ordered:
            if id(site) not in covered and not site.via_wrapper:
                routes.upcoming[id(site)] = (site, texts.get(id(site), ""))
        remaining = list(ordered)
        while remaining:
            if _mark_timed_out(config, started, report):
                for rest in remaining:
                    ranks.append(rank[id(rest)])
                    report.results.append(
                        SiteResult(
                            site=rest,
                            status=SiteStatus.SKIPPED,
                            why="skipped: apply budget exhausted",
                        )
                    )
                break
            site = remaining.pop(0)
            routes.upcoming.pop(id(site), None)
            ranks.append(rank[id(site)])
            if id(site) in covered:
                report.results.append(
                    SiteResult(
                        site=site, status=SiteStatus.SKIPPED, why=covered[id(site)]
                    )
                )
                continue
            if site.via_wrapper:
                report.results.append(_apply_one(site, work, client, report))
                continue
            originals.setdefault(site.path, _read(config.root / site.path))
            if site.path not in lines.paths:
                lines.paths.append(site.path)
            texts_of[id(site)] = texts.get(id(site), "")
            moved = _relocate(scratch, site, texts_of[id(site)])
            sink: dict[str, Any] = {"site": site}
            routes.key = id(site)
            blocked = _unfixed_feeder(
                work, report, slots, accepted, id(site), upfront=True, consumer=site
            )
            if blocked:
                # Not rewritten against a base that is still broken.
                result = SiteResult(
                    site=site, status=SiteStatus.NEEDS_HUMAN, error=blocked, why=blocked
                )
            else:
                result = (
                    _apply_one(moved, work, client, report, sink=sink)
                    if moved
                    else None
                )
            slots[id(site)] = len(report.results)
            report.results.append(
                result
                or SiteResult(
                    site=site,
                    status=SiteStatus.SKIPPED,
                    why="line rewritten by an earlier fix in this file",
                )
            )
            if result is not None and result.status == SiteStatus.FIXED_UNVERIFIED:
                accepted[id(site)] = sink
        if not report.timed_out:
            _retry_routed(work, client, report, originals, texts_of, slots)
            _drop_traced_reads(work, report, originals, texts_of, slots)
            _final_recheck(
                config,
                scratch,
                report,
                originals,
                texts_of,
                slots,
                accepted,
                work,
                client,
            )
        failure = ""
        stashed: dict[str, str] = {}
        checked_flakes = False
        for _round in range(config.settings.max_attempts + 1):
            if _mark_timed_out(config, started, report):
                failure = ""
                break
            ok, output = _check(
                config,
                scratch,
                report,
                lines,
                accepted=accepted,
                originals=originals,
                final=False,
            )
            if report.suite_blocked:
                # Command never started (or baseline already couldn't): keep
                # rewrites, do not model-retry or bisect.
                failure = ""
                break
            if ok or not accepted:
                failure = "" if ok else output
                break
            failure = output
            if not checked_flakes:
                checked_flakes = True
                if _clear_flakes(config, scratch, report):
                    failure = ""
                    break
            # A site the recheck held back still has its old code, so a removed
            # name stays imported and the module cannot load. That is not a
            # failure of the other rewrites: keep them, and do not call the ones
            # in that module verified.
            if _absorb_blocked_import(
                output, report, scratch, originals, accepted, slots, lines, stashed
            ):
                failure = ""
                break
            # Collection/load ImportError for a module the rewrite did not add:
            # keep the edits, do not model-retry or revert.
            if _import_failure_only(output) and not _rewrite_introduced_missing(
                output, accepted, originals
            ):
                failure = ""
                break
            # An empty blame used to stand for every accepted rewrite, so one
            # unlocated failure reverted the batch. Leave them in place and
            # separate the cause after the retries.
            blamed = _blame(output, scratch, accepted)
            others_failed = any(
                item.status == SiteStatus.NEEDS_HUMAN for item in report.results
            )
            if (
                not blamed
                and len(accepted) == 1
                and not others_failed
                and not _import_failure_only(output)
            ):
                # The only rewrite is the only place the failure can sit.
                # Import/collection failures are handled above: do not pin them
                # on the lone rewrite when the suite cannot load.
                blamed = list(accepted)
            if not blamed or _round == config.settings.max_attempts:
                break
            if _mark_timed_out(config, started, report):
                failure = ""
                break
            for key in blamed:
                sink = accepted.pop(key)
                site = sink["site"]
                _rebuild(scratch, originals, accepted, texts_of, site.path)
                moved = _relocate(scratch, site, texts_of[key])
                note = trim_test_feedback(output)
                retry_sink: dict[str, Any] = {"site": site}
                result = None
                used = report.results[slots[key]].attempts
                routes.key = key
                if (
                    moved is not None
                    and used < config.settings.max_attempts
                    and sink.get("tokens", 0) < config.settings.max_tokens_per_site
                ):
                    feedback = (
                        "Your previous rewrite passed the static check but the tests failed:\n"
                        f"{sink.get('block', '')}\nTest output:\n{note}"
                    )
                    result = _apply_one(
                        moved,
                        work,
                        client,
                        report,
                        feedback=feedback,
                        spent=sink.get("tokens", 0),
                        used=used,
                        sink=retry_sink,
                    )
                if result is not None and result.status == SiteStatus.FIXED_UNVERIFIED:
                    accepted[key] = retry_sink
                    report.results[slots[key]] = result
                else:
                    _rebuild(scratch, originals, accepted, texts_of, site.path)
                    report.results[slots[key]] = _reverted(
                        result or report.results[slots[key]], site, note
                    )
            _retry_routed(work, client, report, originals, texts_of, slots)
        if not report.timed_out:
            _retry_routed(work, client, report, originals, texts_of, slots)
            _drop_traced_reads(work, report, originals, texts_of, slots)
        # Final verdict: always the full suite. Targeted runs only guide retries.
        if accepted and not report.suite_blocked and not report.timed_out:
            _final_recheck(
                config,
                scratch,
                report,
                originals,
                texts_of,
                slots,
                accepted,
                work,
                client,
            )
        if accepted and not report.suite_blocked and not report.timed_out:
            ok, output = _check(
                config,
                scratch,
                report,
                lines,
                accepted=accepted,
                originals=originals,
                final=True,
            )
            if report.suite_blocked:
                failure = ""
            else:
                failure = "" if ok else output
                if failure and _absorb_blocked_import(
                    output, report, scratch, originals, accepted, slots, lines, stashed
                ):
                    failure = ""
                if (
                    failure
                    and _import_failure_only(failure)
                    and not _rewrite_introduced_missing(failure, accepted, originals)
                ):
                    failure = ""
        if failure and accepted and not report.suite_blocked and not report.timed_out:
            blamed = _blame(failure, scratch, accepted)
            if blamed:
                # These were retried above and the failure still names them.
                _drop_sites(
                    scratch,
                    originals,
                    accepted,
                    texts_of,
                    slots,
                    report,
                    blamed,
                    failure,
                )
                ok, output = (
                    _check(
                        config,
                        scratch,
                        report,
                        lines,
                        accepted=accepted,
                        originals=originals,
                        final=True,
                    )
                    if accepted
                    else (True, "")
                )
                if report.suite_blocked:
                    failure = ""
                else:
                    if (
                        ok
                        and accepted
                        and _final_recheck(
                            config,
                            scratch,
                            report,
                            originals,
                            texts_of,
                            slots,
                            accepted,
                            work,
                            client,
                        )
                        and accepted
                    ):
                        # A rewrite that leaned on a reverted one was dropped too: confirm the rest again.
                        ok, output = _check(
                            config,
                            scratch,
                            report,
                            lines,
                            accepted=accepted,
                            originals=originals,
                            final=True,
                        )
                    failure = "" if ok or report.suite_blocked else output
            if (
                failure
                and accepted
                and not report.suite_blocked
                and not report.timed_out
            ):
                # A held-back site, or a failure the traceback does not locate,
                # must not take the other rewrites with it.
                failure = _separate_failures(
                    config,
                    scratch,
                    report,
                    lines,
                    originals,
                    texts_of,
                    slots,
                    accepted,
                    failure,
                )
        for path, text in stashed.items():
            _write_file(scratch, path, text)
        if (
            accepted
            and not failure
            and not report.suite_blocked
            and not report.timed_out
        ):
            report.trace_note = _cover(config, scratch, lines)
        for key in accepted:  # noqa: PLC0206
            done = report.results[slots[key]]
            hold = accepted[key].get("hold")
            if hold:
                report.results[slots[key]] = replace(
                    done, status=SiteStatus.NEEDS_HUMAN, error=hold, why=hold
                )
                continue
            why = _why_when_uncalled(accepted, key) or done.why
            site = accepted[key]["site"]
            if report.suite_blocked or report.timed_out:
                # Suite never ran / apply stopped: keep the rewrite, never verified.
                note = report.suite_blocked or (
                    "skipped: apply budget exhausted; rewrite not verified"
                )
                if why and why not in note:
                    note = f"{note} {why}"
                report.results[slots[key]] = replace(
                    done, status=SiteStatus.FIXED_NOT_COVERED, why=note, error=""
                )
                continue
            note = lines.gaps.get(site.path, "")
            review = _review_drops(
                originals.get(site.path, ""), _read(scratch / site.path), site.line
            )
            kw = [
                name
                for name in (done.dropped or [])
                if repr(name) not in (review or "")
            ]
            if kw:
                shown = ", ".join(repr(name) for name in kw)
                review = f"{review}, {shown}" if review else f"drops {shown}"
            if review and why and why not in review:
                review = f"{review} {why}"
            if review:
                # Data the original call passed does not reach the new call.
                # Tests can still pass. Never call that verified.
                if note and note not in review:
                    review = f"{review} {note}"
                report.results[slots[key]] = replace(
                    done, status=SiteStatus.FIXED_NEEDS_REVIEW, why=review, error=""
                )
                continue
            unproven = _uncovered_why(
                lines.last,
                site.path,
                originals[site.path],
                accepted[key].get("block", ""),
                why,
            )
            if unproven:
                # The tests pass, but none of them runs this rewrite: never "verified".
                if note and note not in unproven:
                    unproven = f"{unproven} {note}"
                report.results[slots[key]] = replace(
                    done, status=SiteStatus.FIXED_NOT_COVERED, why=unproven
                )
                continue
            if not _covering_test_passed(
                config, scratch, originals, accepted[key], report.final_outcomes
            ):
                missed = "No covering test passed in the final full suite, so this fix is unproven."
                if why and why not in missed:
                    missed = f"{missed} The change: {why}"
                if note and note not in missed:
                    missed = f"{missed} {note}"
                report.results[slots[key]] = replace(
                    done, status=SiteStatus.FIXED_NOT_COVERED, why=missed
                )
                continue
            if note and note not in why:
                why = f"{why} {note}".strip()
            report.results[slots[key]] = replace(
                done, status=SiteStatus.FIXED_VERIFIED, why=why
            )
        for path, before in originals.items():
            after = _read(scratch / path)
            for key in accepted:
                if report.results[slots[key]].site.path == path:
                    report.results[slots[key]].diff = unified_diff_for(
                        path, before, after
                    )
            if config.write and after != before:
                _write_file(config.root, path, after)
        if len(ranks) == len(report.results):
            report.results[:] = [
                item
                for _rank, item in sorted(
                    zip(ranks, report.results), key=lambda pair: pair[0]
                )
            ]


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _run_cmd(
    command: str, cwd: Path, env: dict[str, str] | None = None
) -> tuple[bool, str, int]:
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
    except (FileNotFoundError, NotADirectoryError) as exc:
        return False, str(exc), 127
    except OSError as exc:
        if getattr(exc, "errno", None) in {
            errno.ENOENT,
            errno.EACCES,
            errno.ENOEXEC,
            errno.EISDIR,
        }:
            code = (
                126 if exc.errno in {errno.EACCES, errno.ENOEXEC, errno.EISDIR} else 127
            )
            return False, str(exc), code
        raise
    return (
        proc.returncode == 0,
        ((proc.stdout or "") + (proc.stderr or "")).strip(),
        proc.returncode,
    )


@dataclass
class _Lines:
    """The rewritten files to record executed lines in, and the last passing run's record."""

    paths: list[str]
    last: LineRecord | None = None
    #: The most recent run, passing or not, so a failure that is not caused by
    #: any rewrite can still count lines that actually ran.
    latest: LineRecord | None = None
    #: Per rewritten file, a note that its line data is missing. Empty when the
    #: traced run merely failed a test: that does not touch the line record.
    gaps: dict[str, str] = field(default_factory=dict)


def _mark_suite_blocked(
    report: ApplyReport, output: str, exit_code: int | None = None
) -> bool:
    """Record ``suite_blocked`` when the test command never started. True if so."""
    if not command_could_not_run(exit_code=exit_code, output=output):
        return False
    report.suite_blocked = report.suite_blocked or command_could_not_run_note(output)
    report.new_failures = ["(test command)"]
    report.missing = []
    return True


def _mark_timed_out(config: ApplyConfig, started: float, report: ApplyReport) -> bool:
    """True when the wall-clock budget is spent; stamps the report once."""
    limit = config.time_limit_seconds
    if limit is None or limit <= 0:
        return False
    if (time.monotonic() - started) < limit and not report.timed_out:
        return False
    report.timed_out = True
    report.status = "timeout"
    return True


def _line_hits(config: ApplyConfig) -> LineHitMap:
    if config.baseline is None:
        return LineHitMap()
    return config.baseline.line_hits


def _targeted_command(
    config: ApplyConfig,
    scratch: Path,
    accepted: dict[int, dict[str, Any]],
    originals: dict[str, str],
) -> tuple[str | None, str]:
    """Narrowed pytest command for retry loops, or ``(None, reason)`` to use full."""
    if not config.targeted_tests:
        return None, "disabled"
    cov = _line_hits(config)
    if not cov.collected and not cov.lines:
        return None, "map-missing"
    changes: dict[str, set[int]] = {}
    for sink in accepted.values():
        site = sink["site"]
        before = originals.get(site.path, "")
        after = _read(scratch / site.path)
        linenos = changed_line_numbers(before, after)
        if linenos:
            changes.setdefault(site.path.replace("\\", "/"), set()).update(linenos)
    nodes = cov.tests_for_changes(changes)
    modules = module_names_for_paths(set(changes))
    for prefix in importing_test_files(scratch, modules):
        if prefix not in nodes and not any(n.startswith(prefix) for n in nodes):
            nodes.append(prefix)
    if not nodes:
        return None, "no-matching-tests"
    narrowed = select_pytest(config.test_cmd or "", nodes)
    if not narrowed:
        return None, "not-pytest"
    return narrowed, "targeted"


def _check(
    config: ApplyConfig,
    scratch: Path,
    report: ApplyReport,
    lines: _Lines | None = None,
    *,
    accepted: dict[int, dict[str, Any]] | None = None,
    originals: dict[str, str] | None = None,
    final: bool = True,
) -> tuple[bool, str]:
    """Run the tests without the line recorder.

    Pass/fail matches the baseline, which is also recorded without it. A tracer
    on only one of the two runs makes a tight timing test fail after the fix
    and pass on the base. Executed lines are a separate run (see ``_cover``) and
    do not decide this result. Without a baseline, the exit code decides. With
    one, only failures that did not already happen on the base count. When the
    command never starts (exit 126/127 or spawn error), ``suite_blocked`` is set
    and the caller must keep rewrites rather than revert them.

    Retry loops may pass ``final=False`` to run a targeted subset from the
    baseline line-hit map. The final verdict always uses the full suite.
    """
    del lines  # executed lines are recorded later, on their own run
    env = dict(os.environ)
    command = config.test_cmd or ""
    scope = "full"
    if not final and accepted is not None and originals is not None:
        narrowed, reason = _targeted_command(config, scratch, accepted, originals)
        if narrowed:
            command = narrowed
            scope = "targeted"
        else:
            scope = f"full({reason})"
    if not final:
        report.test_scope = scope
    rewritten: set[str] = set()
    if accepted is not None and originals is not None:
        for sink in accepted.values():
            path = sink["site"].path.replace("\\", "/")
            before = originals.get(sink["site"].path, "")
            after = _read(scratch / sink["site"].path)
            if after != before:
                rewritten.add(path)
    if config.baseline is None:
        ok, output, code = _run_cmd(command, scratch, env)
        report.missing = []
        if final:
            report.final_outcomes = {}
        if _mark_suite_blocked(report, output, code):
            return False, output
    else:
        run = run_tests(command, scratch, env)
        if final and not scope.startswith("targeted"):
            report.final_outcomes = dict(run.outcomes)
        if _mark_suite_blocked(report, run.output, run.exit_code):
            report.preexisting = []
            return False, run.output
        # Targeted runs are incomplete vs the baseline; judge only new failures
        # among the tests that actually ran (ignore "missing" from the full map).
        verdict = judge(run, config.baseline, rewritten=rewritten)
        report.preexisting = verdict.preexisting
        if scope.startswith("targeted"):
            report.missing = []
            report.new_failures = list(verdict.new)
            ok, output = (
                (not verdict.new),
                ("" if not verdict.new else focus(run, verdict)),
            )
        else:
            report.missing = list(verdict.missing)
            report.new_failures = verdict.new + verdict.missing
            ok, output = verdict.passed, ("" if verdict.passed else focus(run, verdict))
    if not ok and not output:
        # A failing command that prints nothing is still a failure. An empty
        # string would skip the separation step and keep every rewrite.
        output = "tests failed"
    return ok, output


def _cover(config: ApplyConfig, scratch: Path, lines: _Lines) -> str:
    """Record executed lines. Whether tests passed here does not matter.

    The record is what decides verified or not covered. A note is returned only
    when that record is missing or a rewritten module failed to load, so its
    lines were never written. A test that fails only because the tracer slowed
    it does not produce a note."""
    if not config.test_cmd or not lines.paths:
        return ""
    env = dict(os.environ)
    output = ""
    outcomes: dict[str, str] = {}
    with recording(scratch, lines.paths, env) as record:
        if config.baseline is None:
            _ok, output, _code = _run_cmd(config.test_cmd, scratch, env)
        else:
            run = run_tests(config.test_cmd, scratch, env)
            output = run.output
            outcomes = run.outcomes
    record.tests_ran = _lines_usable(outcomes, output)
    lines.last = record
    lines.gaps = _trace_gaps(record, output, lines.paths)
    return " ".join(dict.fromkeys(lines.gaps.values()))


def _lines_usable(outcomes: dict[str, str], output: str) -> bool:
    """True when tests actually ran, so recorded lines can prove a rewrite.

    A failure still counts: the lines that ran before the failure are real.
    A command that is not a test run does not, even if it executed the file."""
    if tests_ran(outcomes, output):
        return True
    return any(item in {"failed", "error"} for item in outcomes.values())


def _trace_gaps(record: LineRecord, output: str, paths: list[str]) -> dict[str, str]:
    """Notes for files whose line data is missing. A failed test is not one."""
    if not record.wrote:
        note = "Line data is missing: the traced run wrote no record."
        return {path: note for path in paths}
    gaps: dict[str, str] = {}
    for path in paths:
        if record.hits.get(path):
            continue
        if _failed_to_load(output, path):
            gaps[path] = (
                f"Line data is incomplete: {path} failed to load, so its executed lines were not recorded."
            )
    return gaps


def _failed_to_load(output: str, path: str) -> bool:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    if name not in (output or "") and path not in (output or ""):
        return False
    # Same bucket as the inventory imports gate: suite/module load failures.
    return is_imports_failure(output)


def _clear_flakes(config: ApplyConfig, scratch: Path, report: ApplyReport) -> bool:
    """Rerun each new failure once, alone, without the line recorder.

    True when every one of them passes, so no rewrite is to blame. Those ids
    are recorded as flaky. A failure that cannot be run on its own is left
    in place."""
    ids = [
        item
        for item in (report.new_failures or [])
        if item and item != "(test command)"
    ]
    if not ids or not config.test_cmd:
        return False
    still: list[str] = []
    for node in ids:
        if report.retest_runs >= _RETEST_BUDGET:
            return False
        command = isolate_pytest(config.test_cmd, node)
        if command is None:
            return False
        started = time.perf_counter()
        try:
            run = run_tests(command, scratch, dict(os.environ))
        finally:
            report.retest_runs += 1
            report.retest_seconds += time.perf_counter() - started
        failed = run.outcomes.get(node) in {"failed", "error"} or (
            not run.outcomes and run.exit_code != 0
        )
        if failed:
            still.append(node)
    if still:
        return False
    report.flaky = list(ids)
    report.new_failures = []
    return True


#: Extra runs spent separating one failing rewrite from the rest. The batch's
#: own retries are not counted. Past this, what is left is reverted together.
_RETEST_BUDGET = 8


def _drop_sites(
    scratch: Path,
    originals: dict[str, str],
    accepted: dict[int, dict[str, Any]],
    texts: dict[int, str],
    slots: dict[int, int],
    report: ApplyReport,
    keys: list[int],
    failure: str,
) -> None:
    """Take these rewrites back out. A site already held back keeps that reason."""
    note = trim_test_feedback(failure)
    for key in keys:
        sink = accepted.pop(key, None)
        if sink is None:
            continue
        _rebuild(scratch, originals, accepted, texts, sink["site"].path)
        if sink.get("hold"):
            message = sink["hold"]
            previous = report.results[slots[key]]
            report.results[slots[key]] = replace(
                previous, status=SiteStatus.NEEDS_HUMAN, error=message, why=message
            )
            continue
        report.results[slots[key]] = _reverted(
            report.results[slots[key]], sink["site"], note
        )


def _separate_failures(
    config: ApplyConfig,
    scratch: Path,
    report: ApplyReport,
    lines: _Lines,
    originals: dict[str, str],
    texts: dict[int, str],
    slots: dict[int, int],
    accepted: dict[int, dict[str, Any]],
    failure: str,
) -> str:
    """Keep every accepted rewrite that is not the cause of ``failure``.

    A failure that also happens with no rewrites on the bumped tree is not
    caused by any site: the rewrites stay, verified only when their lines ran.
    Otherwise the held-back site's file is tried without its rewrites, then the
    accepted set is bisected, so one site's failure does not revert the others.
    Returns the failure still outstanding (``""`` when the kept set can stand).
    """
    proved = lines.latest

    def budget() -> bool:
        return report.retest_runs < _RETEST_BUDGET

    def timed() -> tuple[bool, str] | None:
        if not budget():
            return None
        started = time.perf_counter()
        try:
            return _check(config, scratch, report, lines)
        finally:
            report.retest_runs += 1
            report.retest_seconds += time.perf_counter() - started

    def rebuild_all() -> None:
        for path in {sink["site"].path for sink in accepted.values()} | set(originals):
            if path in originals:
                _rebuild(scratch, originals, accepted, texts, path)

    def with_keys(keep: list[int]) -> tuple[bool, str, list[str]] | None:
        """Tests with only ``keep`` applied. The accepted set is restored after.

        The third item is the new failure ids of that run. Restoring the files
        also restores the report's failure lists, so a subset cannot overwrite
        the failure being separated."""
        saved = list(accepted.items())
        saved_pre, saved_new, saved_missing = (
            report.preexisting,
            report.new_failures,
            list(report.missing),
        )
        wanted = set(keep)
        accepted.clear()
        for key, sink in saved:
            if key in wanted:
                accepted[key] = sink
        paths = {sink["site"].path for _key, sink in saved}
        for path in paths:
            _rebuild(scratch, originals, accepted, texts, path)
        try:
            result = timed()
            ids = list(report.new_failures or [])
            missing = list(report.missing)
            return None if result is None else (result[0], result[1], ids, missing)
        finally:
            report.preexisting, report.new_failures = saved_pre, saved_new
            report.missing = saved_missing
            accepted.clear()
            accepted.update(saved)
            for path in paths:
                _rebuild(scratch, originals, accepted, texts, path)

    if config.baseline is not None and config.baseline.usable and budget():
        current = tuple(report.new_failures or [])
        saved_pre, saved_new = report.preexisting, report.new_failures
        for path, before in originals.items():
            _write_file(scratch, path, before)
        bare = timed()
        bare_new = tuple(report.new_failures or [])
        report.preexisting, report.new_failures = saved_pre, saved_new
        rebuild_all()
        if bare is not None and not bare[0] and bare_new == current and current:
            # The bumped tree fails the same way with nothing rewritten.
            lines.last = proved
            return ""

    original_ids = list(report.new_failures or [])

    def reproduces(ok: bool, ids: list[str], missing: list[str]) -> bool:
        """True only when this subset still fails the original tests.

        A test that merely did not run (an import or collection error from
        leaving out a rewrite the others need) is not that failure."""
        if not original_ids or original_ids == ["(test command)"]:
            return not ok
        return set(original_ids) <= set(ids) - set(missing)

    def culprits(keys: list[int]) -> list[int] | None:
        if len(keys) <= 1:
            return keys
        if not budget():
            return None
        mid = len(keys) // 2
        left, right = keys[:mid], keys[mid:]
        left_run = with_keys(left)
        if left_run is None:
            return None
        if reproduces(left_run[0], left_run[2], left_run[3]):
            found = culprits(left)
            return keys if found is None else found
        right_run = with_keys(right)
        if right_run is None:
            return None
        if reproduces(right_run[0], right_run[2], right_run[3]):
            found = culprits(right)
            return keys if found is None else found
        # Neither half reproduces the original tests. They need each other:
        # keep them as one group and judge that group, instead of blaming
        # every site whose subset failed in some other way.
        return keys

    suspect = {sink["site"].path for sink in accepted.values() if sink.get("hold")}
    suspect.update(
        result.site.path
        for result in report.results
        if result.status == SiteStatus.NEEDS_HUMAN
    )
    inside = [key for key, sink in accepted.items() if sink["site"].path in suspect]
    outside = [
        key for key, sink in accepted.items() if sink["site"].path not in suspect
    ]
    if inside and outside and budget():
        tried = with_keys(outside)
        if tried is not None and tried[0]:
            # The other files pass. Separate the sites in the file that was
            # held back or whose rewrite already failed, instead of dropping
            # every rewrite that shares the file.
            found = culprits(inside)
            _drop_sites(
                scratch,
                originals,
                accepted,
                texts,
                slots,
                report,
                found if found is not None else inside,
                failure,
            )
            return ""

    found = culprits(list(accepted))
    if found:
        _drop_sites(scratch, originals, accepted, texts, slots, report, found, failure)
        if not accepted:
            return ""
        confirmed = timed()
        if confirmed is not None and confirmed[0]:
            return ""
        if confirmed is None:
            # No run left to tell the rest apart: they go back with the failure.
            _drop_sites(
                scratch,
                originals,
                accepted,
                texts,
                slots,
                report,
                list(accepted),
                failure,
            )
            return ""
        failure = confirmed[1]
        _drop_sites(
            scratch, originals, accepted, texts, slots, report, list(accepted), failure
        )
        return ""
    _drop_sites(
        scratch, originals, accepted, texts, slots, report, list(accepted), failure
    )
    return ""


def _review_drops(original: str, patched: str, line: int) -> str:
    """``drops ...`` when the rewrite leaves out values the original call passed."""
    try:
        values = content_dropped(original, patched, line)
    except (SyntaxError, ValueError, RecursionError):
        return ""
    if not values:
        return ""
    shown = ", ".join(repr(value) for value in values[:6])
    if len(values) > 6:
        shown += ", ..."
    return f"drops {shown}"


def _uncovered_why(
    record: LineRecord | None, path: str, original: str, block: str, why: str
) -> str:
    """The reason a fix whose tests pass is still unproven; ``""`` when a test ran
    every statement it changed."""
    found = block_reach(record, path, original, block)
    if found.covered:
        return ""
    if record is None or not record.tests_ran:
        reason = "No test ran: the test command reported no passing test, so this fix is unproven."
    elif not found.missed:
        reason = "The tests ran before this rewrite took its final form, so no test runs the changed lines and the fix is unproven."
    else:
        reason = f"No test runs the changed lines ({describe(path, found.missed)}), so this fix is unproven."
    if record is not None and record.replaced:
        reason += " (Another tracer replaced Conduit's line recorder during the run, so some lines that ran may be missing.)"
    why = " ".join((why or "").split())
    return f"{reason} The change: {why}" if why else reason


def _covering_test_passed(
    config: ApplyConfig,
    scratch: Path,
    originals: dict[str, str],
    sink: dict[str, Any],
    outcomes: dict[str, str],
) -> bool:
    cov = _line_hits(config)
    if not cov.collected and not cov.lines:
        return True
    site = sink["site"]
    before = originals.get(site.path, "")
    after = _read(scratch / site.path)
    linenos = changed_line_numbers(before, after)
    if not linenos:
        return True
    covering = cov.tests_for_lines(site.path.replace("\\", "/"), set(linenos))
    if not covering:
        return True
    if not outcomes:
        return False
    return any(outcomes.get(node) == "passed" for node in covering)


def _rebuild(
    scratch: Path,
    originals: dict[str, str],
    accepted: dict[int, dict[str, Any]],
    texts: dict[int, str],
    path: str,
) -> None:
    """The file as its original plus every accepted edit, re-spliced in order."""
    _write_file(scratch, path, originals[path])
    for key, sink in list(accepted.items()):
        site = sink["site"]
        if site.path != path:
            continue
        moved = _relocate(scratch, site, texts.get(key, ""))
        try:
            if moved is None:
                raise PatchError("site line not found")
            pack = build_context_pack(scratch, moved)
            patched, _diff, span = splice_edit_with_span(pack, sink["edit"])
            patched, span = drop_unused_imports(
                pack.full_source, patched, span, path, scratch
            )
            patched, _span = dedupe_added_imports(pack.full_source, patched, span)
        except (PatchError, ContextError):
            accepted.pop(key)
            continue
        _write_file(scratch, path, patched)


def _blame(
    output: str, scratch: Path, accepted: dict[int, dict[str, Any]]
) -> list[int]:
    """Sites a test failure points at: a traceback line inside the rewrite, or a
    name the failure reports (ImportError, NameError, AttributeError) that the
    rewrite mentions. Otherwise the sites whose file the output names."""
    located: dict[str, list[int]] = {}
    for match in re.finditer(r'([\w./\\-]+\.py)(?::|", line )(\d+)', output):
        located.setdefault(match.group(1).replace("\\", "/"), []).append(
            int(match.group(2))
        )
    names = set(re.findall(r"(?:cannot import name|name|attribute) '(\w+)'", output))
    by_line: list[int] = []
    by_file: list[int] = []
    for key, sink in accepted.items():
        path = sink["site"].path
        block = sink.get("block", "")
        text = _read(scratch / path)
        at = text.find(block) if block else -1
        first = text.count("\n", 0, at) + 1 if at >= 0 else 0
        last = first + block.count("\n")
        lines = [
            n for shown, found in located.items() if shown.endswith(path) for n in found
        ]
        if (at >= 0 and any(first <= n <= last for n in lines)) or any(
            re.search(rf"\b{name}\b", block) for name in names
        ):
            by_line.append(key)
        elif lines or path in output:
            by_file.append(key)
    return by_line or by_file


def _absorb_blocked_import(
    output: str,
    report: ApplyReport,
    scratch: Path,
    originals: dict[str, str],
    accepted: dict[int, dict[str, Any]],
    slots: dict[int, int],
    lines: _Lines,
    stashed: dict[str, str],
) -> bool:
    """Keep rewrites when ``output`` is a load failure from a held-back import.

    Same-module rewrites are marked not covered. Returns True when that load
    failure should not revert anyone else either."""
    blocked = _held_back_imports(output, report, scratch, originals)
    if not blocked:
        return False
    _park_unloaded(blocked, scratch, originals, accepted, slots, report, stashed)
    if accepted and not _import_failure_only(output):  # noqa: SIM103
        return False
    return True


def _held_back_imports(
    output: str, report: ApplyReport, scratch: Path, originals: dict[str, str]
) -> list[tuple[str, int, str]]:
    """Needs-human sites whose file still imports a name the change removes, when
    ``output`` is that import failing to load. Each item is ``(path, line, name)``."""
    # Imports-stage failures: collection/load errors and inventory-gate feedback.
    if not output or not is_imports_failure(output):
        return []
    found: list[tuple[str, int, str]] = []
    for result in report.results:
        if result.status != SiteStatus.NEEDS_HUMAN:
            continue
        site = result.site
        source = _read(scratch / site.path) or originals.get(site.path, "")
        for name in sorted(removed_names(source, site)):
            if re.search(
                rf"cannot import name ['\"]{re.escape(name)}['\"]", output
            ) or (f"'{name}'" in output and "ImportError" in output):
                found.append((site.path, site.line, name))
    return found


def _import_failure_only(output: str) -> bool:
    """The suite failed while loading, with no assertion failure beside it."""
    if not output or not is_imports_failure(output):
        return False
    if "AssertionError" in output or re.search(  # noqa: SIM103
        r"^FAILED\s+", output, re.MULTILINE
    ):
        return False
    return True


_MISSING_MODULE = re.compile(
    r"No module named ['\"]([^'\"]+)['\"]"
    r"|ModuleNotFoundError:\s+['\"]([^'\"]+)['\"]"
)
_MISSING_NAME = re.compile(r"cannot import name ['\"](\w+)['\"]")


def _missing_import_names(output: str) -> set[str]:
    """Module / symbol names a collection or import error reports as missing."""
    found: set[str] = set()
    for match in _MISSING_MODULE.finditer(output or ""):
        raw = (match.group(1) or match.group(2) or "").strip()
        if not raw:
            continue
        found.add(raw)
        found.add(raw.split(".", 1)[0])
    for match in _MISSING_NAME.finditer(output or ""):
        found.add(match.group(1))
    return found


def _rewrite_introduced_missing(
    output: str,
    accepted: dict[int, dict[str, Any]],
    originals: dict[str, str] | None = None,
) -> bool:
    """True when a missing import name appears in a rewrite but not the original file.

    An optional test-extra ``ModuleNotFoundError`` (for example in ``conftest``)
    that the rewrite never mentioned is False: keep the rewrite. A rewrite that
    invented ``from missing_pkg import X`` and then fails to import it is True.
    """
    missing = _missing_import_names(output)
    if not missing:
        return False
    before_by_path = originals or {}
    for sink in accepted.values():
        site = sink["site"]
        edit = sink.get("edit")
        new_imports = list(getattr(edit, "new_imports", ()) or ())
        added = "\n".join(new_imports)
        block = sink.get("block") or ""
        haystack = f"{added}\n{block}"
        before = before_by_path.get(site.path, "")
        for name in missing:
            if not re.search(rf"\b{re.escape(name)}\b", haystack):
                continue
            if before and re.search(rf"\b{re.escape(name)}\b", before):
                continue
            return True
    return False


def _park_unloaded(
    blocked: list[tuple[str, int, str]],
    scratch: Path,
    originals: dict[str, str],
    accepted: dict[int, dict[str, Any]],
    slots: dict[int, int],
    report: ApplyReport,
    stashed: dict[str, str],
) -> None:
    """Keep rewrites in a module that cannot load, and record why tests never ran them.

    The text is stashed so a later rebuild of the file (which only splices sites
    still in ``accepted``) cannot drop the rewrite."""
    by_path: dict[str, tuple[int, str]] = {}
    for path, line, symbol in blocked:
        by_path.setdefault(path, (line, symbol))
    for key in list(accepted):
        site = accepted[key]["site"]
        hit = by_path.get(site.path)
        if hit is None:
            continue
        line, symbol = hit
        why = f"tests could not load: {site.path}:{line} still imports {symbol}"
        text = stashed.setdefault(site.path, _read(scratch / site.path))
        done = report.results[slots[key]]
        report.results[slots[key]] = replace(
            done,
            status=SiteStatus.FIXED_NOT_COVERED,
            why=why,
            error="",
            diff=unified_diff_for(site.path, originals.get(site.path, ""), text),
        )
        accepted.pop(key)


def _reverted(result: SiteResult, site: ImpactSite, note: str) -> SiteResult:
    return SiteResult(
        site=site,
        status=SiteStatus.NEEDS_HUMAN,
        diff=result.diff,
        attempts=result.attempts,
        error="reverted: the tests still fail with this rewrite\n" + note,
        context=result.context,
    )


def _names_removed_class(site: ImpactSite) -> bool:
    tail = (site.expr.split() or [""])[-1].rsplit(".", 1)[-1]
    return (
        site.kind == "removed"
        and tail[:1].isupper()
        and tail == site.symbol.rsplit(".", 1)[-1]
    )


def _site_lines_by_path(sites: list[ImpactSite]) -> dict[str, frozenset[int]]:
    """Map each path to the impact lines applied in this run."""
    grouped: dict[str, set[int]] = {}
    for site in sites:
        grouped.setdefault(site.path, set()).add(site.line)
    return {path: frozenset(lines) for path, lines in grouped.items()}


def _one_per_function(
    root: Path, sites: list[ImpactSite]
) -> tuple[dict[int, str], dict[int, str]]:
    """The rewrite replaces a whole function and the recheck covers its span,
    so one site per enclosing function *and removed symbol* is enough; the
    rest of that same symbol point at it. Different symbols in the same
    function must not collapse — the lead's recheck only verifies its own."""
    first: dict[tuple[str, int, str], ImpactSite] = {}
    covered: dict[int, str] = {}
    texts: dict[int, str] = {}
    for site in sites:
        if site.via_wrapper:
            continue
        try:
            lines = (root / site.path).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        try:
            span = enclosing_function("\n".join(lines), site.line)
        except ContextError:
            span = None
        key = (site.path, span[2] if span else -site.line, site.symbol or site.change)
        lead = first.setdefault(key, site)
        if lead is not site:
            covered[id(site)] = (
                f"same function as {lead.path}:{lead.line}; covered by that rewrite and its recheck"
            )
        elif 0 < site.line <= len(lines):
            texts[id(site)] = lines[site.line - 1].strip()
    return covered, texts


def _expr_matches(text: str, needle: str) -> bool:
    if not text or not needle:
        return False
    return text == needle or text.endswith("." + needle) or needle.endswith("." + text)


def _lines_with_expr(source: str, expr: str) -> list[int]:
    """1-based lines whose AST still carries ``expr`` (call/attr/name/import)."""
    needle = (expr or "").strip()
    if not needle:
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return [
            number
            for number, line in enumerate(source.splitlines(), 1)
            if needle in line
        ]
    hits: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            try:
                text = ast.unparse(node.func)
            except Exception:  # noqa: BLE001 — fall back below
                text = ""
            if _expr_matches(text, needle):
                hits.append(node.lineno)
        elif isinstance(node, ast.Attribute):
            try:
                text = ast.unparse(node)
            except Exception:  # noqa: BLE001
                text = ""
            if (
                _expr_matches(text, needle)
                or node.attr == needle.rsplit(".", 1)[-1]
                and needle.endswith(node.attr)
            ):
                hits.append(node.lineno)
        elif isinstance(node, ast.Name) and (
            node.id == needle or needle.endswith("." + node.id)
        ):
            hits.append(node.lineno)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound = alias.asname or alias.name
                if needle in {
                    bound,
                    alias.name,
                    f"import {bound}",
                    f"import {alias.name}",
                }:
                    hits.append(node.lineno)
                    break
    if hits:
        return sorted(set(hits))
    return [
        number for number, line in enumerate(source.splitlines(), 1) if needle in line
    ]


def _relocate(root: Path, site: ImpactSite, text: str) -> ImpactSite | None:
    """Earlier written fixes shift lines: find the site's original line text again.

    When the line text is gone (or never recorded), fall back to the site's
    expression so a call is not skipped just because an import line above moved.
    """
    try:
        source = (root / site.path).read_text(encoding="utf-8")
    except OSError:
        return site
    lines = source.splitlines()
    if not text or (
        0 < site.line <= len(lines) and lines[site.line - 1].strip() == text
    ):
        return site
    hits = [number for number, line in enumerate(lines, 1) if line.strip() == text]
    if not hits:
        hits = _lines_with_expr(source, site.expr)
    if not hits:
        return None
    return replace(site, line=min(hits, key=lambda number: abs(number - site.line)))


def _import_statements_only(function_source: str) -> str:
    """Keep only top-level import statements from a model ``function_source``."""
    text = textwrap.dedent((function_source or "").strip("\n"))
    if not text.strip():
        return ""
    text = text + "\n"
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return function_source
    if not tree.body:
        return ""
    lines = text.splitlines(keepends=True)
    chunks: list[str] = []
    for node in tree.body:
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        end = getattr(node, "end_lineno", None) or node.lineno
        chunks.append("".join(lines[node.lineno - 1 : end]))
    return "".join(chunks)


def _clamp_import_site_edit(
    pack: ContextPack, edit: ModelEdit, config: ApplyConfig
) -> ModelEdit:
    """Import sites may only change their import span; drop swallowed call edits.

    When ``function_source`` mixes import statements with other code (a whole-file
    rewrite), keep only the imports. A deliberate non-import replacement of the
    span (delete, or a shim like ``Name = object``) is left alone.
    ``line_edits`` that hit another impact site's line are dropped so that call
    keeps its own prompt; annotation-only line_edits with no peer site still apply.
    """
    if pack.function_name or not is_import_span(
        pack.full_source, pack.function_start_line, pack.function_end_line
    ):
        return edit
    imports_only = _import_statements_only(edit.function_source)
    whole_file = _has_non_import_stmts(edit.function_source) and bool(
        imports_only.strip()
    )
    clamped = imports_only if whole_file else edit.function_source
    peers = set(config.site_lines.get(pack.file_path, ()))
    peers.discard(pack.site.line)
    kept_edits = tuple(item for item in edit.line_edits if item[0] not in peers)
    if whole_file:
        # Whole-file answer: do not also rewrite calls via line_edits.
        kept_edits = ()
    return ModelEdit(
        function_source=clamped, new_imports=edit.new_imports, line_edits=kept_edits
    )


def _has_non_import_stmts(function_source: str) -> bool:
    text = textwrap.dedent((function_source or "").strip("\n"))
    if not text.strip():
        return False
    try:
        tree = ast.parse(text + "\n")
    except SyntaxError:
        return True
    return any(not isinstance(node, (ast.Import, ast.ImportFrom)) for node in tree.body)


def _apply_one(
    site: ImpactSite,
    config: ApplyConfig,
    client: ModelClient | None,
    report: ApplyReport,
    *,
    feedback: str = "",
    spent: int = 0,
    used: int = 0,
    sink: dict[str, Any] | None = None,
    resolved: list[str] | None = None,
) -> SiteResult:
    if site.via_wrapper:
        return SiteResult(
            site=site,
            status=SiteStatus.SKIPPED,
            why="wrapper caller; fixed at the SDK line",
        )
    try:
        pack = build_context_pack(config.root, site)
    except ContextError as exc:
        return SiteResult(site=site, status=SiteStatus.NEEDS_HUMAN, error=str(exc))

    if config.dry_run:
        return SiteResult(
            site=site,
            status=SiteStatus.DRY_RUN,
            why="context pack only (--dry-run); model not called",
            context=pack,
        )

    mechanical = _apply_splat_record_field(site, config, pack, report, sink=sink)
    if mechanical is not None:
        return mechanical

    if client is None:
        return SiteResult(
            site=site,
            status=SiteStatus.NEEDS_HUMAN,
            error="no model client available",
            context=pack,
        )

    target = _new_signatures(config, site, [site.symbol])
    if target:
        pack.release_diff["new_release_signatures"] = target
    requires = _required_parameters(config, site, [site.symbol])
    if not requires:
        # A removed callable: what each replacement candidate needs, so the first
        # rewrite builds the arguments it takes instead of keeping the old ones.
        requires = _required_parameters(
            config, site, [c.get("symbol", "") for c in pack.candidates]
        )
    if requires:
        pack.release_diff["new_release_requires"] = requires
        helpers = _repo_helpers(
            config,
            site,
            (
                pack.function_start_line,
                pack.function_end_line or pack.function_start_line,
            ),
            [site.symbol, *[c.get("symbol", "") for c in pack.candidates]],
        )
        if helpers:
            pack.release_diff["existing_repo_helpers_that_produce_this_type"] = helpers
    pack.release_diff.update(_constant_values(config, site))
    pack.connected = _connected(config, site, pack)
    pack.removed_name_uses = _with_received_types(config, site, pack.removed_name_uses)
    pack.producer_rewrites = _producer_rewrites(config, pack)
    pack.sdk_allowlist, pack.sdk_inventory = _sdk_inventory(site, pack)
    inv_tokens = inventory_token_estimate(pack.sdk_inventory)
    inventory_charged = False

    last_error = ""
    last_diff = ""
    earlier: list[str] = []
    mismatched: set[tuple[str, str, str]] = set()
    attempts = used
    site_tokens = spent
    sink = sink if sink is not None else {}
    for attempt in range(used + 1, config.settings.max_attempts + 1):
        attempts = attempt
        remaining = config.settings.max_tokens_per_site - site_tokens
        if remaining <= 0:
            last_error = _budget_exhausted_error(last_error)
            break
        try:
            edit_text, used = _propose(
                client,
                pack,
                config.settings,
                feedback=feedback,
                max_tokens=min(2048, remaining),
            )
            # Inventory text repeats on every propose; charge it once against the site budget.
            charge = used
            if inv_tokens and inventory_charged:
                charge = max(1, used - inv_tokens)
            elif inv_tokens:
                inventory_charged = True
            site_tokens += charge
            report.tokens_used += used
            edit = resolve_line_edits(pack, parse_model_edit(edit_text))
            edit = _clamp_import_site_edit(pack, edit, config)
            patched, diff, span = splice_edit_with_span(pack, edit)
            cleaned, span = drop_unused_imports(
                pack.full_source, patched, span, site.path, config.root
            )
            if cleaned != patched:
                patched, diff = (
                    cleaned,
                    unified_diff_for(pack.file_path, pack.full_source, cleaned),
                )
            stripped = _drop_fresh_literal_kwargs(pack, patched, span)
            if stripped != patched:
                patched, diff = (
                    stripped,
                    unified_diff_for(pack.file_path, pack.full_source, stripped),
                )
            deduped, span = dedupe_added_imports(pack.full_source, patched, span)
            if deduped != patched:
                patched, diff = (
                    deduped,
                    unified_diff_for(pack.file_path, pack.full_source, deduped),
                )
            last_diff = diff
            repeated = _repeated_decorator(patched, span)
            if repeated:
                raise PatchError(
                    f"rewrite repeats a decorator the function already has ({repeated}); "
                    "give function_source without the existing decorators or list each once"
                )
            _reject_unknown_sdk_imports(pack, patched)
            _reject_unknown_new_surface(pack, patched, span, config)
            _reject_leftover_removed_symbol(site, patched, span)
            _reject_missing_await(pack, patched, span)
            _reject_dropped_exception_candidate(pack, patched)
            _reject_incomplete_return_shape(pack, patched, span)
            _reject_ungrounded_sdk_names(pack, patched, span)
            drops: dict[str, Any] = {}
            flows = _verify_site_cleared(config, site, patched, span, drops)
            t_tests = time.perf_counter()
            tests_ok, test_err, record = _run_tests(config, site, patched)
            log.debug("recheck tests: %.3fs", time.perf_counter() - t_tests)
            if not tests_ok:
                feedback = trim_test_feedback(test_err or "tests failed")
                last_error = feedback
                continue
            why = ""
            why_budget = config.settings.max_tokens_per_site - site_tokens
            if why_budget > 0:
                why, why_tokens = _summarize(
                    client, pack, diff, config.settings, max_tokens=min(128, why_budget)
                )
                site_tokens += why_tokens
                report.tokens_used += why_tokens
            # An import line reads from the two sources, not from the model's sentence.
            swapped = import_swap_why(pack.full_source, patched, site.line, site.change)
            if swapped:
                why = swapped
            else:
                # A fix a type check shaped, or one the model gave no sentence for,
                # says what changed from the two sources and the findings it cleared.
                cleared = [*(resolved or []), *earlier]
                if caught(cleared) or caught_keys(cleared) or not why.strip():
                    why = (
                        change_why(
                            pack.full_source,
                            patched,
                            site.line,
                            span,
                            site.expr,
                            site.change,
                            cleared,
                        )
                        or why
                    )
            status = (
                SiteStatus.FIXED_VERIFIED
                if config.test_cmd
                else SiteStatus.FIXED_UNVERIFIED
            )
            block = "".join(patched.splitlines(keepends=True)[span[0] - 1 : span[1]])
            if config.test_cmd:
                unproven = _uncovered_why(
                    record, site.path, pack.full_source, block, why
                )
                if unproven:
                    status, why = SiteStatus.FIXED_NOT_COVERED, unproven
            if config.write:
                _write_file(config.root, site.path, patched)
            sink.update(edit=edit, block=block)
            sink["tokens"] = site_tokens
            sink["flows"] = flows
            return SiteResult(
                site=site,
                status=status,
                why=why,
                diff=diff,
                attempts=attempts,
                context=pack,
                dropped=list(drops.get("names") or []),
                dropped_note=drops.get("note") or "",
            )
        except RecheckError as exc:
            last_error = str(exc)
            repeated = _type_mismatches(exc.findings) & mismatched
            if repeated:
                # A plain type mismatch was already explained once: a further
                # attempt rarely does better, so it is handed off for review.
                kind = (
                    "dict keys still do not match"
                    if _KEYED.search(last_error)
                    else "argument type still incompatible"
                )
                last_error = f"{kind} after one retry: " + last_error
                break
            mismatched |= _type_mismatches(exc.findings)
            feedback = _with_earlier(last_error, exc.findings, earlier)
            feedback = _with_return_shape_hint(feedback, pack)
            earlier.extend(text for text in exc.findings if text not in earlier)
        except PatchError as exc:
            last_error = str(exc)
            feedback = last_error
        except Exception as exc:  # noqa: BLE001 — surface to retry / needs-human
            last_error = str(exc)
            feedback = last_error

    sink["tokens"] = site_tokens
    return SiteResult(
        site=site,
        status=SiteStatus.NEEDS_HUMAN,
        why="",
        diff=last_diff,
        attempts=attempts,
        error=last_error.split("\nNew release signatures", 1)[0].split(
            "\nWhat it requires", 1
        )[0]
        or "max attempts exhausted",
        context=pack,
    )


def _apply_splat_record_field(
    site: ImpactSite,
    config: ApplyConfig,
    pack: ContextPack,
    report: ApplyReport,
    *,
    sink: dict[str, Any] | None = None,
) -> SiteResult | None:
    """Delete a splat-attributed record field declaration with no model call.

    Sites whose expr is ``Record.field → call`` (Fix F attribution) name a
    class-body field that only existed to feed a removed callee keyword. When
    the field is not read elsewhere, drop its ``AnnAssign`` / ``Assign`` span
    deterministically and re-run the usual recheck. Other reads become
    needs-human with those use sites listed.
    """
    parsed = splat_record_field(site.expr)
    if parsed is None:
        return None
    if site.kind and site.kind not in {"param_removed", "param_renamed"}:
        return None
    record, field = parsed
    if site.old_signature and site.old_signature != field:
        return None
    span_info = class_body_field_span(pack.full_source, site.line)
    if span_info is None:
        return None
    start, end, name, class_name = span_info
    if name != field or class_name != record:
        return None
    uses = record_field_use_sites(
        config.root, record, field, skip_path=site.path, skip_lines=(start, end)
    )
    if uses:
        listed = "; ".join(uses)
        return SiteResult(
            site=site,
            status=SiteStatus.NEEDS_HUMAN,
            error=(f"cannot delete {record}.{field}: still read elsewhere ({listed})"),
            context=pack,
            attempts=0,
        )
    try:
        patched, span = delete_record_field(pack.full_source, site.line, field)
    except ValueError as exc:
        return SiteResult(
            site=site,
            status=SiteStatus.NEEDS_HUMAN,
            error=str(exc),
            context=pack,
            attempts=0,
        )
    diff = unified_diff_for(pack.file_path, pack.full_source, patched)
    drops: dict[str, Any] = {}
    try:
        flows = _verify_site_cleared(config, site, patched, span, drops)
        tests_ok, test_err, record_cov = _run_tests(config, site, patched)
    except RecheckError as exc:
        return SiteResult(
            site=site,
            status=SiteStatus.NEEDS_HUMAN,
            error=str(exc).split("\nNew release signatures", 1)[0],
            diff=diff,
            context=pack,
            attempts=0,
        )
    except PatchError as exc:
        return SiteResult(
            site=site,
            status=SiteStatus.NEEDS_HUMAN,
            error=str(exc),
            diff=diff,
            context=pack,
            attempts=0,
        )
    if not tests_ok:
        return SiteResult(
            site=site,
            status=SiteStatus.NEEDS_HUMAN,
            error=trim_test_feedback(test_err or "tests failed"),
            diff=diff,
            context=pack,
            attempts=0,
        )
    why = f"Removed `{record}.{field}` (no longer accepted by the callee)."
    status = (
        SiteStatus.FIXED_VERIFIED if config.test_cmd else SiteStatus.FIXED_UNVERIFIED
    )
    block = "".join(patched.splitlines(keepends=True)[span[0] - 1 : span[1]])
    if config.test_cmd:
        unproven = _uncovered_why(record_cov, site.path, pack.full_source, block, why)
        if unproven:
            status, why = SiteStatus.FIXED_NOT_COVERED, unproven
    note = drops.get("note") or ""
    if note:
        why = f"{why} {note}".strip()
    if config.write:
        _write_file(config.root, site.path, patched)
    if sink is not None:
        sink.update(block=block, tokens=0, flows=flows)
    return SiteResult(
        site=site,
        status=status,
        why=why,
        diff=diff,
        attempts=0,
        context=pack,
        dropped=list(drops.get("names") or []),
        dropped_note=note,
    )


def _propose(
    client: ModelClient,
    pack: ContextPack,
    settings: TokenFactorySettings,
    *,
    feedback: str,
    max_tokens: int,
) -> tuple[str, int]:
    turns = [
        ChatMessage(role=role, content=content)
        for role, content in propose_messages(pack, feedback=feedback)
    ]
    result = client.chat(
        model=settings.model,
        turns=turns,
        max_tokens=max_tokens,
        enable_thinking=settings.enable_thinking,
    )
    return result.content, result.total_tokens


def _summarize(
    client: ModelClient,
    pack: ContextPack,
    diff: str,
    settings: TokenFactorySettings,
    *,
    max_tokens: int,
) -> tuple[str, int]:
    turns = [
        ChatMessage(role=role, content=content)
        for role, content in summarize_messages(pack, diff)
    ]
    result = client.chat(
        model=settings.model_small,
        turns=turns,
        max_tokens=max_tokens,
        enable_thinking=settings.enable_thinking_small,
    )
    text = result.content.strip()
    why = text.splitlines()[0] if text else ""
    return why, result.total_tokens


def _verify_site_cleared(
    config: ApplyConfig,
    site: ImpactSite,
    patched: str,
    span: tuple[int, int],
    dropped: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Raise when the rewrite still breaks; return the release values it passes on.

    ``dropped`` is filled with the arguments the rewrite stopped passing."""
    flows: list[dict[str, Any]] = []
    drop_token = DROPPED.set(dropped)
    try:
        if (
            config.site_cleared is None
            and config.recheck_impact
            and config.routes is not None
        ):
            token = FLOWS.set(flows)
            try:
                _verify_against_release(config, site, patched, span)
            finally:
                FLOWS.reset(token)
            return flows
        _verify_against_release(config, site, patched, span)
        return flows
    finally:
        DROPPED.reset(drop_token)


def _verify_against_release(
    config: ApplyConfig, site: ImpactSite, patched: str, span: tuple[int, int]
) -> None:
    if config.site_cleared is not None:
        if not config.site_cleared(config.root, site, patched):
            raise PatchError("impact site still flagged after patch")
        return
    if not config.recheck_impact:
        return
    breaks = remaining_breaks(
        config.root,
        site,
        patched,
        span=span,
        fixtures=config.fixtures,
        allow_network=config.allow_network,
    )
    breaks = _route_breaks(config, site, patched, span, breaks)
    if breaks:
        # The finding is on the first line: a report cell keeps only that line.
        message = _breaks_message([text for text, _symbol in breaks])
        signatures = _new_signatures(config, site, [symbol for _text, symbol in breaks])
        if signatures:
            message += (
                "\nNew release signatures (read from its own code):\n"
                + "\n".join(signatures.values())
            )
        requires = _required_parameters(
            config, site, [symbol for _text, symbol in breaks]
        )
        if requires:
            message += "\nWhat it requires (read from its own code):\n" + "\n".join(
                requires
            )
            helpers = _repo_helpers(
                config, site, span, [symbol for _text, symbol in breaks]
            )
            if helpers:
                message += (
                    "\nExisting repo helpers that produce this type:\n"
                    + "\n".join(
                        f"- {item['helper']} ({item['import']}"
                        + (f"; call as {item['call']}" if item.get("call") else "")
                        + (f"; {item['note']}" if item.get("note") else "")
                        + ")"
                        + (
                            f"\n  Caution: {item['caution']}"
                            if item.get("caution")
                            else ""
                        )
                        for item in helpers
                    )
                )
        raise RecheckError(message, [text for text, _symbol in breaks])


def _breaks_message(texts: list[str]) -> str:
    """Reason text whose first line contains the finding, not only the prefix."""
    shown: list[str] = []
    for text in texts:
        text = (text or "").strip()
        if text and text not in shown:
            shown.append(text)
    if not shown:
        return "rewrite still breaks against the new release"
    return _fields_once(
        "rewrite still breaks against the new release: " + "; ".join(shown)
    )


_FIELDS_AT = re.compile(r"\((?:([\w, ]+) )?fields: ")


def _field_groups(text: str) -> list[tuple[int, int, str]]:
    """``(start, end, type names)`` of each ``(Name fields: ...)`` list in ``text``."""
    out: list[tuple[int, int, str]] = []
    at = 0
    while True:
        match = _FIELDS_AT.search(text, at)
        if match is None:
            return out
        depth, end = 0, match.start()
        while end < len(text):
            depth += {"(": 1, ")": -1}.get(text[end], 0)
            end += 1
            if depth == 0:
                break
        out.append((match.start(), end, match.group(1) or ""))
        at = end


def _fields_once(text: str, earlier: dict[str, str] | None = None) -> str:
    """Keep each field list the first time it appears.

    A copy later in the same text says ``(Name fields as above)``; one listed in
    an earlier result (``earlier`` maps the list to that site) says where."""
    seen: set[str] = set()
    out: list[str] = []
    at = 0
    for start, end, names in _field_groups(text):
        group = text[start:end]
        out.append(text[at:start])
        who = f"{names} fields" if names else "fields"
        if earlier and group in earlier:
            out.append(f"({who} listed at {earlier[group]})")
        elif group in seen:
            out.append(f"({who} as above)")
        else:
            out.append(group)
        seen.add(group)
        at = end
    out.append(text[at:])
    return "".join(out)


_FIXED = {
    SiteStatus.FIXED_VERIFIED,
    SiteStatus.FIXED_UNVERIFIED,
    SiteStatus.FIXED_NOT_COVERED,
    SiteStatus.FIXED_NEEDS_REVIEW,
}


def _fill_why(report: ApplyReport) -> None:
    """No fixed or needs-human result goes out without a reason, and a type's
    field list is printed once across the whole report.

    A needs-human ``why`` is one plain sentence for people; the full finding,
    with field lists and the instructions retry prompts carry, stays in ``error``."""
    listed: dict[str, str] = {}
    for index, result in enumerate(report.results):
        why = result.why
        if result.status == SiteStatus.NEEDS_HUMAN:
            why = plain_why(
                result.error or result.why, result.site.path
            ) or _change_summary(result)
        elif not why.strip() and result.status in _FIXED:
            why = _change_summary(result)
        if (
            result.dropped_note
            and result.status in _FIXED
            and result.dropped_note not in why
        ):
            # One line: a report cell keeps only the first line of ``why``.
            why = " ".join(why.split()) + " " + result.dropped_note
        shown_why, shown_error = (
            _fields_once(why, listed),
            _fields_once(result.error, listed),
        )
        label = f"{Path(result.site.path).name}:{result.site.line}"
        for text in (why, result.error):
            for start, end, _names in _field_groups(text):
                listed.setdefault(text[start:end], label)
        if (shown_why, shown_error) != (result.why, result.error):
            report.results[index] = replace(result, why=shown_why, error=shown_error)


def _change_summary(result: SiteResult) -> str:
    """A short reason built from the impact record when the model gave none."""
    site = result.site
    what = f"`{site.expr}`" if site.expr else f"{site.path}:{site.line}"
    because = f" ({site.change})" if site.change else ""
    if result.status == SiteStatus.NEEDS_HUMAN:
        return f"needs a human: {what}{because} was not fixed"
    return f"rewrote {what} for the new release{because}"


def _route_breaks(
    config: ApplyConfig,
    site: ImpactSite,
    patched: str,
    span: tuple[int, int],
    breaks: list[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Hand a finding that belongs to another site's rewrite back to that site.

    A finding about *this* site's expression inside the rewritten span stays
    here. A finding about another batch site's symbol — even when that other
    site shares this function — is deferred so a correct lead hunk is kept.
    A finding in a helper this batch did not rewrite stays here too, so the
    caller still has to stop passing the value on.
    """
    routes = config.routes
    if routes is None:
        return breaks
    kept: list[tuple[str, str]] = []
    for text, symbol in breaks:
        owner = _finding_owner(config.root, routes, site, patched, span, text, symbol)
        if owner is None:
            later = _upcoming_owner(config.root, routes, site, span, text, symbol)
            if later is not None:
                # That site's rewrite gets it in its prompt, and is not verified
                # while the read is still in it.
                for bucket in (routes.deferred, routes.traced):
                    found = bucket.setdefault(later, [])
                    if text not in found:
                        found.append(text)
                continue
            kept.append((text, symbol))
            continue
        for bucket in (routes.pending, routes.traced):
            found = bucket.setdefault(owner, [])
            if text not in found:
                found.append(text)
    return kept


def _finding_matches_site(site: ImpactSite, text: str, symbol: str = "") -> bool:
    """True when a recheck finding is about this site's symbol or expression."""
    if symbol and site.symbol and symbol == site.symbol:
        return True
    expr = (site.expr or "").strip()
    if expr and expr in text:
        return True
    if site.symbol and site.symbol in text:  # noqa: SIM103
        return True
    return False


def _finding_owner(
    root: Path,
    routes: _RouteState,
    site: ImpactSite,
    patched: str,
    span: tuple[int, int],
    text: str,
    symbol: str = "",
) -> int | None:
    located = _finding_at(text)
    if located is None:
        return None
    path, line = located
    inside = _path_match(path, site.path) and span[0] <= line <= span[1]
    # Own-symbol findings inside this span stay with the site under check.
    if inside and _finding_matches_site(site, text, symbol):
        return None
    for key, sink in routes.accepted.items():
        if key == routes.key:
            continue
        other = sink["site"]
        site_path = other.path.replace("\\", "/")
        if not _path_match(path, site_path):
            continue
        # Inside a shared span: only hand off findings about the other symbol.
        if inside and not _finding_matches_site(other, text, symbol):
            continue
        body = patched if _path_match(path, site.path) else _read(root / other.path)
        bounds = _span_in(body, sink.get("block") or "")
        if bounds is not None and bounds[0] <= line <= bounds[1]:
            return key
        if (
            inside
            and other.symbol
            and other.symbol != site.symbol
            and _finding_matches_site(other, text, symbol)
        ):
            return key
    return None


def _finding_at(text: str) -> tuple[str, int] | None:
    match = re.match(r"([^:\s].*?):(\d+)\b", text)
    if match is None:
        return None
    return match.group(1).replace("\\", "/"), int(match.group(2))


def _path_match(left: str, right: str) -> bool:
    a = left.replace("\\", "/").lstrip("./")
    b = right.replace("\\", "/").lstrip("./")
    return a == b or a.endswith("/" + b) or b.endswith("/" + a)


def _span_in(text: str, block: str) -> tuple[int, int] | None:
    if not block:
        return None
    at = text.find(block)
    if at < 0:
        return None
    first = text.count("\n", 0, at) + 1
    last = first + block.count("\n") - (1 if block.endswith("\n") else 0)
    return first, max(last, first)


def _expr_remains(block: str, finding: str) -> bool:
    """True when ``finding`` names an attribute read that ``block`` still contains."""
    if "no attribute " not in finding:
        return False
    match = re.match(r"^[^:\n]+:\d+\s+(.*?):\s", finding)
    expr = match.group(1).strip() if match else ""
    if not expr:
        return False
    # Quote style is not part of the read; the model may swap ' and ".
    return expr.replace('"', "'") in block.replace('"', "'")


def _retry_routed(
    config: ApplyConfig,
    client: ModelClient,
    report: ApplyReport,
    originals: dict[str, str],
    texts: dict[int, str],
    slots: dict[int, int],
) -> None:
    """Retry each rewrite a routed finding points at, with that finding as feedback."""
    routes = config.routes
    if routes is None:
        return
    accepted = routes.accepted
    guard = 0
    limit = max(4, len(slots) * (config.settings.max_attempts + 1))
    while routes.pending and guard < limit:
        guard += 1
        key, findings = routes.pending.popitem()
        sink = accepted.get(key)
        if sink is None:
            continue
        accepted.pop(key)
        site = sink["site"]
        _rebuild(config.root, originals, accepted, texts, site.path)
        moved = _relocate(config.root, site, texts.get(key, ""))
        note = _breaks_message(findings)
        block = sink.get("block") or ""
        if block:
            note += "\nThe rewrite this refers to:\n" + block
        routes.key = key
        retry_sink: dict[str, Any] = {"site": site}
        result = None
        used = report.results[slots[key]].attempts
        if (
            moved is not None
            and used < config.settings.max_attempts
            and sink.get("tokens", 0) < config.settings.max_tokens_per_site
        ):
            result = _apply_one(
                moved,
                config,
                client,
                report,
                feedback=note,
                spent=sink.get("tokens", 0),
                used=used,
                sink=retry_sink,
            )
        if result is not None and result.status == SiteStatus.FIXED_UNVERIFIED:
            accepted[key] = retry_sink
            report.results[slots[key]] = result
            continue
        _rebuild(config.root, originals, accepted, texts, site.path)
        previous = result or report.results[slots[key]]
        error = previous.error if previous.error else note
        report.results[slots[key]] = SiteResult(
            site=site,
            status=SiteStatus.NEEDS_HUMAN,
            diff=previous.diff,
            attempts=previous.attempts,
            error=error,
            context=previous.context,
        )


_UNCALLED_WHY = "no rewritten site calls this function"


def _why_when_uncalled(accepted: dict[int, dict[str, Any]], key: int) -> str:
    """Why text when a loosened ``Any`` parameter is still attribute-read and no
    other rewritten site calls the function. Otherwise empty, so the model's
    sentence stands."""
    name = _any_param_still_read(accepted.get(key, {}).get("block") or "")
    if not name:
        return ""
    for other, sink in accepted.items():
        if other != key and _calls(sink.get("block") or "", name):
            return ""
    return _UNCALLED_WHY


def _any_param_still_read(source: str) -> str:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ""
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = {
            arg.arg
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
            if _annotation_is_any(arg.annotation)
        }
        if not params:
            continue
        for child in ast.walk(node):
            if (
                isinstance(child, ast.Attribute)
                and isinstance(child.value, ast.Name)
                and child.value.id in params
            ):
                return node.name
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id in {"getattr", "hasattr"}
                and child.args
                and isinstance(child.args[0], ast.Name)
                and child.args[0].id in params
            ):
                return node.name
    return ""


def _annotation_is_any(node: ast.AST | None) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.strip() in {"Any", "typing.Any"}
    if isinstance(node, ast.Name):
        return node.id == "Any"
    if isinstance(node, ast.Attribute):
        return node.attr == "Any"
    return False


def _calls(source: str, name: str) -> bool:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        called = (
            func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        )
        if called == name:
            return True
    return False


def _drop_traced_reads(
    config: ApplyConfig,
    report: ApplyReport,
    originals: dict[str, str],
    texts: dict[int, str],
    slots: dict[int, int],
) -> None:
    """A site is not verified while a masked-read finding still matches its rewrite."""
    routes = config.routes
    if routes is None:
        return
    for key, findings in list(routes.traced.items()):
        sink = routes.accepted.get(key)
        if sink is None:
            continue
        lingering = [
            text for text in findings if _expr_remains(sink.get("block") or "", text)
        ]
        if not lingering:
            continue
        routes.accepted.pop(key)
        _rebuild(config.root, originals, routes.accepted, texts, sink["site"].path)
        previous = report.results[slots[key]]
        report.results[slots[key]] = SiteResult(
            site=sink["site"],
            status=SiteStatus.NEEDS_HUMAN,
            diff=previous.diff,
            attempts=previous.attempts,
            error=_breaks_message(lingering),
            context=previous.context,
        )


def _final_recheck(
    config: ApplyConfig,
    scratch: Path,
    report: ApplyReport,
    originals: dict[str, str],
    texts: dict[int, str],
    slots: dict[int, int],
    accepted: dict[int, dict[str, Any]],
    work: ApplyConfig | None = None,
    client: ModelClient | None = None,
) -> bool:
    """Recheck every accepted rewrite against the finished migration.

    Each site was checked when it was written, before later sites changed what
    flows into it (a caller's new return type reaching an ``Any`` parameter).
    A flagged site gets the finding back once (with ``work`` and ``client``),
    within its token budget. If that does not clear it, the site needs a human,
    with the finding as its reason; passing tests do not clear a finding.
    True when the tree changed (a site was retried or dropped)."""
    dropped = False
    if config.site_cleared is not None or not config.recheck_impact:
        return dropped
    # Dropping one rewrite restores its original code, which can break a rewrite
    # that calls it and was already rechecked: repeat until nothing more drops.
    # A finding inside another accepted rewrite is that rewrite's to answer.
    handed: dict[int, list[str]] = {}
    changed = True
    while changed and accepted:
        changed = False
        for owner, texts_found in _undefined_names(
            scratch, originals, accepted, texts
        ).items():
            for text in texts_found:
                if text not in handed.setdefault(owner, []):
                    handed[owner].append(text)
        for key in list(accepted):
            if key not in accepted:
                continue
            sink = accepted[key]
            site = sink["site"]
            if sink.get("hold"):
                continue
            message = _unfixed_feeder(work, report, slots, accepted, key)
            if message:
                # What this function receives or uses is still the old release's.
                accepted.pop(key)
                previous = report.results[slots[key]]
                report.results[slots[key]] = SiteResult(
                    site=site,
                    status=SiteStatus.NEEDS_HUMAN,
                    diff=previous.diff,
                    attempts=previous.attempts,
                    error=message,
                    why=message,
                    context=previous.context,
                )
                _rebuild(scratch, originals, accepted, texts, site.path)
                dropped = changed = True
                continue
            body = _read(scratch / site.path)
            span = _span_in(body, sink.get("block") or "")
            breaks: list[tuple[str, str]] = []
            if span is None and not handed.get(key):
                continue
            try:
                if span is not None:
                    # The finished migration: Optional values that reach a place None breaks count too.
                    none_token = NONE_CHECK.set(True)
                    try:
                        breaks = remaining_breaks(
                            scratch,
                            site,
                            body,
                            span=span,
                            fixtures=config.fixtures,
                            allow_network=config.allow_network,
                            original=originals.get(site.path, ""),
                        )
                    finally:
                        NONE_CHECK.reset(none_token)
            except Exception:  # noqa: BLE001 — a recheck that cannot run keeps the earlier verdict
                breaks = []
            span = span or (site.line, site.line)
            findings: list[str] = []
            for text, symbol in breaks:
                owner = _accepted_owner(
                    scratch, accepted, key, span, site.path, text, symbol
                )
                if owner is None:
                    findings.append(text)
                elif text not in handed.setdefault(owner, []):
                    handed[owner].append(text)
                    changed = True
            findings += [text for text in handed.pop(key, []) if text not in findings]
            if not findings:
                continue
            accepted.pop(key)
            previous = report.results[slots[key]]
            message = _breaks_message(findings)
            if _retry_final(
                work,
                client,
                report,
                originals,
                texts,
                slots,
                key,
                sink,
                message,
                findings,
            ):
                dropped = changed = True
                continue
            if all(_UNDEFINED in text for text in findings):
                # Reverting would bring back an import the new release no longer
                # has; the rewrite stays in the diff, but it is not verified.
                sink["hold"] = message
                accepted[key] = sink
                _rebuild(scratch, originals, accepted, texts, site.path)
                changed = True
                continue
            depends = _unresolved_dependencies(
                scratch, report, texts, slots, accepted, findings
            )
            if depends:
                message += (
                    "; depends on "
                    + ", ".join(depends)
                    + ", whose fix was not applied (needs a human)"
                )
            report.results[slots[key]] = SiteResult(
                site=site,
                status=SiteStatus.NEEDS_HUMAN,
                diff=previous.diff,
                attempts=previous.attempts,
                error=message,
                why=message,
                context=previous.context,
            )
            _rebuild(scratch, originals, accepted, texts, site.path)
            dropped = changed = True
    return dropped


_UNDEFINED = " is no longer imported or defined after the rewrite at "


def _undefined_names(
    scratch: Path,
    originals: dict[str, str],
    accepted: dict[int, dict[str, Any]],
    texts: dict[int, str],
) -> dict[int, list[str]]:
    """Names a changed file still uses (annotations included, even when they are
    never evaluated) that it no longer imports or defines, by the site whose
    original line bound them."""
    out: dict[int, list[str]] = {}
    by_path: dict[str, list[int]] = {}
    for key, sink in accepted.items():
        if not sink.get("hold"):
            by_path.setdefault(sink["site"].path, []).append(key)
    for path, keys in by_path.items():
        before, after = originals.get(path, ""), _read(scratch / path)
        if before == after:
            continue
        try:
            old_tree, new_tree = ast.parse(before), ast.parse(after)
        except SyntaxError:
            continue
        lost = _bound_names(old_tree) - _bound_names(new_tree)
        if not lost:
            continue
        uses = _used_names(new_tree)
        for name in sorted(lost):
            if name not in uses:
                continue
            owner = next(
                (key for key in keys if name in _bound_by_line(texts.get(key, ""))),
                None,
            )
            if owner is None:
                continue
            site = accepted[owner]["site"]
            line = uses[name]
            out.setdefault(owner, []).append(
                f"{path}:{line} {name}: name {name} is no longer imported or defined after the rewrite at "
                f"{path}:{site.line} removed it, but line {line} still uses it; it is not in the new release "
                f"under that import: keep the name defined, or use the type the call now returns, read from "
                f"the new release's code"
            )
    return out


def _bound_names(tree: ast.Module) -> set[str]:
    """Every name the module binds anywhere: imports, defs, classes, arguments, targets."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(
                (alias.asname or alias.name).split(".")[0] for alias in node.names
            )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
    return names


def _used_names(tree: ast.Module) -> dict[str, int]:
    """Loaded names (first line), including those inside string annotations."""
    uses: dict[str, int] = {}

    def add(node: ast.AST, line: int) -> None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                uses.setdefault(sub.id, line or getattr(sub, "lineno", 0))
            elif isinstance(sub, ast.Constant) and isinstance(sub.value, str) and line:
                try:
                    add(ast.parse(sub.value.strip(), mode="eval"), line)
                except SyntaxError:
                    pass

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            uses.setdefault(node.id, node.lineno)
        annotations: list[ast.AST] = []
        if isinstance(node, ast.arg) and node.annotation is not None:
            annotations.append(node.annotation)
        elif (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.returns is not None
        ):
            annotations.append(node.returns)
        elif isinstance(node, ast.AnnAssign):
            annotations.append(node.annotation)
        for annotation in annotations:
            add(annotation, annotation.lineno)
    return uses


def _bound_by_line(text: str) -> set[str]:
    """Names the site's original line binds (an import, def or assignment)."""
    try:
        return _bound_names(ast.parse(text.strip()))
    except SyntaxError:
        return set()


def _unfixed_feeder(
    work: ApplyConfig | None,
    report: ApplyReport,
    slots: dict[int, int],
    accepted: dict[int, dict[str, Any]],
    key: int,
    *,
    upfront: bool = False,
    consumer: ImpactSite | None = None,
) -> str:
    """Reason text when a site this one depends on ended needs-human; else empty.

    ``upfront``: checked before the rewrite, which then does not happen.

    A feeder that failed only because of this consumer's lines (or other
    not-yet-fixed peers) is not a hard block — that is mutual ordering
    pressure; each correct hunk is still attempted in turn.
    """
    routes = work.routes if work is not None else None
    if routes is None:
        return ""
    if consumer is None and key in slots:
        consumer = report.results[slots[key]].site
    for other in routes.feeders.get(key, []):
        if other in accepted or other not in slots:
            continue
        result = report.results[slots[other]]
        if result.status != SiteStatus.NEEDS_HUMAN:
            continue
        if _feeder_blocked_only_by_peers(
            result, consumer, report, slots, accepted, routes, other
        ):
            continue
        where = f"{result.site.path}:{result.site.line}"
        if routes.edge_kind.get((key, other)) == "import":
            head = f"the import or definition at {where} that it uses was not fixed (needs a human)"
        else:
            head = f"its caller {where} was not fixed (needs a human)"
        if upfront:
            return head + ", so this site was not rewritten against it"
        if routes.edge_kind.get((key, other)) == "import":
            return head + ", so this rewrite builds on code that is not there"
        return head + ", so the value this rewrite expects never arrives"
    return ""


def _feeder_blocked_only_by_peers(
    feeder: SiteResult,
    consumer: ImpactSite | None,
    report: ApplyReport,
    slots: dict[int, int],
    accepted: dict[int, dict[str, Any]],
    routes: _RouteState,
    feeder_key: int,
) -> bool:
    """True when the feeder's needs-human reason cites only peer sites' lines."""
    message = feeder.error or feeder.why or ""
    if "rewrite still breaks" not in message and "still uses" not in message:
        return False
    cited = [
        (p.replace("\\", "/"), int(n))
        for p, n in re.findall(r"([^:\s][^:\n]*):(\d+)\b", message)
    ]
    if not cited:
        return False
    peer_lines = _peer_site_lines(report, slots, accepted, routes, feeder_key, consumer)
    if not peer_lines:
        return False
    return all((path, line) in peer_lines for path, line in cited)


def _peer_site_lines(
    report: ApplyReport,
    slots: dict[int, int],
    accepted: dict[int, dict[str, Any]],
    routes: _RouteState,
    feeder_key: int,
    consumer: ImpactSite | None,
) -> set[tuple[str, int]]:
    """Lines owned by not-yet-accepted peers (upcoming, pending, or the consumer)."""
    out: set[tuple[str, int]] = set()
    if consumer is not None:
        out.add((consumer.path.replace("\\", "/"), consumer.line))
    for key, (site, _text) in routes.upcoming.items():
        if key != feeder_key:
            out.add((site.path.replace("\\", "/"), site.line))
    for key, index in slots.items():
        if key == feeder_key or key in accepted:
            continue
        site = report.results[index].site
        out.add((site.path.replace("\\", "/"), site.line))
    return out


def _repeated_decorator(patched: str, span: tuple[int, int]) -> str:
    """A decorator listed twice on a rewritten def (the splice kept the old one too)."""
    try:
        tree = ast.parse(patched)
    except SyntaxError:
        return ""
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and span[0] <= node.lineno <= span[1]
        ):
            seen: list[str] = []
            for deco in node.decorator_list:
                text = ast.unparse(deco)
                if text in seen:
                    return f"@{text} on {node.name}"
                seen.append(text)
    return ""


def _accepted_owner(
    scratch: Path,
    accepted: dict[int, dict[str, Any]],
    key: int,
    span: tuple[int, int],
    path: str,
    text: str,
    symbol: str = "",
) -> int | None:
    """The other accepted rewrite whose block holds this finding, if any."""
    located = _finding_at(text)
    if located is None:
        return None
    site = accepted[key]["site"]
    inside = _path_match(located[0], path) and span[0] <= located[1] <= span[1]
    # Own-symbol finding inside this span stays here.
    if inside and _finding_matches_site(site, text, symbol):
        return None
    for other, sink in accepted.items():
        if other == key or not _path_match(located[0], sink["site"].path):
            continue
        other_site = sink["site"]
        if inside and not _finding_matches_site(other_site, text, symbol):
            continue
        bounds = _span_in(_read(scratch / other_site.path), sink.get("block") or "")
        if bounds is not None and bounds[0] <= located[1] <= bounds[1]:
            return other
        if (
            inside
            and other_site.symbol
            and other_site.symbol != site.symbol
            and _finding_matches_site(other_site, text, symbol)
        ):
            return other
    return None


def _retry_final(
    work: ApplyConfig | None,
    client: ModelClient | None,
    report: ApplyReport,
    originals: dict[str, str],
    texts: dict[int, str],
    slots: dict[int, int],
    key: int,
    sink: dict[str, Any],
    message: str,
    findings: list[str] | None = None,
) -> bool:
    """One more attempt for a site the final recheck flagged; True when it is accepted again.

    The site is already out of ``accepted``. On failure its file is rebuilt
    without it, as a plain drop would leave it."""
    routes = work.routes if work is not None else None
    site = sink["site"]
    if routes is None or client is None or key in routes.retried:
        return False
    routes.retried.add(key)
    accepted = routes.accepted
    _rebuild(work.root, originals, accepted, texts, site.path)
    moved = _relocate(work.root, site, texts.get(key, ""))
    if moved is None or sink.get("tokens", 0) >= work.settings.max_tokens_per_site:
        return False
    feedback = message
    if sink.get("block"):
        feedback += "\nThe rewrite this refers to:\n" + sink["block"]
    routes.key = key
    retry_sink: dict[str, Any] = {"site": site}
    result = _apply_one(
        moved,
        work,
        client,
        report,
        feedback=feedback,
        spent=sink.get("tokens", 0),
        used=max(0, work.settings.max_attempts - 1),
        sink=retry_sink,
        resolved=findings,
    )
    if result.status != SiteStatus.FIXED_UNVERIFIED:
        _rebuild(work.root, originals, accepted, texts, site.path)
        return False
    accepted[key] = retry_sink
    report.results[slots[key]] = result
    return True


def _dependency_order(
    root: Path,
    sites: list[ImpactSite],
    covered: dict[int, str],
    routes: _RouteState | None = None,
) -> list[ImpactSite]:
    """Rewrite order from a dependency graph across the sites: producers first.

    A site depends on another when it calls the other's function (the caller
    decides what value arrives), and when its code uses a name another site's
    module-level line binds (the import or definition it uses). An import of a
    removed name also waits for the callers of a function that has the name as
    a parameter annotation, so the type that now arrives there is known; that
    edge only orders, it does not block. A cycle is one group, rewritten in the
    given order. ``routes`` gets each site's blocking producers (outside its
    group), the kind of each edge, and every producer whose code it builds on."""
    info: dict[int, dict[str, Any]] = {}
    for site in sites:
        if id(site) in covered or site.via_wrapper:
            continue
        source = _read(root / site.path)
        try:
            tree = ast.parse(source)
            found = enclosing_function(source, site.line)
        except (ContextError, SyntaxError):
            continue
        binds: set[str] = set()
        if found is None:
            found = module_statement(source, site.line)
            if found is None:
                continue
            try:
                binds = _bound_names(ast.parse(textwrap.dedent(found[1])))
            except SyntaxError:
                binds = set()
        name, _text, start, end = found
        calls = {
            node.func.attr
            if isinstance(node.func, ast.Attribute)
            else getattr(node.func, "id", "")
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and start <= node.lineno <= end
        }
        loads = {used for used, line in _used_in_span(tree, (start, end))}
        annotated = (
            {
                use["function"]
                for use in name_uses(source, removed_names(source, site), (start, end))
                if use.get("param") and not use.get("in_this_function")
            }
            if binds
            else set()
        )
        info[id(site)] = {
            "site": site,
            "name": name,
            "calls": calls - {name, ""},
            "loads": loads - binds,
            "binds": binds,
            "annotated": annotated,
        }
    nodes = [site for site in sites if id(site) in info]
    hard: dict[int, dict[int, str]] = {id(site): {} for site in nodes}
    soft: dict[int, set[int]] = {id(site): set() for site in nodes}
    for consumer in nodes:
        mine = info[id(consumer)]
        for producer in nodes:
            if producer is consumer:
                continue
            theirs = info[id(producer)]
            if mine["name"] and mine["name"] in theirs["calls"]:
                hard[id(consumer)].setdefault(id(producer), "call")
            elif (
                theirs["binds"]
                and producer.path == consumer.path
                and theirs["binds"] & mine["loads"]
            ):
                hard[id(consumer)].setdefault(id(producer), "import")
            if mine["annotated"] and mine["annotated"] & theirs["calls"]:
                soft[id(consumer)].add(id(producer))
    edges = {key: set(hard[key]) | soft[key] for key in hard}
    group = _cycle_groups([id(site) for site in nodes], edges)
    rank = {id(site): index for index, site in enumerate(sites)}
    members: dict[int, list[int]] = {}
    for key in sorted(group, key=lambda item: rank[item]):
        members.setdefault(group[key], []).append(key)
    waiting = {
        number: {group[p] for key in keys for p in edges[key] if group[p] != number}
        for number, keys in members.items()
    }
    order: list[int] = []
    placed: set[int] = set()
    while len(placed) < len(members):
        ready = [
            number
            for number in members
            if number not in placed and waiting[number] <= placed
        ]
        if not ready:  # cannot happen once cycles are grouped; keep the given order
            ready = [number for number in members if number not in placed]
        best = min(ready, key=lambda number: rank[members[number][0]])
        placed.add(best)
        order.extend(members[best])
    if routes is not None:
        for key in hard:  # noqa: PLC0206
            outside = [p for p in hard[key] if group[p] != group[key]]
            if outside:
                routes.feeders[key] = sorted(
                    outside, key=lambda item: order.index(item)
                )
            for p, kind in hard[key].items():
                routes.edge_kind[(key, p)] = kind
            routes.producers[key] = sorted(
                edges[key], key=lambda item: order.index(item)
            )
    by_key = {id(site): site for site in nodes}
    out = [by_key[key] for key in order]
    # Sites outside the graph (covered lines, wrappers, unparsable) keep their place after.
    out += [site for site in sites if id(site) not in by_key]
    return out


def _cycle_groups(keys: list[int], edges: dict[int, set[int]]) -> dict[int, int]:
    """Strongly connected components (Tarjan): key -> group number."""
    index: dict[int, int] = {}
    low: dict[int, int] = {}
    stack: list[int] = []
    on: set[int] = set()
    group: dict[int, int] = {}
    counter = [0, 0]

    def visit(key: int) -> None:
        index[key] = low[key] = counter[0]
        counter[0] += 1
        stack.append(key)
        on.add(key)
        for other in edges.get(key, ()):
            if other not in index:
                visit(other)
                low[key] = min(low[key], low[other])
            elif other in on:
                low[key] = min(low[key], index[other])
        if low[key] == index[key]:
            while True:
                item = stack.pop()
                on.discard(item)
                group[item] = counter[1]
                if item == key:
                    break
            counter[1] += 1

    for key in keys:
        if key not in index:
            visit(key)
    return group


def _used_in_span(tree: ast.Module, span: tuple[int, int]) -> set[tuple[str, int]]:
    """Names loaded in ``span`` (string annotations included), with their lines."""
    return {
        (name, line)
        for name, lines in _name_lines(tree).items()
        for line in lines
        if span[0] <= line <= span[1]
    }


def _name_lines(tree: ast.Module) -> dict[str, set[int]]:
    out: dict[str, set[int]] = {}

    def add(node: ast.AST, line: int) -> None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                out.setdefault(sub.id, set()).add(line or sub.lineno)
            elif isinstance(sub, ast.Constant) and isinstance(sub.value, str) and line:
                try:
                    add(ast.parse(sub.value.strip(), mode="eval"), line)
                except SyntaxError:
                    pass

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            out.setdefault(node.id, set()).add(node.lineno)
        for annotation in _annotations_of(node):
            add(annotation, annotation.lineno)
    return out


def _annotations_of(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.arg) and node.annotation is not None:
        return [node.annotation]
    if (
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.returns is not None
    ):
        return [node.returns]
    if isinstance(node, ast.AnnAssign):
        return [node.annotation]
    return []


def _with_received_types(
    config: ApplyConfig, site: ImpactSite, uses: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Add the new-release type an accepted rewrite now passes to each annotated use."""
    routes = config.routes
    if routes is None or not uses:
        return uses
    out: list[dict[str, Any]] = []
    for use in uses:
        item = dict(use)
        for key, sink in routes.accepted.items():
            if key == routes.key or "now_receives" in item:
                continue
            for flow in sink.get("flows") or []:
                if (
                    item.get("param")
                    and flow.get("callee") == item.get("function")
                    and flow.get("param") == item["param"]
                    and _path_match(flow.get("callee_path", ""), site.path)
                ):
                    item["now_receives"] = (
                        f"{flow['types']} ({flow['release']}), passed from {flow['from']}"
                    )
                    if flow.get("imports"):
                        item["import_for_it"] = list(flow["imports"])
                    break
        out.append(item)
    return out


def _producer_rewrites(config: ApplyConfig, pack: ContextPack) -> list[dict[str, Any]]:
    """Finished new code of the sites this one depends on, not already shown."""
    routes = config.routes
    if routes is None:
        return []
    shown = {item.get("rewritten_code") for item in pack.connected}
    out: list[dict[str, Any]] = []
    for other in routes.producers.get(routes.key, []):
        sink = routes.accepted.get(other)
        if sink is None or other == routes.key:
            continue
        block = sink.get("block") or ""
        if not block or block in shown:
            continue
        item: dict[str, Any] = {
            "site": f"{sink['site'].path}:{sink['site'].line}",
            "rewritten_code": block,
        }
        edits = getattr(sink.get("edit"), "line_edits", ()) or ()
        if edits:
            item["also_changed_lines"] = [new.strip() for _line, _old, new in edits]
        out.append(item)
    return out


def _upcoming_owner(
    root: Path,
    routes: _RouteState,
    site: ImpactSite,
    span: tuple[int, int],
    text: str,
    symbol: str = "",
) -> int | None:
    """The not-yet-rewritten site whose function holds this finding, if any.

    Outside this span, location in the other's function is enough (masked reads
    in a helper, sibling same-expr sites). Inside a shared span, only findings
    about another site's symbol are handed off; own-symbol findings stay here.
    """
    located = _finding_at(text)
    if located is None:
        return None
    path, line = located
    inside = _path_match(path, site.path) and span[0] <= line <= span[1]
    if inside and _finding_matches_site(site, text, symbol):
        return None
    for key, (other, line_text) in routes.upcoming.items():
        if not _path_match(path, other.path):
            continue
        if inside and not _finding_matches_site(other, text, symbol):
            continue
        moved = _relocate(root, other, line_text) or other
        try:
            found = enclosing_function(_read(root / moved.path), moved.line)
        except ContextError:
            found = None
        first, last = (found[2], found[3]) if found else (moved.line, moved.line)
        if first <= line <= last:
            return key
    return None


def _connected(
    config: ApplyConfig, site: ImpactSite, pack: ContextPack
) -> list[dict[str, Any]]:
    """What already rewritten sites now pass into this function, typed by the new release."""
    routes = config.routes
    if routes is None or not pack.function_name:
        return []
    out: list[dict[str, Any]] = []
    for key, sink in routes.accepted.items():
        if key == routes.key:
            continue
        for flow in sink.get("flows") or []:
            if flow.get("callee") != pack.function_name or not _path_match(
                flow.get("callee_path", ""), site.path
            ):
                continue
            item = {
                "from": flow["from"],
                "passes": f"{flow['param']} = {flow['types']} ({flow['release']})",
                "fields": flow.get("fields") or [],
                "rewritten_code": sink.get("block") or "",
            }
            if item not in out:
                out.append(item)
    findings = routes.deferred.get(routes.key) or []
    if findings:
        out.append({"findings_in_this_function": list(findings)})
    return out


def _unresolved_dependencies(
    scratch: Path,
    report: ApplyReport,
    texts: dict[int, str],
    slots: dict[int, int],
    accepted: dict[int, dict[str, Any]],
    findings: list[str],
) -> list[str]:
    """Sites left for a human whose function holds a finding: the rewrite leans on them."""
    out: list[str] = []
    for key, index in slots.items():
        result = report.results[index]
        if key in accepted or result.status != SiteStatus.NEEDS_HUMAN:
            continue
        moved = _relocate(scratch, result.site, texts.get(key, "")) or result.site
        body = _read(scratch / moved.path)
        try:
            span = enclosing_function(body, moved.line)
        except ContextError:
            span = None
        first, last = (span[2], span[3]) if span else (moved.line, moved.line)
        for text in findings:
            located = _finding_at(text)
            if (
                located
                and _path_match(located[0], moved.path)
                and first <= located[1] <= last
            ):
                label = f"{result.site.path}:{result.site.line}"
                if label not in out:
                    out.append(label)
                break
    return out


class RecheckError(PatchError):
    """Recheck findings for one attempt; ``findings`` carries them one by one."""

    def __init__(self, message: str, findings: list[str]) -> None:
        super().__init__(message)
        self.findings = findings


def _with_earlier(message: str, current: list[str], earlier: list[str]) -> str:
    """Remind the model of findings an earlier attempt hit that this one did not repeat."""
    missing = [text for text in earlier if text not in current]
    if not missing:
        return message
    head, sep, tail = message.partition("\nNew release signatures")
    head += "\nEarlier attempts also broke (keep these fixed):\n- " + "\n- ".join(
        missing
    )
    return head + sep + tail


def _with_return_shape_hint(message: str, pack: ContextPack) -> str:
    """Append attribute names when a return-shape break still lacks them in feedback."""
    shape = {}
    if isinstance(pack.release_diff, dict):
        raw = pack.release_diff.get("return_shape")
        if isinstance(raw, dict):
            shape = raw
    if not shape:
        shape = dict(pack.site.return_shape or {})
    fields = [str(item) for item in (shape.get("attributes") or []) if item]
    consumes = span_consumes_call_result(
        pack.full_source, pack.function_start_line, pack.function_end_line
    )
    if not consumes:
        # Nested paths only belong in feedback for sites that index the result.
        fields = [item for item in fields if "[" not in item]
    if not fields:
        return message
    joined = ", ".join(fields)
    if joined in message and "attributes" in message.lower():
        return message
    tip = (
        f"New return value attributes: {joined}. "
        "Index those attributes on the result (do not keep container indexing); "
        "leave call arguments unchanged unless a parameter was renamed or removed."
    )
    head, sep, tail = message.partition("\nNew release signatures")
    if tip in head:
        return message
    return head.rstrip() + "\n" + tip + sep + tail


def _reject_incomplete_return_shape(
    pack: ContextPack, patched: str, span: tuple[int, int]
) -> None:
    """Require nested return_shape paths when the note publishes them.

    Only for sites whose original span consumes the call result (attribute or
    subscript on the call / a name bound from it). Alias lines, bare
    ``return <call>`` pass-throughs, and assignment targets are skipped.
    """
    if not span_consumes_call_result(
        pack.full_source, pack.function_start_line, pack.function_end_line
    ):
        return
    shape = (
        pack.release_diff.get("return_shape")
        if isinstance(pack.release_diff, dict)
        else None
    )
    if not isinstance(shape, dict) or not shape:
        shape = dict(pack.site.return_shape or {})
    fields = [str(item) for item in (shape.get("attributes") or []) if item]
    nested = [item for item in fields if "[" in item]
    if not nested:
        return
    lines = patched.splitlines()
    block = "\n".join(lines[span[0] - 1 : span[1]])
    missing = [path for path in nested if not _return_path_covered(block, path)]
    if not missing:
        return
    joined = ", ".join(missing)
    raise PatchError(
        f"rewrite must use nested return attribute path(s) {joined} "
        "(do not keep container indexing or invent element fields); "
        f"New return value attributes: {', '.join(fields)}"
    )


def _return_path_covered(block: str, path: str) -> bool:
    if path in block:
        return True
    if "[0]." in path:
        leaf = path.split("[0].", 1)[1]
        if leaf and leaf in block:
            return True
    return False


def _drop_fresh_literal_kwargs(
    pack: ContextPack, patched: str, span: tuple[int, int]
) -> str:
    """Remove invented optional kwargs the old call never passed.

    Drops fresh ``ast.Constant`` values and invented ``Name.attr`` enum-style
    class attributes that are not public class attributes of ``Name`` on the
    target SDK. Only when return-shape guidance is in play (removed→candidate or
    ``response_shape``): other rewrite classes use deliberate bad kwargs in
    retry tests and must keep them for feedback.
    """
    import ast

    shape = (
        pack.release_diff.get("return_shape")
        if isinstance(pack.release_diff, dict)
        else None
    )
    if not isinstance(shape, dict) or not shape:
        return patched
    old_kwargs = {
        str(name) for name in (pack.release_diff.get("call_kwargs") or []) if name
    }
    old_constants = _call_constants_at_line(pack.full_source, pack.site.line)
    dependency = pack.site.dependency or ""
    try:
        tree = ast.parse(patched)
    except SyntaxError:
        return patched
    edits: list[tuple[int, int, int, int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        line = getattr(node, "lineno", 0) or 0
        if not (span[0] <= line <= span[1]):
            continue
        keep: list[ast.keyword] = []
        dropped = False
        for keyword in node.keywords:
            if not isinstance(keyword.arg, str) or keyword.arg in old_kwargs:
                keep.append(keyword)
                continue
            if (
                isinstance(keyword.value, ast.Constant)
                and keyword.value.value not in old_constants
            ):
                dropped = True
                continue
            if _is_invented_type_attr(keyword.value, dependency):
                dropped = True
                continue
            keep.append(keyword)
        if not dropped:
            continue
        start = getattr(node, "lineno", None)
        end = getattr(node, "end_lineno", None)
        col = getattr(node, "col_offset", None)
        end_col = getattr(node, "end_col_offset", None)
        if start is None or end is None or col is None or end_col is None:
            continue
        rebuilt = ast.Call(func=node.func, args=list(node.args), keywords=keep)
        try:
            text = ast.unparse(rebuilt)
        except Exception:  # noqa: BLE001, S112
            continue
        edits.append((int(start), int(end), int(col), int(end_col), text))
    if not edits:
        return patched
    lines = patched.splitlines(keepends=True)
    # Apply from the bottom so earlier offsets stay valid within a line.
    for start, end, col, end_col, text in sorted(edits, reverse=True):
        if start != end:
            # Multi-line calls: replace the whole call span via unparse on one line.
            before = "".join(lines[: start - 1])
            after = "".join(lines[end:])
            indent = lines[start - 1][:col] if col <= len(lines[start - 1]) else ""
            lines = (before + indent + text + "\n" + after).splitlines(keepends=True)
            continue
        line = lines[start - 1]
        lines[start - 1] = line[:col] + text + line[end_col:]
    return "".join(lines)


def _is_invented_type_attr(value: ast.AST, dependency: str) -> bool:
    """True when ``value`` is ``Name.attr`` and ``attr`` is not a class attribute of ``Name``."""
    import ast

    if not (
        isinstance(value, ast.Attribute)
        and isinstance(value.value, ast.Name)
        and isinstance(value.attr, str)
    ):
        return False
    return not _sdk_class_has_attr(dependency, value.value.id, value.attr)


def _sdk_class_has_attr(dependency: str, class_name: str, attr: str) -> bool:
    """True when ``class_name.attr`` is a public class-body attribute on the target SDK.

    Constructor parameters and ``self.`` instance fields do not count — only
    assignments / annotated names on the class body itself.
    """
    if not dependency or not class_name or not attr or attr.startswith("_"):
        return False
    import importlib

    from conduit.apply.inventory import _package_sources, package_root

    top = package_root(dependency)
    importlib.invalidate_caches()
    sources = _package_sources(top, search_path=None)
    if not sources:
        return False
    for text in sources.values():
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef) or node.name != class_name:
                continue
            for child in node.body:
                if isinstance(child, ast.Assign):
                    for target in child.targets:
                        if isinstance(target, ast.Name) and target.id == attr:
                            return True
                elif (
                    isinstance(child, ast.AnnAssign)
                    and isinstance(child.target, ast.Name)
                    and child.target.id == attr
                ):
                    return True
    return False


def _call_constants_at_line(source: str, line: int) -> set[object]:
    """Literal values passed on the call spanning ``line`` (1-based)."""
    import ast

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    best: ast.Call | None = None
    best_span: int | None = None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        start = getattr(node, "lineno", None)
        end = getattr(node, "end_lineno", start)
        if start is None or end is None:
            continue
        if start <= line <= end:
            span = end - start
            if best is None or span < (best_span or 10**9):
                best = node
                best_span = span
    if best is None:
        return set()
    found: set[object] = set()
    for arg in list(best.args) + [kw.value for kw in best.keywords]:
        if isinstance(arg, ast.Constant):
            found.add(arg.value)
    return found


def _sdk_inventory(site: ImpactSite, pack: ContextPack) -> tuple[list[str], list[str]]:
    """``(allowlist, trimmed prompt inventory)`` for the installed target SDK.

    Empty allowlist when the package is unavailable (gate off, no prompt section).
    """
    related = [
        site.symbol,
        site.expr,
        site.old_signature,
        site.new_signature,
        site.change,
        *[str(item.get("symbol") or "") for item in pack.candidates],
    ]
    try:
        allowlist = build_allowlist(site.dependency)
        inventory = build_inventory(
            site.dependency,
            related=related,
            file_imports=pack.imports,
            allowlist=allowlist,
        )
        return allowlist, inventory
    except Exception:  # noqa: BLE001 — empty lists keep prior behaviour
        return [], []


def _reject_leftover_removed_symbol(
    site: ImpactSite, patched: str, span: tuple[int, int]
) -> None:
    """Fail when the rewritten span still names the removed attribute (Load or Store).

    Monkeypatch assignment targets (``ast.Store``) are included: leaving
    ``pkg.Removed.method = ...`` while reporting the site fixed is rejected.
    """
    if site.kind not in {"removed", "renamed"}:
        return
    want = (site.expr or "").strip()
    if "." not in want:
        return
    try:
        tree = ast.parse(patched)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        line = getattr(node, "lineno", 0) or 0
        if not (span[0] <= line <= span[1]):
            continue
        try:
            text = ast.unparse(node)
        except Exception:  # noqa: BLE001, S112 — unparse edge cases skip this node
            continue
        if text == want:
            raise PatchError(
                f"rewrite still uses removed name {want} on the patched line; "
                "replace the assignment or alias target (instance-path candidates "
                "need a module-level instance to patch through), or the site needs a human"
            )


def _exception_path_like(name: str) -> bool:
    """True when a dotted name looks like an exception type path."""
    parts = [part for part in (name or "").split(".") if part]
    if not parts:
        return False
    leaf = parts[-1]
    if not leaf[:1].isupper():
        return False
    if leaf.endswith(("Error", "Exception")):
        return True
    return any(
        part in {"error", "errors", "exceptions", "_exceptions"} for part in parts[:-1]
    )


def _removed_exception_candidate(pack: ContextPack) -> str:
    """Replacement listed by impact for a removed exception, if any."""
    site = pack.site
    if site.kind not in {"removed", "renamed", "moved"}:
        return ""
    symbol = (site.symbol or "").strip()
    if symbol and not _exception_path_like(symbol):
        return ""
    named = (site.new_signature or "").strip()
    if named and _exception_path_like(named):
        return named
    for item in pack.candidates:
        cand = str(item.get("symbol") or "").strip()
        if cand and _exception_path_like(cand):
            return cand
    return ""


def _reject_dropped_exception_candidate(pack: ContextPack, patched: str) -> None:
    """Reject bare Exception / dropped names when impact listed an exception replacement.

    When there is no candidate, existing behaviour is unchanged.
    A use of the replacement counts when the new leaf appears as a ``Name`` or as
    the last attribute of an ``ast.Attribute`` chain anywhere in the patched file.
    """
    candidate = _removed_exception_candidate(pack)
    if not candidate:
        return
    old_leaf = (pack.site.symbol or pack.site.expr or "").rsplit(".", 1)[-1]
    new_leaf = candidate.rsplit(".", 1)[-1]
    if not old_leaf or not new_leaf:
        return
    try:
        tree = ast.parse(patched)
    except SyntaxError:
        return
    names = _name_and_attr_leaves(tree)
    if new_leaf in names:
        return
    except_leaves: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler) or node.type is None:
            continue
        except_leaves |= _except_type_leaves(node.type)
    bare = bool(except_leaves & {"Exception", "BaseException"})
    if bare and old_leaf not in except_leaves:
        raise PatchError(
            f"rewrite replaced removed exception {old_leaf} with bare Exception; "
            f"use {candidate} instead"
        )
    if old_leaf not in names and new_leaf not in names:
        raise PatchError(
            f"rewrite dropped removed exception {old_leaf} without using "
            f"replacement {candidate}"
        )


def _name_and_attr_leaves(tree: ast.AST) -> set[str]:
    """Simple names and trailing attribute segments under Load/Store contexts."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Load, ast.Store)):
            found.add(node.id)
        elif isinstance(node, ast.Attribute) and isinstance(
            getattr(node, "ctx", None), (ast.Load, ast.Store)
        ):
            found.add(node.attr)
    return found


def _except_type_leaves(node: ast.AST) -> set[str]:
    """Simple names referenced by an ``except`` type expression."""
    found: set[str] = set()
    if isinstance(node, ast.Name):
        found.add(node.id)
    elif isinstance(node, ast.Attribute):
        found.add(node.attr)
    elif isinstance(node, ast.Tuple):
        for elt in node.elts:
            found |= _except_type_leaves(elt)
    return found


def _reject_missing_await(
    pack: ContextPack, patched: str, span: tuple[int, int]
) -> None:
    """Fail when an async candidate is called without await inside ``async def``.

    Sync callers are not required to insert ``await``. Calls wrapped in
    ``asyncio.run`` / ``create_task`` / ``ensure_future`` count as handled.
    """
    async_symbols = {
        str(item.get("symbol") or "").strip()
        for item in pack.candidates
        if item.get("async") or _signature_is_async(str(item.get("signature") or ""))
    }
    async_symbols = {name for name in async_symbols if name}
    if not async_symbols:
        return
    try:
        tree = ast.parse(patched)
    except SyntaxError:
        return
    if _async_enclosing(tree, span) is None:
        return
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        line = getattr(node, "lineno", 0) or 0
        if not (span[0] <= line <= span[1]):
            continue
        try:
            callee = ast.unparse(node.func)
        except Exception:  # noqa: BLE001, S112
            continue
        if not _matches_async_candidate(callee, async_symbols):
            continue
        if _call_is_awaited(node, parents):
            continue
        raise PatchError(
            f"missing await: {callee} is a coroutine function candidate; "
            "call it with await inside this async def"
        )


def _signature_is_async(signature: str) -> bool:
    return signature.lstrip().startswith("async ")


def _norm_candidate_path(text: str) -> str:
    """Drop constructor argument lists so ``Pulse()`` and ``Pulse(x)`` match."""
    return re.sub(r"\([^)]*\)", "()", text)


def _matches_async_candidate(callee: str, async_symbols: set[str]) -> bool:
    norm = _norm_candidate_path(callee)
    for name in async_symbols:
        if norm == _norm_candidate_path(name) or callee == name:
            return True
        leaf = name.rsplit(".", 1)[-1]
        if (callee == leaf or callee.endswith("." + leaf)) and leaf:
            # Same method leaf and at least one shared non-leaf path token.
            tokens = {
                part for part in re.split(r"[.()]+\s*", name) if part and part != leaf
            }
            if any(token in callee for token in tokens):
                return True
    return False


def _async_enclosing(
    tree: ast.AST, span: tuple[int, int]
) -> ast.AsyncFunctionDef | None:
    found: ast.AsyncFunctionDef | None = None
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        start = node.lineno
        end = node.end_lineno or start
        if (
            start <= span[0]
            and span[1] <= end
            and (found is None or node.lineno >= found.lineno)
        ):
            found = node
    return found


def _call_is_awaited(call: ast.Call, parents: dict[ast.AST, ast.AST]) -> bool:
    cur: ast.AST | None = call
    while cur is not None:
        parent = parents.get(cur)
        if parent is None:
            return False
        if isinstance(parent, ast.Await):
            return True
        if (
            isinstance(parent, ast.Call)
            and _asyncio_helper(parent)
            and cur in list(parent.args)
        ):
            return True
        if isinstance(
            parent,
            (ast.Expr, ast.Return, ast.Assign, ast.AnnAssign, ast.FormattedValue),
        ):
            cur = parent
            continue
        if isinstance(parent, ast.keyword) and parent.value is cur:
            cur = parent
            continue
        if isinstance(parent, (ast.Starred, ast.Tuple, ast.List)):
            cur = parent
            continue
        return False
    return False


def _asyncio_helper(call: ast.Call) -> bool:
    try:
        name = ast.unparse(call.func)
    except Exception:  # noqa: BLE001
        return False
    leaf = name.rsplit(".", 1)[-1]
    return leaf in {"run", "create_task", "ensure_future", "wait_for"}


def _reject_unknown_sdk_imports(pack: ContextPack, patched: str) -> None:
    """Raise ``PatchError`` (imports stage) when the rewrite imports unknown SDK names.

    No-op when ``sdk_allowlist`` is empty (package not installed / unavailable).
    """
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


def _reject_unknown_new_surface(
    pack: ContextPack, patched: str, span: tuple[int, int], config: ApplyConfig
) -> None:
    findings = surface_findings(
        pack.full_source,
        patched,
        span,
        dependency=pack.site.dependency,
        from_version=pack.site.from_version,
        to_version=pack.site.to_version,
        fixtures=config.fixtures,
        allow_network=config.allow_network,
        symbol=pack.site.symbol,
        inventory=pack.sdk_inventory,
        names_only=bool(config.recheck_impact),
    )
    if not findings:
        return
    raise PatchError(format_surface_feedback(findings))


def _reject_ungrounded_sdk_names(
    pack: ContextPack, patched: str, span: tuple[int, int]
) -> None:
    """Reject removal rewrites that *call* SDK names outside candidates / old code.

    Exception path renames (Attribute uses, not calls) are left to the other
    gates. When impact listed no grounded candidate, inventing a new SDK call
    keeps the site needs-human.
    """
    site = pack.site
    if site.kind not in {"removed", "renamed"}:
        return
    dep = (site.dependency or "").strip()
    if not dep:
        return
    allowed = _grounded_sdk_names(pack)
    used = _sdk_call_leaves_in_span(patched, dep, span)
    bad = sorted(name for name in used if name not in allowed)
    if not bad:
        return
    if pack.candidates:
        raise PatchError(
            "rewrite calls SDK name "
            f"{bad[0]} not listed in candidates or the old code; "
            "use a grounded candidate or leave the site for a human"
        )
    raise PatchError(
        "no known replacement for this removed API; "
        f"rewrite invents SDK name {bad[0]} — mark needs-human rather than guess"
    )


def _grounded_sdk_names(pack: ContextPack) -> set[str]:
    """Leaves allowed from candidates plus names already in the old site source."""
    allowed: set[str] = set()
    for item in pack.candidates:
        symbol = str(item.get("symbol") or "")
        allowed |= _path_leaves(symbol)
    for blob in (
        pack.function_source,
        pack.full_source,
        pack.site.symbol,
        pack.site.expr,
        pack.site.new_signature or "",
        "\n".join(pack.imports),
    ):
        allowed |= _python_identifier_leaves(blob or "")
    allowed |= _public_export_leaves(pack)
    return {name for name in allowed if name}


def _public_export_leaves(pack: ContextPack) -> set[str]:
    top = package_root(pack.site.dependency)
    if not top:
        return set()
    found: set[str] = set()
    for raw in pack.sdk_allowlist or ():
        parts = [
            part.split("(", 1)[0]
            for part in str(raw).replace("()", ".").split(".")
            if part
        ]
        if len(parts) < 2 or parts[0] != top:
            continue
        if len(parts) == 2:
            found.add(parts[1])
        elif len(parts) == 3:
            found.add(parts[1])
            found.add(parts[2])
    return {name for name in found if name and name.isidentifier()}


def _path_leaves(symbol: str) -> set[str]:
    found: set[str] = set()
    for part in (symbol or "").replace("()", ".").split("."):
        base = part.split("(", 1)[0].strip()
        if base and base.isidentifier():
            found.add(base)
    return found


def _python_identifier_leaves(text: str) -> set[str]:
    return {
        match.group(0)
        for match in re.finditer(r"\b[A-Za-z_][A-Za-z0-9_]*\b", text or "")
    }


def _sdk_call_leaves_in_span(
    patched: str, dependency: str, span: tuple[int, int]
) -> set[str]:
    """Final attribute of each Call whose callee is rooted at the dependency."""
    try:
        tree = ast.parse(patched)
    except SyntaxError:
        return set()
    roots = {dependency, dependency.split(".", 1)[0]}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                if (alias.name or "").split(".", 1)[0] == dependency.split(".", 1)[0]:
                    roots.add(alias.asname or alias.name.split(".", 1)[0])
        elif (node.module or "").split(".", 1)[0] == dependency.split(".", 1)[0]:
            for alias in node.names:
                roots.add(alias.asname or alias.name)
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        line = getattr(node, "lineno", 0) or 0
        if not (span[0] <= line <= span[1]):
            continue
        func = node.func
        if _attribute_root(func) not in roots:
            continue
        if isinstance(func, ast.Attribute):
            found.add(func.attr)
        elif isinstance(func, ast.Name):
            found.add(func.id)
    return found


def _attribute_root(node: ast.AST) -> str:
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    if isinstance(cur, ast.Call):
        return _attribute_root(cur.func)
    if isinstance(cur, ast.Name):
        return cur.id
    return ""


def _budget_exhausted_error(previous: str) -> str:
    """Keep a prior gate/recheck reason when the site token budget is spent."""
    budget = "token budget exhausted for this site"
    prior = (previous or "").strip()
    if not prior:
        return budget
    if budget in prior:
        return prior
    # Imports-stage (and other) findings must survive into needs-human, not be overwritten.
    return f"{prior}\n{budget}"


def _new_signatures(
    config: ApplyConfig, site: ImpactSite, symbols: list[str]
) -> dict[str, str]:
    """Signatures of ``symbols`` in the new release's own code, when it defines them."""
    if not config.recheck_impact or not any(symbols):
        return {}
    try:
        wheel = new_release_wheel(
            site.dependency,
            site.to_version,
            fixtures=config.fixtures,
            allow_network=config.allow_network,
        )
        return signatures_for(wheel, [symbol for symbol in symbols if symbol])
    except Exception:  # noqa: BLE001 — extra context only; never blocks a fix
        return {}


_MAX_REQUIRES = 2
# A recheck finding from ``typecheck.argument_breaks``: ``path:line expr: kw= passes ...``.
_MISMATCH = re.compile(
    r"^(?P<path>\S+?):\d+ .*?: (?P<kw>\w+)= passes .*? but (?P<owner>[\w.]+) in "
)
#: A dict-key finding (see ``dictkeys.render``); it shares the shape above.
_KEYED = re.compile(r"= passes a dict with keys .*? reads keys: required ")


def _type_mismatches(findings: list[str]) -> set[tuple[str, str, str]]:
    """``(path, keyword, callable)`` of each argument-type finding (lines move between attempts)."""
    out: set[tuple[str, str, str]] = set()
    for text in findings:
        match = _MISMATCH.match(text or "")
        if match:
            out.add((match["path"], match["kw"], match["owner"]))
    return out


def _required_parameters(
    config: ApplyConfig, site: ImpactSite, symbols: list[str]
) -> list[str]:
    """For new-release callables: required parameters with their annotated types
    (TypedDict structure expanded) and the other names they accept.

    Distinct texts only (an async twin or re-export reads the same), at most
    ``_MAX_REQUIRES``."""
    symbols = [symbol for symbol in symbols if symbol]
    if not config.recheck_impact or not symbols:
        return []
    try:
        wheel = new_release_wheel(
            site.dependency,
            site.to_version,
            fixtures=config.fixtures,
            allow_network=config.allow_network,
        )
        if wheel is None:
            return []
        modules = _modules(str(wheel))
        out: list[str] = []
        seen: set[str] = set()
        for symbol in symbols:
            brief = parameter_brief(modules, symbol)
            body = brief.split(" requires: ", 1)[-1]
            if not brief or body in seen:
                continue
            seen.add(body)
            out.append(brief)
            if len(out) >= _MAX_REQUIRES:
                break
        return out
    except Exception:  # noqa: BLE001 — extra context only; never blocks a fix
        return []


def _repo_helpers(
    config: ApplyConfig,
    site: ImpactSite,
    span: tuple[int, int] | None,
    symbols: list[str],
) -> list[dict]:
    """Repo functions that already return a structured type the new callable requires."""
    symbols = [symbol for symbol in symbols if symbol]
    if not config.recheck_impact or not symbols:
        return []
    try:
        wheel = new_release_wheel(
            site.dependency,
            site.to_version,
            fixtures=config.fixtures,
            allow_network=config.allow_network,
        )
        if wheel is None:
            return []
        modules = _modules(str(wheel))
        requirements: list[dict] = []
        method = ""
        for symbol in symbols:
            found = structured_requirements(modules, symbol)
            if not found:
                continue
            method = method or symbol.rsplit(".", 1)[-1]
            for req in found:
                same = next(
                    (r for r in requirements if r["param"] == req["param"]), None
                )
                if same is None:
                    requirements.append(dict(req))
                else:
                    same["names"] = sorted(set(same["names"]) | set(req["names"]))
        exclude = (site.path, span[0], span[1]) if span and span[0] else None
        return repo_producers(Path(config.root), requirements, method, exclude)
    except Exception:  # noqa: BLE001 — extra context only; never blocks a fix
        return []


def _constant_values(config: ApplyConfig, site: ImpactSite) -> dict[str, str]:
    """The literal a flagged constant held in the old release, and in the new one if it changed.

    A removed constant otherwise reaches the prompt as a bare name; its old
    value is what a faithful inline replacement has to reproduce."""
    if not config.recheck_impact or not site.symbol or not site.from_version:
        return {}
    try:
        old_wheel = new_release_wheel(
            site.dependency,
            site.from_version,
            fixtures=config.fixtures,
            allow_network=config.allow_network,
        )
        old = (
            literal_value(_modules(str(old_wheel)), site.symbol)
            if old_wheel is not None
            else ""
        )
        if not old:
            return {}
        new_wheel = new_release_wheel(
            site.dependency,
            site.to_version,
            fixtures=config.fixtures,
            allow_network=config.allow_network,
        )
        new = (
            literal_value(_modules(str(new_wheel)), site.symbol)
            if new_wheel is not None
            else ""
        )
    except Exception:  # noqa: BLE001 — extra context only; never blocks a fix
        return {}
    if new == old:
        return {}
    out = {"old_value": f"{site.symbol} = {old}"}
    if new:
        out["new_value"] = f"{site.symbol} = {new}"
    return out


def _run_tests(
    config: ApplyConfig, site: ImpactSite, patched: str
) -> tuple[bool, str, LineRecord | None]:
    if not config.test_cmd:
        return True, "", None
    with tempfile.TemporaryDirectory(
        prefix="conduit-apply-", dir=str(scratch_temp_parent(config.root))
    ) as tmp:
        scratch = Path(tmp) / "tree"
        shutil.copytree(
            config.root, scratch, ignore=shutil.ignore_patterns(*_SCRATCH_IGNORE)
        )
        target = scratch / site.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(patched, encoding="utf-8")
        env = dict(os.environ)
        with recording(scratch, [site.path], env) as record:
            proc = subprocess.run(
                config.test_cmd,
                shell=True,
                cwd=scratch,
                capture_output=True,
                text=True,
                check=False,
                env=env,
            )
        output = (proc.stdout or "") + (proc.stderr or "")
        record.tests_ran = tests_ran({}, output)
        if proc.returncode == 0:
            return True, "", record
        return False, output.strip() or f"test command exited {proc.returncode}", None


def _write_file(root: Path, rel: str, content: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")

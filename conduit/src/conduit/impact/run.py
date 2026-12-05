"""Compare a pinned outside-service client with a newer released surface."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from conduit.deps.manifests import read_installed, read_text_lenient
from conduit.feeds.versions import is_newer, parse_version
from conduit.impact.api import diff_wheels, public_identifiers
from conduit.impact.intersect import intersect
from conduit.impact.model import ApiChange, Impact, SiteHit
from conduit.impact.notes import changes_from_notes
from conduit.impact.openapi_rest import (
    PUBLIC_SPEC_URLS,
    diff_openapi,
    split_http_target,
)
from conduit.impact.openapi_sources import resolve_spec_pair
from conduit.impact.service_model import diff_service_models
from conduit.impact.shipped_specs import diff_shipped_specs
from conduit.impact.versions import (
    lowest_on_pypi,
    pypi_latest,
    resolve_client_version,
    unbounded_lower_spec,
    wheel_backed_version,
)
from conduit.impact.webhook_schema import diff_webhook_schemas
from conduit.outside_in.model import Chain, ServiceMap
from conduit.outside_in.specs import evidence_spec, normalize_dist

if TYPE_CHECKING:
    from conduit.feeds.model import FeedHit


#: Cache of resolved wheel/surface diffs for one apply run.
#: Key: ``(dependency, from_version, to_version, fixtures dir)``.
_RELEASE_DIFF_CACHE: dict[tuple[str, str, str, str], ReleaseDiff] = {}


def clear_release_diff_cache() -> None:
    """Drop cached release diffs (call at the start of each apply run)."""
    _RELEASE_DIFF_CACHE.clear()


def release_diff_cache_key(
    dependency: str,
    from_version: str,
    to_version: str,
    fixtures: Path | None,
) -> tuple[str, str, str, str]:
    fix = ""
    if fixtures is not None:
        try:
            fix = str(fixtures.resolve())
        except OSError:
            fix = str(fixtures)
    return ((dependency or "").lower(), from_version or "", to_version or "", fix)


@dataclass
class ReleaseDiff:
    """Cacheable surface comparison for one dependency version pair."""

    package: str
    from_version: str
    to_version: str
    changes: _ChangeList
    compared: bool
    note: str


def service_pins(root: Path, *, only: set[str] | None = None) -> dict[str, str]:
    """Pinned versions of outside-service clients only.

    Ordinary libraries in the same requirements file are ignored.
    ``only`` limits classification to packages the map already reached.
    """
    installed = read_installed(root)
    allowed = {normalize_dist(name) for name in only} if only is not None else None
    pins: dict[str, str] = {}
    for name, version in installed.items():
        norm = normalize_dist(name)
        if allowed is not None and norm not in allowed:
            continue
        spec = evidence_spec(name, version, root=root)
        if spec is None or spec.transport or spec.family:
            continue
        pins[normalize_dist(spec.package or name)] = version
    return pins


NO_PIN_NOTE = (
    "not compared: no version could be determined "
    "(no exact pin, lockfile entry, installed distribution, or resolvable requirement)"
)


def collect_impacts(
    root: Path,
    service_map: ServiceMap,
    *,
    fixtures: Path | None = None,
    dep: str | None = None,
    to_version: str | None = None,
    from_version: str | None = None,
    hits: list[FeedHit] | None = None,
    allow_network: bool = False,
    only_paths: set[str] | frozenset[str] | None = None,
    use_diff_cache: bool = False,
) -> tuple[list[Impact], set[str], list[str]]:
    """Return ``(impacts, diffed_packages, notes)``.

    ``diffed_packages`` is every client whose two surfaces were actually
    compared, including a diff that hit no call sites. Watch uses that to
    avoid a bare "new version" notice when the lines did not change.

    ``notes`` is set when the repo pin (or ``--from``) was not compared.
    That is not the same as a diff that hit no call sites.

    ``only_paths`` limits chain matching to those relative paths (file-scoped
    recheck). ``use_diff_cache`` reuses a prepared release diff across rechecks
    in one apply run when ``dep`` / from / to are fixed.
    """
    index = _load_index(fixtures)
    explicit = bool(dep)
    targets = _targets(service_map, dep, root=root)
    names = {package for package, _service in targets}
    if dep:
        names.add(dep)
    pins = service_pins(root, only=names)
    impacts: list[Impact] = []
    diffed: set[str] = set()
    notes: list[str] = []
    for package, service_id in targets:
        entry = index.get(package.lower()) or index.get(service_id.lower()) or {}
        if not _should_run(
            package,
            entry,
            hits or [],
            explicit=explicit,
            webhook=_has_webhook(service_map, service_id, package),
            allow_network=allow_network,
        ):
            continue
        resolved_from, resolved_to, version_note = _versions(
            root,
            package,
            pins,
            entry,
            hits or [],
            to_version if explicit else None,
            from_version if explicit else None,
            explicit=explicit,
            allow_network=allow_network,
        )
        if version_note and version_note not in notes:
            notes.append(version_note)
        prepared = prepare_release_diff(
            package,
            service_id,
            entry,
            fixtures,
            from_version=resolved_from,
            to_version=resolved_to,
            service_map=service_map,
            allow_network=allow_network,
            skip_versioned=bool(version_note),
            explicit=explicit,
            use_cache=use_diff_cache
            and explicit
            and bool(resolved_from and resolved_to),
        )
        for line in (prepared.note or "").splitlines():
            if line and line not in notes:
                notes.append(line)
        if prepared.compared:
            diffed.add(package.lower())
        impacts.extend(
            scan_impacts(
                prepared,
                service_map,
                entry=entry,
                only_paths=only_paths,
            )
        )
    return impacts, diffed, notes


def prepare_release_diff(
    package: str,
    service_id: str,
    entry: dict,
    fixtures: Path | None,
    *,
    from_version: str,
    to_version: str,
    service_map: ServiceMap,
    allow_network: bool,
    skip_versioned: bool,
    explicit: bool,
    use_cache: bool = False,
) -> ReleaseDiff:
    """Resolve wheels / surfaces and diff them once (optionally cached)."""
    key = release_diff_cache_key(package, from_version, to_version, fixtures)
    if use_cache and key in _RELEASE_DIFF_CACHE:
        return _RELEASE_DIFF_CACHE[key]
    changes, compared, note = _changes_for(
        package,
        service_id,
        entry,
        fixtures,
        from_version=from_version,
        to_version=to_version,
        service_map=service_map,
        allow_network=allow_network,
        skip_versioned=skip_versioned,
        explicit=explicit,
    )
    prepared = ReleaseDiff(
        package=package,
        from_version=from_version,
        to_version=to_version,
        changes=changes,
        compared=compared,
        note=note,
    )
    if use_cache and from_version and to_version:
        _RELEASE_DIFF_CACHE[key] = prepared
    return prepared


def scan_impacts(
    prepared: ReleaseDiff,
    service_map: ServiceMap,
    *,
    entry: dict | None = None,
    only_paths: set[str] | frozenset[str] | None = None,
) -> list[Impact]:
    """Match a prepared release diff against call chains (optionally one file)."""
    changes = prepared.changes
    package = prepared.package
    resolved_from = prepared.from_version
    resolved_to = prepared.to_version
    chains = _chains_for_scan(service_map, only_paths)
    import_chains = _import_chains_for_scan(service_map, only_paths)
    impacts: list[Impact] = []
    version_changes = [
        item for item in changes if item.source != "webhook" and not _is_rest(item)
    ]
    webhook_changes = [item for item in changes if item.source == "webhook"]
    rest_changes = [item for item in changes if _is_rest(item)]
    if not resolved_to or resolved_to == resolved_from:
        version_changes = []
    if version_changes and resolved_to and resolved_to != resolved_from:
        impacts.extend(
            _with_candidates(
                intersect(
                    version_changes,
                    (*chains, *import_chains),
                    dependency=package,
                    from_version=resolved_from,
                    to_version=resolved_to,
                    return_classes=getattr(changes, "return_classes", None),
                    surviving=getattr(changes, "surviving", None),
                    methods=getattr(changes, "methods", None),
                ),
                getattr(changes, "added_signatures", None) or {},
                added_params=getattr(changes, "added_params", None) or {},
                before_params=getattr(changes, "before_params", None) or {},
                stub_hints=getattr(changes, "stub_hints", None) or {},
                old_return_kinds=getattr(changes, "old_return_kinds", None) or {},
                new_return_kinds=getattr(changes, "new_return_kinds", None) or {},
                return_attrs=getattr(changes, "return_attrs", None) or {},
                surviving=getattr(changes, "surviving", None),
                gone_modules=getattr(changes, "gone_modules", None),
            )
        )
    if rest_changes:
        impacts.extend(
            intersect(
                rest_changes,
                chains,
                dependency=package,
                from_version=resolved_from,
                to_version=resolved_to or "latest",
            )
        )
    if resolved_from and resolved_to and resolved_to != resolved_from:
        impacts.extend(
            _version_gate_impacts(
                chains,
                package=package,
                from_version=resolved_from,
                to_version=resolved_to,
            )
        )
    if webhook_changes:
        hook_from, hook_to = _webhook_versions(entry or {})
        impacts.extend(
            intersect(
                webhook_changes,
                chains,
                dependency=package,
                from_version=hook_from,
                to_version=hook_to,
            )
        )
    return impacts


def _norm_path(path: str) -> str:
    return path.replace("\\", "/")


def _chains_for_scan(
    service_map: ServiceMap,
    only_paths: set[str] | frozenset[str] | None,
) -> tuple[Chain, ...] | list[Chain]:
    if not only_paths:
        return service_map.chains
    wanted = {_norm_path(path) for path in only_paths}
    return tuple(
        chain for chain in service_map.chains if _norm_path(chain.call_rel) in wanted
    )


def _import_chains_for_scan(
    service_map: ServiceMap,
    only_paths: set[str] | frozenset[str] | None,
) -> list[Chain]:
    chains = _import_chains(service_map)
    if not only_paths:
        return chains
    wanted = {_norm_path(path) for path in only_paths}
    return [chain for chain in chains if _norm_path(chain.call_rel) in wanted]


def _import_chains(service_map: ServiceMap) -> list[Chain]:
    """Import lines as sites, so a removed name or submodule flags its import.

    ``from pkg import Name`` (``_alias``) and ``import pkg.sub`` / ``import pkg.sub as x``
    (``_import``) both become sites. A bare top-level ``import pkg`` is included
    only when the entry symbol is that package; submodule removals match the
    dotted symbol recorded for ``import pkg.sub``.
    """
    return [
        Chain(
            service=entry.service,
            package=entry.package,
            call_rel=entry.rel,
            call_lineno=entry.lineno,
            call_symbol="<module>",
            call_expr=(
                f"import {entry.symbol}"
                if entry.kind.endswith("_import") and entry.symbol
                else f"import {(entry.detail or entry.symbol).split(' = ', 1)[0]}"
            ),
            hops=(),
            sdk_method=entry.symbol,
            kind=entry.kind,
            params=(),
            site_keywords=(),
            response_fields=(),
            confidence=entry.confidence,
            via_wrapper=False,
        )
        for entry in service_map.entries
        if entry.kind.endswith(("_alias", "_import"))
    ]


def _targets(
    service_map: ServiceMap,
    dep: str | None,
    *,
    root: Path | None = None,
) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    wanted = (dep or "").strip().lower()
    wanted_spec = evidence_spec(wanted, root=root) if wanted else None
    for chain in service_map.chains:
        package = chain.package or chain.service
        if not package or package.lower() in seen:
            continue
        if wanted and wanted not in {package.lower(), chain.service.lower()}:  # noqa: SIM102
            if wanted_spec is None or wanted_spec.package.lower() != package.lower():
                continue
        seen.add(package.lower())
        found.append((package, chain.service))
    if wanted and not found:
        # Evidence is a hint. An explicit --dep still runs even when the
        # wheel shows no I/O — call sites come from the focused service map.
        if wanted_spec is not None and not wanted_spec.family:
            found.append((wanted_spec.package, wanted_spec.service_id))
        else:
            token = (dep or "").strip()
            found.append((token, token))
    return found


def _should_run(
    package: str,
    entry: dict,
    hits: list[FeedHit],
    *,
    explicit: bool,
    webhook: bool = False,
    allow_network: bool = False,
) -> bool:
    if explicit:
        return True
    for hit in hits:
        if (
            hit.package.lower() == package.lower()
            and hit.change == "version"
            and hit.to_version
        ):
            return True
    if entry.get("webhook"):
        return True
    # A live watch has no recorded webhook schema. Still run so the miss is reported.
    return bool(allow_network and webhook and not entry)


def _versions(
    root: Path,
    package: str,
    pins: dict[str, str],
    entry: dict,
    hits: list[FeedHit],
    to_override: str | None,
    from_override: str | None,
    *,
    explicit: bool,
    allow_network: bool,
) -> tuple[str, str, str]:
    """Resolve versions. Never invent a from-version from the fixture index."""
    note = ""
    chosen = (from_override or "").strip()
    if not chosen:
        chosen, reason = resolve_client_version(
            root, package, allow_network=allow_network
        )
        if not chosen:
            pinned = pins.get(package.lower(), "")
            if pinned and _exact_looking(pinned):
                chosen = pinned
            else:
                note = reason or NO_PIN_NOTE
    if to_override:
        resolved_to = to_override
    else:
        hit_to = ""
        for hit in hits:
            if hit.package.lower() != package.lower() or hit.change != "version":
                continue
            if hit.to_version and (
                _newer(hit.to_version, chosen) or _same_version(hit.to_version, chosen)
            ):
                hit_to = hit.to_version
        resolved_to = hit_to or str(entry.get("to") or "")
        if not resolved_to and explicit and allow_network and chosen:
            try:
                resolved_to = pypi_latest(package)
            except Exception:  # noqa: BLE001
                resolved_to = ""
            if not resolved_to:
                note = (
                    note
                    or f"not compared: could not read the latest {package} version from PyPI"
                )
        if allow_network and resolved_to:
            try:
                backed = wheel_backed_version(package, resolved_to)
            except Exception:  # noqa: BLE001
                backed = ""
            if backed and not _same_version(backed, resolved_to):
                resolved_to = backed
        elif not allow_network:
            recorded_wheels = (
                entry.get("wheels") if isinstance(entry.get("wheels"), dict) else {}
            )
            recorded_to = str(entry.get("to") or "")
            if resolved_to not in recorded_wheels and recorded_to in recorded_wheels:
                resolved_to = recorded_to
    if (
        allow_network
        and not from_override
        and chosen
        and resolved_to
        and _same_version(chosen, resolved_to)
    ):
        # An open lower bound resolves to the newest release, which is also
        # the version being watched. Compare from the oldest release the
        # requirement allows so the two published surfaces can differ.
        floor_spec = unbounded_lower_spec(root, package)
        if floor_spec:
            try:
                floor = lowest_on_pypi(package, floor_spec)
            except Exception:  # noqa: BLE001
                floor = ""
            if floor and not _same_version(floor, chosen):
                chosen = floor
    webhook_only = bool(entry.get("webhook")) and not _needs_library_version(entry)
    if chosen and note == NO_PIN_NOTE:
        note = ""
    if (
        not chosen
        and webhook_only
        or not chosen
        and not (explicit or _needs_library_version(entry))
    ):
        note = ""
    elif not chosen:
        note = note or NO_PIN_NOTE
    return chosen, resolved_to, note


def _same_version(left: str, right: str) -> bool:
    from packaging.version import InvalidVersion, Version

    try:
        return Version(left) == Version(right)
    except InvalidVersion:
        return (left or "") == (right or "")


def _exact_looking(value: str) -> bool:
    token = (value or "").strip()
    return bool(token) and not any(
        op in token for op in (">", "<", "!", "~", "^", ",", "*")
    )


def _needs_library_version(entry: dict) -> bool:
    return bool(
        entry.get("wheels") or entry.get("service_model") or entry.get("changelog")
    )


def _newer(latest: str, current: str) -> bool:
    parsed = parse_version(latest)
    if parsed is None or not current:
        return bool(latest) and latest != current
    return is_newer(parsed, current)


def _webhook_versions(entry: dict) -> tuple[str, str]:
    block = entry.get("webhook") if isinstance(entry.get("webhook"), dict) else {}
    return str(block.get("from_version") or ""), str(block.get("to_version") or "")


def _changes_for(
    package: str,
    service_id: str,
    entry: dict,
    fixtures: Path | None,
    *,
    from_version: str,
    to_version: str,
    service_map: ServiceMap,
    allow_network: bool,
    skip_versioned: bool,
    explicit: bool,
) -> tuple[list[ApiChange], bool, str]:
    changes = _ChangeList()
    compared = False
    note = ""
    wheel_compared = False
    if fixtures is None and not allow_network:
        if (
            explicit
            and not skip_versioned
            and not _has_webhook(service_map, service_id, package)
        ):
            note = _missing_surface_note(from_version, to_version)
        return changes, compared, note
    recorded_from = str(entry.get("from") or "")
    wheels = entry.get("wheels") if isinstance(entry.get("wheels"), dict) else {}
    old_wheel: Path | None = None
    new_wheel: Path | None = None
    if (
        not skip_versioned
        and from_version
        and to_version
        and from_version != to_version
    ):
        if wheels or allow_network:
            old_wheel = _artifact(fixtures, wheels.get(from_version))
            new_wheel = _artifact(fixtures, wheels.get(to_version))
            if old_wheel is None and allow_network:
                old_wheel = _download_wheel(package, from_version)
            if new_wheel is None and allow_network:
                new_wheel = _download_wheel(package, to_version)
            # Metapackage shims (re-export only) compare their Requires-Dist
            # implementation wheel; diffing two empty shims hides real removals.
            old_wheel = _implementation_wheel(
                old_wheel, fixtures=fixtures, allow_network=allow_network
            )
            new_wheel = _implementation_wheel(
                new_wheel, fixtures=fixtures, allow_network=allow_network
            )
            if old_wheel is not None and new_wheel is not None:
                wheel_diff = diff_wheels(old_wheel, new_wheel)
                changes.extend(wheel_diff)
                changes.return_classes = getattr(wheel_diff, "return_classes", {}) or {}
                changes.methods = getattr(wheel_diff, "methods", {}) or {}
                changes.surviving = getattr(wheel_diff, "surviving", set()) or set()
                changes.added_signatures = (
                    getattr(wheel_diff, "added_signatures", {}) or {}
                )
                changes.added_params = getattr(wheel_diff, "added_params", {}) or {}
                changes.before_params = getattr(wheel_diff, "before_params", {}) or {}
                changes.stub_hints = getattr(wheel_diff, "stub_hints", {}) or {}
                changes.old_return_kinds = (
                    getattr(wheel_diff, "old_return_kinds", {}) or {}
                )
                changes.new_return_kinds = (
                    getattr(wheel_diff, "new_return_kinds", {}) or {}
                )
                changes.return_attrs = getattr(wheel_diff, "return_attrs", {}) or {}
                changes.gone_modules = (
                    getattr(wheel_diff, "gone_modules", set()) or set()
                )
                compared = True
                wheel_compared = True
                spec_changes, spec_compared, spec_note = diff_shipped_specs(
                    old_wheel,
                    new_wheel,
                    package=package,
                    chains=service_map.chains,
                    allow_network=allow_network,
                    search_dirs=[fixtures] if fixtures is not None else [],
                )
                changes.extend(spec_changes)
                if spec_compared:
                    compared = True
                if spec_note:
                    note = f"{note}\n{spec_note}" if note else spec_note
            elif wheels:
                note = _missing_surface_note(
                    from_version, to_version, old_missing=old_wheel is None
                )
            elif allow_network:
                note = _unfetched_wheel_note(
                    package,
                    from_version,
                    to_version,
                    old_missing=old_wheel is None,
                    new_missing=new_wheel is None,
                )
        service_model = (
            entry.get("service_model")
            if isinstance(entry.get("service_model"), dict)
            else {}
        )
        old_model = _artifact(fixtures, service_model.get("from"))
        new_model = _artifact(fixtures, service_model.get("to"))
        if old_model is not None and new_model is not None:
            if recorded_from and from_version != recorded_from:
                note = note or _missing_surface_note(
                    from_version, to_version, old_missing=True
                )
            else:
                service = str(service_model.get("service") or "s3")
                changes.extend(
                    diff_service_models(old_model, new_model, service=service)
                )
                compared = True
        changelog = _artifact(fixtures, entry.get("changelog"))
        if changelog is not None and not note:
            version_ok = wheel_compared or (
                not wheels and (not recorded_from or from_version == recorded_from)
            )
            if version_ok:
                text = read_text_lenient(changelog) or ""
                if text:
                    noted = [
                        item
                        for item in changes_from_notes(text)
                        if item.kind not in {"endpoint_removed", "endpoint_renamed"}
                    ]
                    names = _identifiers(old_wheel, new_wheel)
                    if names:
                        from conduit.feeds.names import rename_grounded

                        noted = [
                            item
                            for item in noted
                            if item.kind not in {"renamed", "param_renamed"}
                            or rename_grounded(item.old, item.new, names)
                        ]
                    changes.extend(noted)
                    compared = True
    elif (
        not skip_versioned
        and explicit
        and (wheels or entry.get("service_model") or entry.get("changelog"))
    ):
        note = _missing_surface_note(from_version, to_version)
    if _has_webhook(service_map, service_id, package):
        hook = entry.get("webhook") if isinstance(entry.get("webhook"), dict) else {}
        old_schema = _artifact(fixtures, hook.get("from"))
        new_schema = _artifact(fixtures, hook.get("to"))
        if old_schema is not None and new_schema is not None:
            changes.extend(
                diff_webhook_schemas(old_schema, new_schema, provider=service_id)
            )
            compared = True
        elif fixtures is None and allow_network:
            hook_note = f"not compared: no versioned webhook schema for {package} could be fetched"
            note = f"{note}\n{hook_note}" if note else hook_note
    rest, rest_note, rest_compared = _rest_changes(
        package,
        service_id,
        entry,
        fixtures,
        service_map=service_map,
        allow_network=allow_network,
        from_version=from_version,
        to_version=to_version,
    )
    changes.extend(rest)
    if rest_compared:
        compared = True
    if rest_note:
        note = f"{note}\n{rest_note}" if note else rest_note
    return changes, compared, note


class _ChangeList(list):
    """Wheel diff facts the matcher needs, kept when other sources are appended."""

    return_classes: dict
    methods: dict
    surviving: set
    added_signatures: dict
    added_params: dict
    before_params: dict
    stub_hints: dict
    old_return_kinds: dict
    new_return_kinds: dict
    return_attrs: dict
    gone_modules: set

    def __init__(self) -> None:
        super().__init__()
        self.return_classes = {}
        self.methods = {}
        self.surviving = set()
        self.added_signatures = {}
        self.added_params = {}
        self.before_params = {}
        self.stub_hints = {}
        self.old_return_kinds = {}
        self.new_return_kinds = {}
        self.return_attrs = {}
        self.gone_modules = set()


def _with_candidates(
    impacts: list[Impact],
    added_signatures: dict[str, str],
    *,
    added_params: dict[str, tuple[str, ...]] | None = None,
    before_params: dict[str, tuple[str, ...]] | None = None,
    stub_hints: dict[str, tuple[str, ...]] | None = None,
    old_return_kinds: dict[str, str] | None = None,
    new_return_kinds: dict[str, str] | None = None,
    return_attrs: dict[str, tuple[str, ...]] | None = None,
    surviving: set[str] | None = None,
    gone_modules: set[str] | None = None,
) -> list[Impact]:
    """Attach newer-wheel replacement candidates to removed (and similar) impacts."""
    from dataclasses import replace

    from conduit.impact.candidates import (
        needs_replacement_candidates,
        pick_candidates,
        pick_leaf_candidates,
        under_removed_module,
    )

    before = before_params or {}
    hints = stub_hints or {}
    old_kinds = old_return_kinds or {}
    new_kinds = new_return_kinds or {}
    attrs_map = return_attrs or {}
    gone = gone_modules or set()
    sibling_destinations = tuple(
        item.new
        for item in impacts
        if item.kind in {"renamed", "moved"} and (item.new or "").strip()
    )
    out: list[Impact] = []
    for item in impacts:
        if not needs_replacement_candidates(kind=item.kind, new=item.new):
            out.append(item)
            continue
        removed = item.symbol or item.old or item.change
        # Names under a wholly removed submodule: leaf equals only (or empty).
        if under_removed_module(removed, gone):
            cands = pick_leaf_candidates(
                removed,
                added_signatures or {},
                surface=surviving,
            )
            out.append(replace(item, candidates=tuple(cands)))
            continue
        if not added_signatures:
            out.append(item)
            continue
        old_params = before.get(item.symbol) or before.get(item.old) or ()
        cands = pick_candidates(
            removed,
            added_signatures,
            added_params=added_params,
            old_params=old_params,
            hint_names=hints.get(item.symbol) or hints.get(item.old) or (),
            old_return_kind=_lookup_kind(removed, old_kinds),
            new_return_kinds=new_kinds,
            sibling_destinations=sibling_destinations,
        )
        note = _return_shape_for_candidate(
            item.symbol or item.old,
            cands,
            old_kinds=old_kinds,
            new_kinds=new_kinds,
            attrs_map=attrs_map,
        )
        if note and cands:
            top = dict(cands[0])
            top["return_shape"] = dict(note)
            cands = [top, *cands[1:]]
        out.append(
            replace(item, candidates=tuple(cands), return_shape=dict(note or {}))
        )
    return out


_CONTAINER_RETURN = frozenset({"list", "dict"})
_TYPED_RETURN = frozenset({"object", "model"})


def _return_shape_for_candidate(
    removed_symbol: str,
    candidates: list[dict[str, object]],
    *,
    old_kinds: dict[str, str],
    new_kinds: dict[str, str],
    attrs_map: dict[str, tuple[str, ...]],
) -> dict[str, object] | None:
    """Container→typed note when the top replacement returns a different shape."""
    if not removed_symbol or not candidates:
        return None
    old_kind = _lookup_kind(removed_symbol, old_kinds)
    if old_kind not in _CONTAINER_RETURN:
        return None
    top = str(candidates[0].get("symbol") or "")
    new_kind = _lookup_kind(top, new_kinds)
    if new_kind not in _TYPED_RETURN or new_kind == old_kind:
        return None
    fields = list(attrs_map.get(top) or ())
    if not fields:
        # Defining-path keys may differ from the published candidate display.
        for key, values in attrs_map.items():
            if key.endswith("." + top.rsplit(".", 1)[-1]) or top.endswith(key):
                fields = list(values)
                break
    return {
        "old_kind": old_kind,
        "new_kind": new_kind,
        "attributes": fields,
    }


def _lookup_kind(symbol: str, kinds: dict[str, str]) -> str:
    if not symbol:
        return ""
    if symbol in kinds:
        return kinds[symbol]
    compact = symbol.replace("()", "")
    if compact in kinds:
        return kinds[compact]
    leaf = symbol.rsplit(".", 1)[-1]
    matches = [
        kind
        for name, kind in kinds.items()
        if name == leaf or name.endswith("." + leaf)
    ]
    if len(matches) == 1:
        return matches[0]
    return ""


def _is_rest(change: ApiChange) -> bool:
    return change.source == "openapi" or change.kind in {
        "endpoint_removed",
        "endpoint_renamed",
    }


def _version_gate_impacts(
    chains: tuple[Chain, ...] | list[Chain],
    *,
    package: str,
    from_version: str,
    to_version: str,
) -> list[Impact]:
    key = package.lower()
    sites: list[SiteHit] = []
    seen: set[tuple[str, int, str]] = set()
    for chain in chains:
        if chain.kind != "version_gate":
            continue
        if chain.package.lower() != key and chain.service.lower() != key:
            continue
        marker = (chain.call_rel, chain.call_lineno, chain.call_expr)
        if marker in seen:
            continue
        seen.add(marker)
        sites.append(
            SiteHit(
                path=chain.call_rel,
                line=chain.call_lineno,
                expr=chain.call_expr,
                confidence=chain.confidence,
                via_wrapper=False,
            )
        )
    if not sites:
        return []
    return [
        Impact(
            dependency=package,
            from_version=from_version,
            to_version=to_version,
            change=f"code branches on {package} version",
            confidence="high",
            source="version",
            sites=tuple(sites),
        )
    ]


def _rest_changes(
    package: str,
    service_id: str,
    entry: dict,
    fixtures: Path | None,
    *,
    service_map: ServiceMap,
    allow_network: bool,
    from_version: str = "",
    to_version: str = "",
) -> tuple[list[ApiChange], str, bool]:
    """OpenAPI pair when present, otherwise changelog hints and an honest miss."""
    calls = [
        chain
        for chain in service_map.chains
        if chain.kind == "http_call" and _same_package(chain, package, service_id)
    ]
    if not calls:
        return [], "", False
    spec = entry.get("openapi") if isinstance(entry.get("openapi"), dict) else {}
    old_spec = _artifact(fixtures, spec.get("from"))
    new_spec = _artifact(fixtures, spec.get("to"))
    if old_spec is not None and new_spec is not None:
        return diff_openapi(old_spec, new_spec, service=service_id), "", True
    fetch_note = ""
    if allow_network and from_version and to_version and from_version != to_version:
        fetched_old, fetched_new, fetch_note = resolve_spec_pair(
            service_id,
            from_ref=from_version,
            to_ref=to_version,
            allow_network=True,
            package=package,
        )
        if fetched_old is not None and fetched_new is not None:
            return diff_openapi(fetched_old, fetched_new, service=service_id), "", True
    changes: list[ApiChange] = []
    changelog = _artifact(fixtures, entry.get("changelog"))
    if changelog is not None:
        text = read_text_lenient(changelog) or ""
        if text:
            changes.extend(
                item
                for item in changes_from_notes(text)
                if item.kind in {"endpoint_removed", "endpoint_renamed"}
            )
    uncovered = _uncovered_rest(calls, changes)
    if fetch_note:
        note = fetch_note
        if changes:
            note = note + " Changelog text was used only as a hint."
        return changes, note, bool(changes)
    if (
        old_spec is None
        and new_spec is None
        and allow_network
        and service_id.lower() in PUBLIC_SPEC_URLS
    ):
        note = _public_spec_note(service_id, uncovered or calls)
        return changes, note, bool(changes)
    if not uncovered and changes:
        return changes, "", True
    note = _no_spec_note(uncovered or calls)
    if changes:
        note = note + " Changelog text was used only as a hint."
    return changes, note, bool(changes)


def _same_package(chain: Chain, package: str, service_id: str) -> bool:
    key = {package.lower(), service_id.lower()}
    return chain.package.lower() in key or chain.service.lower() in key


def _uncovered_rest(calls: list[Chain], changes: list[ApiChange]) -> list[Chain]:
    from conduit.impact.openapi_rest import paths_match

    covered: list[Chain] = []
    for chain in calls:
        _method, path = split_http_target(chain.sdk_method)
        if any(
            paths_match(path, change.old)
            or paths_match(path, change.symbol.split(" ", 1)[-1])
            for change in changes
        ):
            covered.append(chain)
    return [chain for chain in calls if chain not in covered]


def _no_spec_note(calls: list[Chain]) -> str:
    shown = []
    for chain in calls:
        label = chain.sdk_method or f"{chain.call_rel}:{chain.call_lineno}"
        if label not in shown:
            shown.append(label)
    preview = ", ".join(shown[:4])
    extra = f" (+{len(shown) - 4} more)" if len(shown) > 4 else ""
    return f"not compared: {len(shown)} REST call(s) had no OpenAPI spec to compare ({preview}{extra})"


def _public_spec_note(service_id: str, calls: list[Chain]) -> str:
    url = PUBLIC_SPEC_URLS.get(service_id.lower(), "")
    shown = []
    for chain in calls:
        label = chain.sdk_method
        if label and label not in shown:
            shown.append(label)
    preview = ", ".join(shown[:3])
    return (
        f"not compared: {service_id} REST call(s) ({preview}) had no versioned OpenAPI pair. "
        f"The public spec repo is {url}; a latest document alone is not a diff."
    )


def _unfetched_wheel_note(
    package: str,
    from_version: str,
    to_version: str,
    *,
    old_missing: bool,
    new_missing: bool,
) -> str:
    missed: list[str] = []
    if old_missing and from_version:
        missed.append(from_version)
    if new_missing and to_version and to_version not in missed:
        missed.append(to_version)
    listed = ", ".join(missed) if missed else "unknown"
    return f"not compared: could not fetch {package} wheel(s) {listed}"


def _missing_surface_note(
    from_version: str, to_version: str, *, old_missing: bool = True
) -> str:
    if not from_version:
        return NO_PIN_NOTE
    if old_missing:
        return f"not compared: pinned version {from_version} does not match a recorded surface"
    if to_version:
        return f"not compared: version {to_version} does not match a recorded surface"
    return "not compared: no released surface to compare"


def _has_webhook(service_map: ServiceMap, service_id: str, package: str) -> bool:
    for chain in service_map.chains:
        if chain.kind == "webhook" and chain.service in {service_id, package}:
            return True
    return False


def _identifiers(*wheels: Path | None) -> set[str]:
    present = [wheel for wheel in wheels if wheel is not None]
    if not present:
        return set()
    return public_identifiers(present)


def _artifact(fixtures: Path | None, rel: object) -> Path | None:
    if fixtures is None or not rel:
        return None
    path = fixtures / str(rel)
    if path.is_file() or path.is_dir():
        return path
    return None


def _load_index(fixtures: Path | None) -> dict[str, dict]:
    if fixtures is None:
        return {}
    path = fixtures / "index.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    packages = payload.get("packages") if isinstance(payload, dict) else None
    if not isinstance(packages, dict):
        return {}
    return {
        str(key).lower(): value
        for key, value in packages.items()
        if isinstance(value, dict)
    }


def _download_wheel(
    package: str,
    version: str,
    *,
    max_bytes: int = 32_000_000,
    follow_shim: bool = True,
    _seen: frozenset[str] | None = None,
) -> Path | None:
    """Fetch one wheel from PyPI. Skips files larger than ``max_bytes``.

    When the named distribution is a re-export shim, follow ``Requires-Dist``
    to the same-version implementation wheel. The on-disk cache key is that
    implementation filename, not the shim's.
    """
    if not package or not version:
        return None
    import tempfile

    import httpx

    meta_url = f"https://pypi.org/pypi/{package}/{version}/json"
    try:
        response = httpx.get(meta_url, timeout=30.0, follow_redirects=True)
        response.raise_for_status()
        meta = response.json()
    except Exception:  # noqa: BLE001
        return None
    urls = meta.get("urls") if isinstance(meta, dict) else None
    if not isinstance(urls, list):
        return None
    wheels = [
        item
        for item in urls
        if isinstance(item, dict) and item.get("packagetype") == "bdist_wheel"
    ]
    chosen = _prefer_wheel(wheels)
    if chosen is None:
        return None
    size = int(chosen.get("size") or 0)
    if size > max_bytes:
        return None
    url = str(chosen.get("url") or "")
    filename = str(chosen.get("filename") or f"{package}-{version}.whl")
    if not url:
        return None
    dest = Path(tempfile.gettempdir()) / "conduit-wheels" / filename
    if not dest.is_file():
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Write to a private temp path then replace, so a concurrent reader never
        # sees a partial wheel and a failed fetch never deletes another process's
        # completed download.
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{package}-", suffix=".whl", dir=dest.parent
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:  # noqa: SIM117
                with httpx.stream(
                    "GET", url, timeout=60.0, follow_redirects=True
                ) as streamed:
                    streamed.raise_for_status()
                    total = 0
                    for chunk in streamed.iter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            return None
                        handle.write(chunk)
            tmp_path.replace(dest)
        except Exception:  # noqa: BLE001
            return None
        finally:
            tmp_path.unlink(missing_ok=True)
    if not dest.is_file():
        return None
    if not follow_shim:
        return dest
    return _implementation_wheel(
        dest,
        fixtures=None,
        allow_network=True,
        max_bytes=max_bytes,
        _seen=_seen,
    )


def _implementation_wheel(
    wheel: Path | None,
    *,
    fixtures: Path | None,
    allow_network: bool,
    max_bytes: int = 32_000_000,
    _seen: frozenset[str] | None = None,
) -> Path | None:
    """Replace a re-export shim with its ``Requires-Dist`` implementation wheel.

    A shim has no public import package of its own (only star-reexports). The
    real API lives on a pinned dependency at the same version. Non-shim wheels
    are returned unchanged so ordinary packages never trigger an extra download.
    """
    if wheel is None:
        return None
    if not _is_shim_wheel(wheel):
        return wheel
    from conduit.impact.shipped_specs import (
        closed_pins,
        locate_wheel,
        read_wheel_metadata,
        wheel_identity,
    )

    name, version = wheel_identity(wheel)
    marker = f"{name}=={version}" if name and version else str(wheel.resolve())
    seen = _seen or frozenset()
    if marker in seen:
        return wheel
    pins = closed_pins(read_wheel_metadata(wheel))
    if not pins:
        return wheel
    # Prefer the pin that matches the shim's own version (common metapackage shape).
    ordered = [item for item in pins if version and item[1] == version]
    ordered.extend(item for item in pins if item not in ordered)
    search_dirs: list[Path] = []
    if fixtures is not None:
        search_dirs.append(fixtures)
    next_seen = seen | {marker}
    for dep_name, dep_version in ordered:
        found = (
            locate_wheel(dep_name, dep_version, search_dirs) if search_dirs else None
        )
        if found is None and allow_network:
            found = _download_wheel(
                dep_name,
                dep_version,
                max_bytes=max_bytes,
                follow_shim=True,
                _seen=next_seen,
            )
        if found is None:
            continue
        if _is_shim_wheel(found):
            nested = _implementation_wheel(
                found,
                fixtures=fixtures,
                allow_network=allow_network,
                max_bytes=max_bytes,
                _seen=next_seen,
            )
            if nested is not None and nested != found and not _is_shim_wheel(nested):
                return nested
            continue
        return found
    return wheel


def _is_shim_wheel(wheel: Path) -> bool:
    """True when the wheel defines no public import package (re-export only)."""
    if not wheel.is_file() or wheel.suffix != ".whl":
        return False
    from conduit.impact.api import load_api

    try:
        return not load_api(wheel)
    except Exception:  # noqa: BLE001
        return False


def _prefer_wheel(wheels: list[dict]) -> dict | None:
    if not wheels:
        return None

    def rank(item: dict) -> tuple[int, str]:
        name = str(item.get("filename") or "")
        py3 = 0 if "py3" in name or "py2.py3" in name else 1
        return py3, name

    return sorted(wheels, key=rank)[0]  # noqa: FURB192

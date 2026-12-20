"""Resolve organization-scoped investigation context from alerts and approved knowledge.

Alert text is untrusted. A hostname, release string, or repository hint can
suggest a resource. Only an approved service mapping, or an organization
integration allowlist, can authorize a collector target.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Alert, Incident, IntegrationConnection, ServiceNode
from app.services.knowledge_builder.knowledge_graph_service import (
    KnowledgeGraphService,
    KnowledgeGraphSnapshot,
)

RESOLUTION_RESOLVED = "resolved"
RESOLUTION_CANDIDATE = "candidate"
RESOLUTION_AMBIGUOUS = "ambiguous"
RESOLUTION_UNRESOLVED = "unresolved"

_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_PATH = re.compile(r"^[A-Za-z0-9._@+/-]+$")
_WINDOW_PAD = timedelta(hours=1)
_MAX_WINDOW = timedelta(hours=24)


def unresolved(reason: str) -> dict[str, Any]:
    return {
        "value": None,
        "status": RESOLUTION_UNRESOLVED,
        "source": None,
        "evidence_ref": None,
        "candidates": [],
        "reason": reason,
    }


def resolved_field(
    value: Any,
    *,
    status: str,
    source: str | None,
    evidence_ref: str | None = None,
    candidates: list[Any] | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "value": value,
        "status": status,
        "source": source,
        "evidence_ref": evidence_ref,
        "candidates": candidates or [],
        "reason": reason,
    }


class InvestigationContextResolver:
    """Build a reproducible resolution snapshot for one investigation run."""

    def __init__(self, graph_service: KnowledgeGraphService | None = None) -> None:
        self._graph = graph_service or KnowledgeGraphService()

    def resolve(
        self,
        db: Session,
        organization_id: uuid.UUID,
        incident: Incident,
        alerts: list[Alert],
        *,
        investigation_started_at: datetime,
    ) -> dict[str, Any]:
        snapshot = self._graph.get_graph(db, organization_id)
        services = [node for node in snapshot.services if node.organization_id == organization_id]
        scope = _authorized_scope(db, organization_id)
        alert_contexts = [
            self._resolve_alert(alert, services, scope) for alert in alerts
        ]
        window = _investigation_window(alerts, investigation_started_at)
        affected = _merge_service_field(alert_contexts, "affected_service")
        reporting = _unique_values(alert_contexts, "reporting_service")
        repository = _merge_authorized_field(alert_contexts, "repository")
        hosting = _merge_service_field(alert_contexts, "hosting_provider")
        provider_service = _merge_authorized_field(alert_contexts, "provider_service")
        release = _merge_service_field(alert_contexts, "release")
        release_commit = _release_commit(release)
        dependencies, downstream = _graph_neighbors(snapshot, affected, reporting)

        return {
            "organization_id": str(organization_id),
            "affected_service": affected,
            "reporting_services": reporting,
            "candidate_services": _candidate_services(alert_contexts),
            "suspected_root_cause_services": unresolved(
                "Root-cause service is not determined during context resolution"
            ),
            "repository": repository,
            "repository_root": _merge_service_field(alert_contexts, "repository_root"),
            "hosting_provider": hosting,
            "provider_service": provider_service,
            "release": release,
            "release_commit_sha": release_commit,
            "deployed_commit_at_outage": unresolved(
                "Deployed commit at the time of the outage was not established"
            ),
            "current_deployed_commit": unresolved(
                "Current deployed commit was not queried"
            ),
            "direct_dependencies": dependencies,
            "downstream_services": downstream,
            "source_paths": _merge_paths(alert_contexts),
            "alerts": alert_contexts,
            "collection_window": window,
            "knowledge": {
                "approved_service_count": len(services),
                "dependency_count": len(snapshot.dependencies),
            },
            "authorization": {
                "repository_allowlist_configured": bool(scope["repositories"]),
                "provider_allowlist_configured": bool(scope["render_service_ids"]),
                "credential_scope": "process",
                "credential_limitation": (
                    "GitHub and Render credentials are process-wide. "
                    "Collector targets are still limited to this organization's "
                    "approved mappings and allowlists."
                ),
            },
        }

    def _resolve_alert(
        self,
        alert: Alert,
        services: list[ServiceNode],
        scope: dict[str, set[str]],
    ) -> dict[str, Any]:
        payload = alert.raw_payload if isinstance(alert.raw_payload, dict) else {}
        alert_ref = str(alert.id)
        explicit = _explicit_service_name(payload)
        project_matches = _project_matches(payload, services)
        alias_matches = _alias_matches(explicit, services) if explicit else []
        hostname = _hostname(payload)
        hostname_matches = _hostname_matches(hostname, services) if hostname else []
        host_candidates = _hostname_name_candidates(hostname, services) if hostname else []

        service_field = _choose_service(
            explicit=explicit,
            alias_matches=alias_matches,
            project_matches=project_matches,
            hostname_matches=hostname_matches,
            host_candidates=host_candidates,
            alert_ref=alert_ref,
        )
        node = None
        if service_field.get("status") == RESOLUTION_RESOLVED:
            node = _node_for_service(service_field, services)
        repository = _resolve_repository(payload, node, scope, alert_ref)
        provider = _resolve_provider(node, scope, alert_ref)
        release_value = _clean_str(payload.get("release"))
        paths = _resolve_paths(payload, node)

        return {
            "alert_id": alert_ref,
            "source": alert.source,
            "fired_at": alert.fired_at.isoformat() if alert.fired_at else None,
            "reporting_service": service_field,
            "affected_service": service_field,
            "monitoring_project": _project_field(payload, alert_ref),
            "hostname": resolved_field(
                hostname,
                status=RESOLUTION_CANDIDATE if hostname else RESOLUTION_UNRESOLVED,
                source="alert.request_url" if hostname else None,
                evidence_ref=alert_ref if hostname else None,
                reason=None if hostname else "No application hostname on the alert",
            ),
            "repository": repository,
            "repository_root": _repository_root(node, alert_ref),
            "hosting_provider": provider["hosting_provider"],
            "provider_service": provider["provider_service"],
            "release": resolved_field(
                release_value,
                status=RESOLUTION_RESOLVED if release_value else RESOLUTION_UNRESOLVED,
                source="alert.release" if release_value else None,
                evidence_ref=alert_ref if release_value else None,
                reason=None if release_value else "Alert did not include a release identifier",
            ),
            "source_paths": paths,
        }


def safe_repository_path(path: str | None) -> str | None:
    """Return a repository-relative path, or None when the value is unsafe."""
    if not isinstance(path, str):
        return None
    text = path.strip().replace("\\", "/")
    if not text or "\x00" in text or text.startswith("/") or text.startswith("~"):
        return None
    parts = [part for part in text.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        return None
    cleaned = "/".join(parts)
    if not _SAFE_PATH.fullmatch(cleaned):
        return None
    return cleaned


def safe_repository_name(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _REPO.fullmatch(text):
        return None
    return text


def _authorized_scope(db: Session, organization_id: uuid.UUID) -> dict[str, set[str]]:
    rows = list(
        db.scalars(
            select(IntegrationConnection).where(
                IntegrationConnection.organization_id == organization_id
            )
        ).all()
    )
    repositories: set[str] = set()
    render_ids: set[str] = set()
    for row in rows:
        config = row.config if isinstance(row.config, dict) else {}
        for item in config.get("allowed_repositories") or []:
            repo = safe_repository_name(str(item))
            if repo:
                repositories.add(repo)
        for item in config.get("allowed_render_service_ids") or []:
            text = str(item).strip()
            if text and "/" not in text and ".." not in text:
                render_ids.add(text)
    return {"repositories": repositories, "render_service_ids": render_ids}


def _explicit_service_name(payload: dict[str, Any]) -> str | None:
    for key in ("service", "service_name", "entity"):
        value = _clean_str(payload.get(key))
        if value:
            return value
    return None


def _project_matches(payload: dict[str, Any], services: list[ServiceNode]) -> list[ServiceNode]:
    project_id = _clean_str(payload.get("project_id"))
    project = _clean_str(payload.get("project"))
    matches: list[ServiceNode] = []
    for node in services:
        meta = _meta(node)
        ids = {_clean_str(meta.get("sentry_project_id")), _clean_str(meta.get("monitoring_project_id"))}
        slugs = {
            _clean_str(meta.get("sentry_project")),
            _clean_str(meta.get("monitoring_project")),
            node.name,
        }
        for item in meta.get("monitoring_projects") or []:
            if isinstance(item, dict):
                ids.add(_clean_str(item.get("id")))
                slugs.add(_clean_str(item.get("slug")))
        ids.discard(None)
        slugs.discard(None)
        if project_id and project_id in ids:
            matches.append(node)
        elif project and project in slugs:
            matches.append(node)
    return _unique_nodes(matches)


def _alias_matches(name: str, services: list[ServiceNode]) -> list[ServiceNode]:
    wanted = name.lower()
    matches = []
    for node in services:
        aliases = {node.name.lower()}
        for alias in _meta(node).get("aliases") or []:
            text = _clean_str(alias)
            if text:
                aliases.add(text.lower())
        if wanted in aliases:
            matches.append(node)
    return matches


def _hostname(payload: dict[str, Any]) -> str | None:
    request = payload.get("request") if isinstance(payload.get("request"), dict) else {}
    url = request.get("url") if isinstance(request, dict) else None
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        host = urlsplit(url.strip()).hostname
    except ValueError:
        return None
    return host.lower() if host else None


def _hostname_matches(hostname: str, services: list[ServiceNode]) -> list[ServiceNode]:
    matches = []
    for node in services:
        hosts = {_clean_str(item) for item in (_meta(node).get("hostnames") or [])}
        hosts.discard(None)
        if hostname in {item.lower() for item in hosts if item}:
            matches.append(node)
    return matches


def _hostname_name_candidates(hostname: str, services: list[ServiceNode]) -> list[ServiceNode]:
    label = hostname.split(".")[0]
    matches = []
    for node in services:
        name = node.name.lower()
        if label == name or label.startswith(name + "-"):
            matches.append(node)
    return matches


def _choose_service(
    *,
    explicit: str | None,
    alias_matches: list[ServiceNode],
    project_matches: list[ServiceNode],
    hostname_matches: list[ServiceNode],
    host_candidates: list[ServiceNode],
    alert_ref: str,
) -> dict[str, Any]:
    approved: list[tuple[str, ServiceNode]] = []
    for node in alias_matches:
        approved.append(("approved_service_mapping", node))
    for node in project_matches:
        approved.append(("approved_monitoring_project", node))

    unique = _unique_nodes([node for _, node in approved])
    hostname_nodes = _unique_nodes(hostname_matches)
    if unique and hostname_nodes and {node.id for node in unique} != {node.id for node in hostname_nodes}:
        conflict = _unique_nodes(unique + hostname_nodes)
        return resolved_field(
            None,
            status=RESOLUTION_AMBIGUOUS,
            source="conflicting_approved_mappings",
            evidence_ref=alert_ref,
            candidates=[node.name for node in conflict],
            reason="Approved mappings disagree about the service",
        )
    if len(unique) > 1:
        return resolved_field(
            None,
            status=RESOLUTION_AMBIGUOUS,
            source="conflicting_approved_mappings",
            evidence_ref=alert_ref,
            candidates=[node.name for node in unique],
            reason="Approved mappings disagree about the service",
        )
    if len(unique) == 1:
        node = unique[0]
        source = next(src for src, item in approved if item.id == node.id)
        return resolved_field(
            node.name,
            status=RESOLUTION_RESOLVED,
            source=source,
            evidence_ref=alert_ref,
        )
    if len(hostname_nodes) == 1:
        return resolved_field(
            hostname_nodes[0].name,
            status=RESOLUTION_CANDIDATE,
            source="approved_hostname_mapping",
            evidence_ref=alert_ref,
            candidates=[hostname_nodes[0].name],
            reason="Hostname suggests a service but does not establish an authoritative mapping",
        )
    if len(hostname_nodes) > 1:
        return resolved_field(
            None,
            status=RESOLUTION_AMBIGUOUS,
            source="approved_hostname_mapping",
            evidence_ref=alert_ref,
            candidates=[node.name for node in hostname_nodes],
            reason="Hostname matches more than one approved service",
        )

    if explicit:
        return resolved_field(
            explicit,
            status=RESOLUTION_CANDIDATE,
            source="alert.service",
            evidence_ref=alert_ref,
            candidates=[explicit],
            reason="Alert named a service that has no approved mapping",
        )

    candidates = _unique_nodes(host_candidates)
    if len(candidates) == 1:
        return resolved_field(
            candidates[0].name,
            status=RESOLUTION_CANDIDATE,
            source="hostname_resemblance",
            evidence_ref=alert_ref,
            candidates=[candidates[0].name],
            reason="Hostname suggests a service but does not establish a mapping",
        )
    if len(candidates) > 1:
        return resolved_field(
            None,
            status=RESOLUTION_AMBIGUOUS,
            source="hostname_resemblance",
            evidence_ref=alert_ref,
            candidates=[node.name for node in candidates],
            reason="Hostname resembles more than one approved service",
        )
    return unresolved("No approved service mapping matched this alert")


def _resolve_repository(
    payload: dict[str, Any],
    node: ServiceNode | None,
    scope: dict[str, set[str]],
    alert_ref: str,
) -> dict[str, Any]:
    mapped = safe_repository_name(_clean_str(_meta(node).get("github_repo")) if node else None)
    hinted = safe_repository_name(_clean_str(payload.get("github_repo")))
    allowlist = scope["repositories"]

    if mapped and allowlist and mapped not in allowlist:
        return resolved_field(
            None,
            status=RESOLUTION_UNRESOLVED,
            source="organization_allowlist",
            evidence_ref=alert_ref,
            candidates=[mapped],
            reason="Mapped repository is outside the organization allowlist",
        )
    if mapped and hinted and mapped != hinted:
        return resolved_field(
            None,
            status=RESOLUTION_AMBIGUOUS,
            source="conflicting_repository_hints",
            evidence_ref=alert_ref,
            candidates=[mapped, hinted],
            reason="Alert repository hint disagrees with the approved mapping",
        )
    if mapped:
        return resolved_field(
            mapped,
            status=RESOLUTION_RESOLVED,
            source="approved_service_mapping",
            evidence_ref=str(node.id) if node else alert_ref,
        )
    if hinted:
        return resolved_field(
            None,
            status=RESOLUTION_CANDIDATE,
            source="alert.github_repo",
            evidence_ref=alert_ref,
            candidates=[hinted],
            reason="Untrusted alert metadata cannot authorize a repository",
        )
    return unresolved("No approved repository mapping for this service")


def _resolve_provider(
    node: ServiceNode | None,
    scope: dict[str, set[str]],
    alert_ref: str,
) -> dict[str, dict[str, Any]]:
    meta = _meta(node)
    provider = _clean_str(meta.get("hosting_provider"))
    service_id = _clean_str(meta.get("provider_service_id"))
    service_name = _clean_str(meta.get("provider_service_name"))
    if provider and provider.lower() != "render":
        return {
            "hosting_provider": resolved_field(
                provider,
                status=RESOLUTION_RESOLVED,
                source="approved_service_mapping",
                evidence_ref=str(node.id) if node else alert_ref,
            ),
            "provider_service": unresolved("Hosting provider is not Render"),
        }
    if not provider:
        return {
            "hosting_provider": unresolved("No approved hosting provider mapping"),
            "provider_service": unresolved("No approved provider service identifier"),
        }

    allowlist = scope["render_service_ids"]
    if service_id and allowlist and service_id not in allowlist:
        provider_service = resolved_field(
            None,
            status=RESOLUTION_UNRESOLVED,
            source="organization_allowlist",
            evidence_ref=alert_ref,
            candidates=[service_id],
            reason="Mapped provider service is outside the organization allowlist",
        )
    elif service_id or service_name:
        provider_service = resolved_field(
            {"id": service_id, "name": service_name},
            status=RESOLUTION_RESOLVED,
            source="approved_service_mapping",
            evidence_ref=str(node.id) if node else alert_ref,
        )
    else:
        provider_service = unresolved("Render mapping has no provider-specific service identifier")

    return {
        "hosting_provider": resolved_field(
            "render",
            status=RESOLUTION_RESOLVED,
            source="approved_service_mapping",
            evidence_ref=str(node.id) if node else alert_ref,
        ),
        "provider_service": provider_service,
    }


def _resolve_paths(payload: dict[str, Any], node: ServiceNode | None) -> list[dict[str, Any]]:
    frames = _frames(payload)
    roots = _deployment_roots(node)
    resolved: list[dict[str, Any]] = []
    for frame in frames:
        runtime = frame.get("filename")
        entry = {
            "runtime_path": runtime,
            "function": frame.get("function"),
            "lineno": frame.get("lineno"),
            "repository_path": unresolved("No approved deployment root matched this runtime path"),
        }
        if not isinstance(runtime, str) or not runtime.strip():
            resolved.append(entry)
            continue
        if ".." in runtime.replace("\\", "/").split("/"):
            entry["repository_path"] = unresolved("Runtime path failed safety checks")
            resolved.append(entry)
            continue
        candidates = _path_candidates(runtime, roots)
        if len(candidates) == 1:
            entry["repository_path"] = resolved_field(
                candidates[0],
                status=RESOLUTION_RESOLVED,
                source="approved_deployment_root",
                evidence_ref=str(node.id) if node else None,
            )
        elif len(candidates) > 1:
            entry["repository_path"] = resolved_field(
                None,
                status=RESOLUTION_AMBIGUOUS,
                source="approved_deployment_root",
                candidates=candidates,
                reason="More than one repository path matches the approved roots",
            )
        elif safe_repository_path(runtime):
            entry["repository_path"] = resolved_field(
                safe_repository_path(runtime),
                status=RESOLUTION_CANDIDATE,
                source="runtime_path",
                reason="Runtime path is already relative, but no deployment root confirmed it",
            )
        resolved.append(entry)
    return resolved


def _path_candidates(runtime: str, roots: list[str]) -> list[str]:
    normalized = runtime.replace("\\", "/")
    found: list[str] = []
    for root in roots:
        prefix = root.replace("\\", "/").rstrip("/")
        if not prefix:
            relative = safe_repository_path(normalized)
        elif normalized == prefix or normalized.startswith(prefix + "/"):
            relative = safe_repository_path(normalized[len(prefix) :].lstrip("/"))
        else:
            relative = None
        if relative and relative not in found:
            found.append(relative)
    return found


def _deployment_roots(node: ServiceNode | None) -> list[str]:
    if node is None:
        return []
    roots: list[str] = []
    meta = _meta(node)
    for key in ("deployment_roots", "repository_roots"):
        for item in meta.get(key) or []:
            text = _clean_str(item)
            if text and ".." not in text and text not in roots:
                roots.append(text)
    return roots


def _frames(payload: dict[str, Any]) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    chain = payload.get("exception_chain")
    if not isinstance(chain, list):
        return frames
    for item in chain:
        if not isinstance(item, dict):
            continue
        for frame in item.get("frames") or []:
            if isinstance(frame, dict):
                frames.append(frame)
    return frames


def _investigation_window(alerts: list[Alert], started_at: datetime) -> dict[str, Any]:
    stamps: list[dict[str, Any]] = []
    occurrences: list[datetime] = []
    for alert in alerts:
        if alert.fired_at is not None:
            when = _aware(alert.fired_at)
            source = "alert.fired_at"
        elif alert.created_at is not None:
            when = _aware(alert.created_at)
            source = "alert.created_at"
        else:
            when = _aware(started_at)
            source = "investigation_started_at"
        occurrences.append(when)
        stamps.append(
            {
                "alert_id": str(alert.id),
                "occurred_at": when.isoformat(),
                "source": source,
            }
        )
    if not occurrences:
        end = _aware(started_at)
        start = end - _WINDOW_PAD
        provenance = "investigation_started_at"
    else:
        start = min(occurrences) - _WINDOW_PAD
        end = max(occurrences) + _WINDOW_PAD
        provenance = "alert_occurrence"
        if end - start > _MAX_WINDOW:
            start = end - _MAX_WINDOW
            provenance = "alert_occurrence_clamped"
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "investigation_started_at": _aware(started_at).isoformat(),
        "alert_timestamps": stamps,
        "provenance": provenance,
        "bounded": True,
    }


def _merge_service_field(alert_contexts: list[dict[str, Any]], key: str) -> dict[str, Any]:
    fields = [item.get(key) for item in alert_contexts if isinstance(item.get(key), dict)]
    values = []
    for field in fields:
        if field.get("status") == RESOLUTION_AMBIGUOUS:
            return field
        if field.get("value"):
            values.append(field)
    unique = []
    for field in values:
        marker = json_marker(field.get("value"))
        if marker not in {json_marker(item.get("value")) for item in unique}:
            unique.append(field)
    if not unique:
        return unresolved(f"No {key} could be resolved")
    if len(unique) > 1:
        return resolved_field(
            None,
            status=RESOLUTION_AMBIGUOUS,
            source="correlated_alerts",
            candidates=[item.get("value") for item in unique],
            reason=f"Correlated alerts disagree about {key}",
        )
    chosen = dict(unique[0])
    chosen["alert_ids"] = [
        item.get("alert_id")
        for item in alert_contexts
        if isinstance(item.get(key), dict) and item[key].get("value") == chosen.get("value")
    ]
    return chosen


def _merge_authorized_field(alert_contexts: list[dict[str, Any]], key: str) -> dict[str, Any]:
    return _merge_service_field(alert_contexts, key)


def _release_commit(release: dict[str, Any]) -> dict[str, Any]:
    value = release.get("value")
    if isinstance(value, str) and _FULL_SHA.fullmatch(value):
        return resolved_field(
            value,
            status=RESOLUTION_CANDIDATE,
            source="alert.release",
            evidence_ref=release.get("evidence_ref"),
            reason="Release identifier is a full commit SHA, but deployment was not verified",
        )
    if value:
        return unresolved("Release identifier is not a Git commit SHA")
    return unresolved("No release identifier was available")


def _graph_neighbors(
    snapshot: KnowledgeGraphSnapshot,
    affected: dict[str, Any],
    reporting: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    names = set()
    if affected.get("status") in {RESOLUTION_RESOLVED, RESOLUTION_CANDIDATE} and affected.get("value"):
        names.add(str(affected["value"]).lower())
    for item in reporting:
        if item.get("value"):
            names.add(str(item["value"]).lower())
    direct: set[str] = set()
    downstream: set[str] = set()
    for dep in snapshot.dependencies:
        if dep.upstream_name.lower() in names:
            direct.add(dep.downstream_name)
        if dep.downstream_name.lower() in names:
            downstream.add(dep.upstream_name)
    return sorted(direct), sorted(downstream)


def _candidate_services(alert_contexts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in alert_contexts:
        field = item.get("affected_service") or {}
        values = []
        if field.get("value"):
            values.append(field.get("value"))
        values.extend(field.get("candidates") or [])
        for value in values:
            key = str(value)
            if key in seen:
                continue
            seen.add(key)
            found.append(
                {
                    "value": value,
                    "status": field.get("status"),
                    "alert_id": item.get("alert_id"),
                }
            )
    return found


def _unique_values(alert_contexts: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in alert_contexts:
        field = item.get(key)
        if not isinstance(field, dict) or not field.get("value"):
            continue
        marker = str(field.get("value"))
        if marker in seen:
            continue
        seen.add(marker)
        found.append(field)
    return found


def _merge_paths(alert_contexts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    paths: list[dict[str, Any]] = []
    for item in alert_contexts:
        for path in item.get("source_paths") or []:
            paths.append(path)
    return paths


def _node_for_service(field: dict[str, Any], services: list[ServiceNode]) -> ServiceNode | None:
    if field.get("status") not in {RESOLUTION_RESOLVED, RESOLUTION_CANDIDATE}:
        return None
    value = field.get("value")
    if not isinstance(value, str):
        return None
    for node in services:
        if node.name.lower() == value.lower():
            return node
    return None


def _repository_root(node: ServiceNode | None, alert_ref: str) -> dict[str, Any]:
    roots = _meta(node).get("repository_roots") if node else None
    if isinstance(roots, list) and len(roots) == 1 and isinstance(roots[0], str):
        safe = roots[0] if roots[0] == "" else safe_repository_path(roots[0])
        if roots[0] == "" or safe:
            return resolved_field(
                roots[0],
                status=RESOLUTION_RESOLVED,
                source="approved_service_mapping",
                evidence_ref=str(node.id) if node else alert_ref,
            )
    if isinstance(roots, list) and len(roots) > 1:
        return resolved_field(
            None,
            status=RESOLUTION_AMBIGUOUS,
            source="approved_service_mapping",
            candidates=roots,
            reason="Service has more than one approved repository root",
        )
    return unresolved("No approved repository root")


def _project_field(payload: dict[str, Any], alert_ref: str) -> dict[str, Any]:
    project_id = _clean_str(payload.get("project_id"))
    project = _clean_str(payload.get("project"))
    value = project_id or project
    if not value:
        return unresolved("Alert did not include a monitoring project identifier")
    return resolved_field(
        {"id": project_id, "slug": project},
        status=RESOLUTION_CANDIDATE,
        source="alert.project",
        evidence_ref=alert_ref,
    )


def _meta(node: ServiceNode | None) -> dict[str, Any]:
    if node is None or not isinstance(node.metadata_, dict):
        return {}
    return node.metadata_


def _clean_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _unique_nodes(nodes: list[ServiceNode]) -> list[ServiceNode]:
    seen: set[uuid.UUID] = set()
    unique: list[ServiceNode] = []
    for node in nodes:
        if node.id in seen:
            continue
        seen.add(node.id)
        unique.append(node)
    return unique


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def json_marker(value: Any) -> str:
    return str(value)

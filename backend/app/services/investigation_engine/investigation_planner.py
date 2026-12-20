"""Create an investigation plan from resolved investigation context."""

from __future__ import annotations

from dataclasses import dataclass

from app.services.investigation_engine.collector_registry import (
    GITHUB_COLLECTOR,
    RENDER_COLLECTOR,
)
from app.services.investigation_engine.context_resolver import (
    RESOLUTION_AMBIGUOUS,
    RESOLUTION_RESOLVED,
)
from app.services.investigation_engine.knowledge_context_builder import InvestigationContext


@dataclass
class PlannedStep:
    order: int
    action: str
    collector: str | None
    target_service: str | None
    rationale: str


class InvestigationPlanner:
    def create_plan(self, context: InvestigationContext) -> dict:
        steps: list[PlannedStep] = []
        order = 1
        resolution = context.resolution or {}
        affected_field = resolution.get("affected_service") or {}
        affected = context.affected_service or "unknown"

        steps.append(
            PlannedStep(
                order=order,
                action="finding_similar_incidents",
                collector=None,
                target_service=affected,
                rationale="Search organizational memory for similar incidents, "
                "runbooks, postmortems, and knowledge artifacts",
            )
        )
        order += 1

        repository = resolution.get("repository") or {}
        github_target = affected
        if repository.get("status") == RESOLUTION_RESOLVED and repository.get("value"):
            github_rationale = (
                f"Collect commits for approved repository {repository.get('value')}"
            )
        elif repository.get("status") == RESOLUTION_AMBIGUOUS:
            github_rationale = "GitHub collection is planned, but the repository is ambiguous"
        else:
            github_rationale = "Correlate recent commits/PRs with incident onset"
        steps.append(
            PlannedStep(
                order=order,
                action="collect_recent_commits",
                collector=GITHUB_COLLECTOR,
                target_service=github_target,
                rationale=github_rationale,
            )
        )
        order += 1

        exclusions: list[dict] = []
        render_target = _render_target(resolution)
        if render_target:
            steps.append(
                PlannedStep(
                    order=order,
                    action="collect_deploy_events",
                    collector=RENDER_COLLECTOR,
                    target_service=render_target,
                    rationale="Collect Render deploy and health evidence for the mapped provider service",
                )
            )
            order += 1
        else:
            exclusions.append(_render_exclusion(resolution, affected_field))

        steps.append(
            PlannedStep(
                order=order,
                action="synthesize_timeline",
                collector=None,
                target_service=None,
                rationale="Merge evidence into a chronological timeline",
            )
        )

        return {
            "affected_service": context.affected_service,
            "direct_dependencies": context.direct_dependencies,
            "exclusions": exclusions,
            "resolution": resolution,
            "steps": [
                {
                    "order": s.order,
                    "action": s.action,
                    "collector": s.collector,
                    "target_service": s.target_service,
                    "rationale": s.rationale,
                }
                for s in steps
            ],
        }


def _render_target(resolution: dict) -> str | None:
    provider = resolution.get("hosting_provider") or {}
    service = resolution.get("provider_service") or {}
    if provider.get("status") != RESOLUTION_RESOLVED or provider.get("value") != "render":
        return None
    if service.get("status") != RESOLUTION_RESOLVED or not isinstance(service.get("value"), dict):
        return None
    service_id = service["value"].get("id")
    service_name = service["value"].get("name")
    if isinstance(service_id, str) and service_id.strip():
        return service_id.strip()
    if isinstance(service_name, str) and service_name.strip():
        return service_name.strip()
    return None


def _render_exclusion(resolution: dict, affected_field: dict) -> dict:
    provider = resolution.get("hosting_provider") or {}
    service = resolution.get("provider_service") or {}
    if affected_field.get("status") in {None, "unresolved"} and not resolution:
        reason = "Unresolved target service"
        detail = "Render collection was not planned because investigation context was unresolved."
    elif provider.get("status") == RESOLUTION_AMBIGUOUS or service.get("status") == RESOLUTION_AMBIGUOUS:
        reason = "Ambiguous provider service"
        detail = "Render collection was not planned because the hosting target is ambiguous."
    elif provider.get("value") == "render":
        reason = "Unresolved provider service identifier"
        detail = (
            "Render collection was not planned because no provider-specific "
            "service identifier was approved."
        )
    elif not affected_field.get("value"):
        reason = "Unresolved target service"
        detail = "Render collection was not planned because the affected service was unresolved."
    else:
        reason = "Not included in the investigation plan"
        detail = "Render collection was not planned because no approved Render service mapping was resolved."
    return {"collector": RENDER_COLLECTOR, "reason": reason, "detail": detail}

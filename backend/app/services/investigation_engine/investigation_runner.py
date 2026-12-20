"""Orchestrate the full investigation workflow."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Alert,
    CollectorRun,
    Evidence,
    Hypothesis,
    Incident,
    InvestigationPlan,
    InvestigationRun,
    SlackDraft,
    TimelineEvent,
)
from app.services.incident_reasoning.reasoning_engine import ReasoningEngine
from app.services.investigation_engine.collector_registry import CollectorRegistry
from app.services.investigation_engine.evidence_normalizer import EvidenceNormalizer
from app.services.investigation_engine.evidence_quality_validator import EvidenceQualityValidator
from app.services.investigation_engine.investigation_planner import InvestigationPlanner
from app.services.investigation_engine.knowledge_context_builder import KnowledgeContextBuilder
from app.services.investigation_engine.relevance_judge import RelevanceJudge
from app.services.investigation_engine.timeline_builder import TimelineBuilder
from app.services.knowledge_builder.secret_redactor import redact_secrets
from app.services.vector_search.similarity_service import SimilarityContext, SimilarityService


def _alert_evidence_content(alert: Alert) -> str:
    """Prefer the redacted diagnostic text over the short alert title.

    Metadata alone is not evidence. The string returned here is what the
    relevance judge, the evidence pack, and the reasoning prompt read.
    """
    raw = alert.raw_payload if isinstance(alert.raw_payload, dict) else {}
    diagnostic = raw.get("diagnostic_text")
    if isinstance(diagnostic, str) and diagnostic.strip():
        return diagnostic.strip()
    content = (alert.description or alert.title or "").strip()
    if not content:
        content = f"Alert from {alert.source}"
    return content


@dataclass
class InvestigationResult:
    run: InvestigationRun
    plan: InvestigationPlan | None
    evidence_count: int
    timeline_count: int
    hypothesis: Hypothesis | None
    slack_draft: SlackDraft | None
    similarity: SimilarityContext | None = None


class InvestigationRunner:
    def __init__(self, collectors: CollectorRegistry | None = None) -> None:
        self._context_builder = KnowledgeContextBuilder()
        self._planner = InvestigationPlanner()
        self._collectors = collectors or CollectorRegistry()
        self._normalizer = EvidenceNormalizer()
        self._validator = EvidenceQualityValidator()
        self._timeline = TimelineBuilder()
        self._relevance = RelevanceJudge()
        self._reasoning = ReasoningEngine()
        self._similarity = SimilarityService()

    def run(
        self,
        db: Session,
        organization_id: uuid.UUID,
        incident_id: uuid.UUID,
        *,
        trigger: str | None = "manual",
    ) -> InvestigationResult:
        incident = db.scalar(
            select(Incident).where(
                Incident.id == incident_id,
                Incident.organization_id == organization_id,
            )
        )
        if incident is None:
            raise ValueError("Incident not found")

        now = datetime.now(tz=timezone.utc)
        run = InvestigationRun(
            organization_id=organization_id,
            incident_id=incident_id,
            status="running",
            trigger=trigger,
            started_at=now,
        )
        db.add(run)
        db.flush()

        plan_row: InvestigationPlan | None = None
        evidence_rows: list[Evidence] = []
        timeline_events: list[TimelineEvent] = []
        hypothesis_row: Hypothesis | None = None
        slack_row: SlackDraft | None = None
        similarity: SimilarityContext | None = None

        try:
            alerts = list(
                db.scalars(
                    select(Alert)
                    .where(
                        Alert.organization_id == organization_id,
                        Alert.incident_id == incident_id,
                    )
                    .order_by(Alert.fired_at.desc())
                ).all()
            )

            context = self._context_builder.build(
                db,
                organization_id,
                incident,
                alerts,
                investigation_started_at=now,
            )
            run.resolution_context = context.resolution
            plan_payload = self._planner.create_plan(context)
            plan_row = InvestigationPlan(
                organization_id=organization_id,
                investigation_run_id=run.id,
                status="active",
                steps=plan_payload,
            )
            db.add(plan_row)
            db.flush()

            start_time, end_time = _collection_bounds(context.resolution, now)
            alert_context = self._collectors.build_alert_context(context, alerts)

            # Seed evidence from real incident alerts (e.g. Sentry) — never invent
            # collector output when integrations are unavailable.
            raw_items: list[dict] = [
                self._alert_to_evidence_item(alert) for alert in alerts
            ]
            collector_runs: list[CollectorRun] = []
            for step in plan_payload.get("steps", []):
                collector_name = step.get("collector")
                if not collector_name:
                    continue

                target = step.get("target_service") or context.affected_service or "unknown"
                step_started = datetime.now(tz=timezone.utc)
                collector_run = CollectorRun(
                    organization_id=organization_id,
                    investigation_run_id=run.id,
                    collector_type=collector_name,
                    status="pending",
                    step_order=step.get("order"),
                    action=step.get("action"),
                    target_service=target,
                    evidence_retrieved=0,
                    evidence_accepted=0,
                    started_at=step_started,
                )
                db.add(collector_run)
                db.flush()
                collector_runs.append(collector_run)

                collector = self._collectors.get(collector_name)
                skip_reason = self._skip_reason(collector_name, collector, target, alert_context)
                if skip_reason:
                    collector_run.status = "skipped"
                    collector_run.status_reason = skip_reason
                    collector_run.completed_at = datetime.now(tz=timezone.utc)
                    collector_run.result_summary = "Collection was not attempted"
                    continue

                if collector is None:
                    collector_run.status = "skipped"
                    collector_run.status_reason = "Unsupported collector"
                    collector_run.completed_at = datetime.now(tz=timezone.utc)
                    collector_run.result_summary = "Collection was not attempted"
                    continue

                collector_run.status = "running"
                db.flush()
                try:
                    items = collector.collect(target, start_time, end_time, alert_context)
                    tagged = [self._tag_collector_item(item, collector_run.id) for item in items]
                    raw_items.extend(tagged)
                    collector_run.evidence_retrieved = len(items)
                    collector_run.completed_at = datetime.now(tz=timezone.utc)
                    if items:
                        collector_run.status = "succeeded"
                        collector_run.result_summary = f"Retrieved {len(items)} item(s)"
                    else:
                        collector_run.status = "no_evidence"
                        collector_run.result_summary = "Collection returned no evidence"
                except Exception as exc:  # noqa: BLE001
                    collector_run.status = "failed"
                    collector_run.completed_at = datetime.now(tz=timezone.utc)
                    safe_error = _safe_execution_text(str(exc))
                    collector_run.error = safe_error
                    collector_run.status_reason = safe_error
                    collector_run.result_summary = "Collection failed"

            normalized = self._normalizer.normalize_many(raw_items)
            validated = [e for e in normalized if self._validator.validate(e).valid]
            deduped = self._deduplicate(validated)
            accepted_counts = self._accepted_counts(deduped)
            for collector_run in collector_runs:
                if collector_run.status in {"succeeded", "no_evidence"}:
                    collector_run.evidence_accepted = accepted_counts.get(str(collector_run.id), 0)

            # Persist evidence first so each row has a stable id to judge.
            item_by_evidence: dict[str, Evidence] = {}
            for item in deduped:
                dedup_key = self._deduplication_key(item)
                row = Evidence(
                    organization_id=organization_id,
                    investigation_run_id=run.id,
                    incident_id=incident_id,
                    source=item["source"],
                    evidence_type=item["evidence_type"],
                    title=item["title"],
                    content=item["content"],
                    deduplication_key=dedup_key,
                    metadata_=item.get("metadata"),
                    collector_run_id=_collector_run_id(item),
                    observed_at=item.get("observed_at"),
                )
                evidence_rows.append(row)
            db.add_all(evidence_rows)
            db.flush()

            # Step: finding_similar_incidents — retrieve organizational memory.
            # Best-effort: an empty memory store must not fail the run.
            try:
                similarity = self._similarity.find_for_incident(
                    db, organization_id, incident
                )
            except Exception:  # noqa: BLE001
                similarity = None

            timeline_events = self._timeline.build_events(
                organization_id=organization_id,
                incident_id=incident_id,
                investigation_run_id=run.id,
                evidence_rows=evidence_rows,
            )
            db.add_all(timeline_events)
            db.flush()

            # Step: batched evidence relevance judging (Claude + fallback).
            evidence_payload: list[dict] = []
            for row, item in zip(evidence_rows, deduped, strict=False):
                eid = str(row.id)
                item_by_evidence[eid] = row
                evidence_payload.append(
                    {
                        "evidence_id": eid,
                        "source": item["source"],
                        "evidence_type": item["evidence_type"],
                        "title": item["title"],
                        "content": item["content"],
                    }
                )

            relevance_outcome = self._relevance.judge_batch(
                evidence_payload,
                incident=incident,
                alerts=alerts,
                plan=plan_payload,
                context=context,
                timeline_events=timeline_events,
                runbooks=context.relevant_runbooks,
            )
            for eid, judgment in relevance_outcome.judgments.items():
                row = item_by_evidence.get(eid)
                if row is None:
                    continue
                row.relevance_label = judgment.relevance
                row.relevance_confidence = judgment.confidence
                row.relevance_source = judgment.source
                row.relevance_reason = judgment.reason
            if relevance_outcome.tracking is not None:
                run.relevance_tracking = relevance_outcome.tracking.to_dict()
            db.flush()

            reasoning_result = self._reasoning.run(
                db,
                organization_id,
                run,
                incident,
                similarity=similarity,
            )
            hypothesis_row = (
                reasoning_result.hypotheses[0] if reasoning_result.hypotheses else None
            )
            slack_row = reasoning_result.slack_draft

            run.status = "completed"
            run.completed_at = datetime.now(tz=timezone.utc)
            similar_count = similarity.total() if similarity else 0
            run.summary = (
                f"Collected {len(evidence_rows)} evidence item(s), "
                f"{len(timeline_events)} timeline event(s), "
                f"{similar_count} similar memory match(es), "
                f"reasoning={run.reasoning_status}, "
                f"diagnosis={run.diagnostic_outcome}"
            )
            db.commit()
            db.refresh(run)

        except Exception as exc:
            run.status = "failed"
            run.completed_at = datetime.now(tz=timezone.utc)
            run.summary = f"Investigation failed: {_safe_execution_text(str(exc))}"
            db.commit()
            db.refresh(run)
            raise

        return InvestigationResult(
            run=run,
            plan=plan_row,
            evidence_count=len(evidence_rows),
            timeline_count=len(timeline_events),
            hypothesis=hypothesis_row,
            slack_draft=slack_row,
            similarity=similarity,
        )

    @staticmethod
    def _alert_to_evidence_item(alert: Alert) -> dict:
        observed = alert.fired_at or alert.created_at
        content = _alert_evidence_content(alert)
        return {
            "source": alert.source or "alert",
            "evidence_type": "alert",
            "title": alert.title or f"{alert.source} alert",
            "content": content,
            "observed_at": observed.isoformat() if observed is not None else None,
            "metadata": {
                "alert_id": str(alert.id),
                "raw_payload": alert.raw_payload,
            },
        }

    def _deduplication_key(self, item: dict) -> str:
        parts = [
            item.get("source", ""),
            item.get("evidence_type", ""),
            (item.get("title") or "").strip().lower(),
            (item.get("content") or "")[:200].strip().lower(),
        ]
        digest = hashlib.sha256("|".join(parts).encode()).hexdigest()
        return digest[:32]

    def _skip_reason(
        self,
        collector_name: str,
        collector: object | None,
        target: str,
        alert_context: dict,
    ) -> str | None:
        if collector is None:
            return self._collectors.unavailable_reason(collector_name) or "Unsupported collector"
        checker = getattr(collector, "skip_reason", None)
        if callable(checker):
            reason = checker(target, alert_context)
            if isinstance(reason, str) and reason.strip():
                return reason.strip()
        return None

    @staticmethod
    def _tag_collector_item(item: dict, collector_run_id: uuid.UUID) -> dict:
        row = dict(item)
        metadata = dict(row.get("metadata") or {}) if isinstance(row.get("metadata"), dict) else {}
        metadata["collector_run_id"] = str(collector_run_id)
        row["metadata"] = metadata
        return row

    @staticmethod
    def _accepted_counts(items: list[dict]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in items:
            metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            collector_run_id = metadata.get("collector_run_id")
            if isinstance(collector_run_id, str) and collector_run_id:
                counts[collector_run_id] = counts.get(collector_run_id, 0) + 1
        return counts

    def _deduplicate(self, items: list[dict]) -> list[dict]:
        seen: set[str] = set()
        result: list[dict] = []
        for item in items:
            key = self._deduplication_key(item)
            if key in seen:
                continue
            seen.add(key)
            result.append(item)
        return result


def _collection_bounds(resolution: dict | None, started_at: datetime) -> tuple[datetime, datetime]:
    window = (resolution or {}).get("collection_window") or {}
    start = _parse_bound(window.get("start"))
    end = _parse_bound(window.get("end"))
    if start is None or end is None or start > end:
        end = started_at
        start = end - timedelta(hours=1)
    return start, end


def _parse_bound(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _safe_execution_text(text: str) -> str:
    """Redact secrets from collector errors before they are stored or shown."""
    cleaned = redact_secrets(text or "").redacted_text
    cleaned = cleaned.replace("\n", " ").strip()
    if len(cleaned) > 500:
        return cleaned[:499] + "…"
    return cleaned or "Collection failed"


def _collector_run_id(item: dict) -> uuid.UUID | None:
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    raw = metadata.get("collector_run_id")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None

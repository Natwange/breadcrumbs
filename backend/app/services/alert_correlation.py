"""Alert-to-incident correlation.

Alerts are *signals* from monitoring tools. Incidents are the real-world
problems they represent. This service groups related alerts under a single
open incident when correlation confidence is high enough.

Rules
-----
* Only **open** incidents are considered for attachment — resolved/closed
  incidents are never silently merged into.
* If no candidate exceeds the confidence threshold, a **new** incident is
  created for the alert.
* Every correlation decision is recorded in ``AlertCorrelation`` and audited.
* A provider **issue id** groups many occurrences of the same problem.
  A provider **event id** is one occurrence. Matching an issue id attaches
  the new alert to an open incident; it never drops the alert as a duplicate.
* Issue ids and fingerprints are scoped by organization, provider, and
  project when both sides name a project. A missing id is not a match.
* When two alerts name different issue ids or different reliable fingerprints,
  service name, title similarity, and time proximity are not enough to merge
  them. That conflict dilutes the soft score instead of banning a shared
  incident forever — a later, stronger evidence signal can still clear the
  threshold.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Alert, AlertCorrelation, Incident
from app.services.audit import AUDIT_ALERT_CORRELATED, record_audit

# Incident statuses eligible for correlation (not resolved/closed).
_OPEN_STATUSES = frozenset({"open", "investigating", "identified", "monitoring"})

# Minimum weighted score (0..1) to attach to an existing incident.
_CORRELATION_THRESHOLD = 0.55

# Alerts within this window of an incident are more likely related.
_TIME_WINDOW = timedelta(minutes=30)

_TOKEN_SPLIT = re.compile(r"[^a-z0-9]+")

# Soft (non-identity) weights. Time proximity alone cannot attach an alert;
# see ``_combine_soft_factors``. The largest set that can be present together
# sums to 1.15 (``same_service`` and ``related_service`` are alternatives).
_SOFT_WEIGHTS = {
    "same_organization": 0.15,
    "close_time_window": 0.25,
    "same_service": 0.2,
    "related_service": 0.15,
    "similar_alert_type": 0.15,
    "similar_message": 0.2,
    "same_environment": 0.1,
    "same_region": 0.1,
}

# Floors used when scoped identity agrees. High enough to attach even when
# the title has drifted, and higher for an issue id than for a fingerprint.
_ISSUE_MATCH_SCORE = 0.92
_FINGERPRINT_MATCH_SCORE = 0.84

# Identity disagreement adds this much weight and zero points, which dilutes
# the soft score. 1.15 / (1.15 + 1.2) ≈ 0.49, still under the 0.55 threshold.
# Extra positive weight added by a later step can still reach 0.55, so two
# different issue ids are not permanently forbidden from sharing an incident.
_IDENTITY_CONFLICT_WEIGHT = 1.2

# Top-level raw_payload keys written by Sentry normalization and accepted from
# other providers. Event ids are deliberately absent: they are not group ids.
_ISSUE_ID_KEYS = ("sentry_issue_id", "provider_issue_id", "issue_id")
_EVENT_ID_KEYS = ("sentry_event_id", "event_id")

# Fingerprint parts that show up on many unrelated issues. A fingerprint made
# only of these parts is not strong evidence. ``{{ default }}`` is Sentry's
# placeholder when it used its built-in grouping.
_GENERIC_FINGERPRINT_PARTS = frozenset(
    {
        "{{ default }}",
        "{{default}}",
        "default",
        "*",
        "error",
        "exception",
        "unknown",
        "none",
        "null",
        "n/a",
        "<module>",
        "<unknown>",
    }
)


@dataclass
class AlertSignal:
    """Normalized alert input for correlation.

    Provider identity lives in ``raw_payload`` (issue id, event id,
    fingerprint, project). Webhook normalization and ``POST /alerts`` both
    land there, so the correlator reads one shape.
    """

    organization_id: uuid.UUID
    source: str
    title: str
    description: str | None = None
    alert_type: str | None = None
    service: str | None = None
    environment: str | None = None
    region: str | None = None
    fired_at: datetime | None = None
    raw_payload: dict | None = None

    @classmethod
    def from_payload(
        cls,
        organization_id: uuid.UUID,
        source: str,
        title: str,
        *,
        description: str | None = None,
        fired_at: datetime | None = None,
        raw_payload: dict | None = None,
    ) -> AlertSignal:
        payload = raw_payload or {}
        return cls(
            organization_id=organization_id,
            source=source,
            title=title,
            description=description,
            alert_type=payload.get("alert_type") or payload.get("type"),
            service=payload.get("service") or payload.get("service_name"),
            environment=payload.get("environment") or payload.get("env"),
            region=payload.get("region"),
            fired_at=fired_at,
            raw_payload=payload,
        )


@dataclass
class CorrelationResult:
    alert: Alert
    incident: Incident
    confidence: float
    method: str
    created_incident: bool = False
    factors: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class AlertIdentity:
    """Identity facts copied off one alert.

    ``event_id`` is kept so callers can see it was recognized, and so it is
    never confused with ``issue_id``. Comparison does not use it.
    """

    provider: str
    project_id: str | None
    project_name: str | None
    issue_id: str | None
    event_id: str | None
    fingerprint: tuple[str, ...] | None
    fingerprint_reliable: bool
    issue_fields_conflict: bool


@dataclass(frozen=True)
class IdentityRelation:
    """How two identities compare inside one organization.

    ``kind`` is ``match``, ``conflict``, or ``unknown``. Unknown covers
    missing ids and providers that cannot be compared (Sentry vs Datadog).
    """

    kind: str
    same_issue_id: bool = False
    same_fingerprint: bool = False
    conflicting_issue_id: bool = False
    conflicting_fingerprint: bool = False


class AlertCorrelationService:
    """Correlation engine with explicit soft scoring and scoped identity."""

    def ingest(self, db: Session, signal: AlertSignal) -> CorrelationResult:
        fired_at = signal.fired_at or datetime.now(tz=timezone.utc)

        best_incident, score, factors = self._find_best_open_incident(db, signal, fired_at)

        if best_incident is not None and score >= _CORRELATION_THRESHOLD:
            incident = best_incident
            method = "attached_to_open_incident"
            created = False
            confidence = score
        else:
            incident = self._create_incident(db, signal, fired_at)
            method = "created_new_incident"
            created = True
            confidence = 1.0
            # Keep the rejected candidate's factors (including an identity
            # conflict) so the audit log shows why we declined to attach.
            factors = {"new_incident": 1.0, **factors} if factors else {"new_incident": 1.0}

        correlation_key = self._correlation_key(signal)
        alert = Alert(
            organization_id=signal.organization_id,
            incident_id=incident.id,
            source=signal.source,
            title=signal.title,
            description=signal.description,
            status="firing",
            correlation_key=correlation_key,
            correlation_confidence=confidence,
            fired_at=fired_at,
            raw_payload=signal.raw_payload,
        )
        db.add(alert)
        db.flush()

        correlation = AlertCorrelation(
            organization_id=signal.organization_id,
            alert_id=alert.id,
            incident_id=incident.id,
            correlation_key=correlation_key,
            correlation_confidence=confidence,
            method=method,
        )
        db.add(correlation)

        record_audit(
            db,
            organization_id=signal.organization_id,
            action=AUDIT_ALERT_CORRELATED,
            resource_type="alert",
            resource_id=alert.id,
            metadata={
                "incident_id": str(incident.id),
                "method": method,
                "confidence": confidence,
                "source": signal.source,
                "factors": factors,
            },
        )

        db.commit()
        db.refresh(alert)
        db.refresh(incident)

        return CorrelationResult(
            alert=alert,
            incident=incident,
            confidence=confidence,
            method=method,
            created_incident=created,
            factors=factors,
        )

    def _find_best_open_incident(
        self,
        db: Session,
        signal: AlertSignal,
        fired_at: datetime,
    ) -> tuple[Incident | None, float, dict[str, float]]:
        stmt = (
            select(Incident)
            .where(
                Incident.organization_id == signal.organization_id,
                Incident.status.in_(_OPEN_STATUSES),
            )
            .order_by(Incident.created_at.desc())
        )
        candidates = list(db.scalars(stmt).all())

        best: Incident | None = None
        best_score = 0.0
        best_factors: dict[str, float] = {}
        # A scoped issue/fingerprint match outranks a higher soft score on a
        # different incident. Otherwise a similar title could steal an alert
        # away from the incident that already owns that issue.
        identity_best: Incident | None = None
        identity_rank = 0
        identity_score = -1.0
        identity_factors: dict[str, float] = {}

        for incident in candidates:
            score, factors = self._score_incident(db, signal, incident, fired_at)
            rank = _identity_rank(factors)
            if rank:
                if rank > identity_rank or (rank == identity_rank and score > identity_score):
                    identity_best = incident
                    identity_rank = rank
                    identity_score = score
                    identity_factors = factors
            elif score > best_score:
                best = incident
                best_score = score
                best_factors = factors

        if identity_best is not None:
            return identity_best, identity_score, identity_factors
        return best, best_score, best_factors

    def _score_incident(
        self,
        db: Session,
        signal: AlertSignal,
        incident: Incident,
        fired_at: datetime,
    ) -> tuple[float, dict[str, float]]:
        factors: dict[str, float] = {}

        # Same organization is a hard filter (already applied); weight as 1.0.
        factors["same_organization"] = 1.0

        # Time window: compare against incident start/detect time or sibling alerts.
        ref_time = incident.detected_at or incident.started_at or incident.created_at
        if ref_time is not None:
            if ref_time.tzinfo is None:
                ref_time = ref_time.replace(tzinfo=timezone.utc)
            delta = abs(fired_at - ref_time)
            if delta <= _TIME_WINDOW:
                factors["close_time_window"] = 1.0 - (delta.total_seconds() / _TIME_WINDOW.total_seconds())
            else:
                factors["close_time_window"] = 0.0

        # Service match: incident metadata or existing alerts on the incident.
        incident_service = (incident.metadata_ or {}).get("service")
        if signal.service and incident_service:
            factors["same_service"] = (
                1.0 if signal.service.lower() == str(incident_service).lower() else 0.0
            )
        elif signal.service:
            sibling_services = self._sibling_alert_services(db, incident.id)
            if signal.service.lower() in sibling_services:
                factors["related_service"] = 0.8

        # Alert type similarity against sibling alerts.
        if signal.alert_type:
            sibling_types = self._sibling_alert_types(db, incident.id)
            if signal.alert_type.lower() in sibling_types:
                factors["similar_alert_type"] = 1.0

        # Message/title similarity.
        msg_score = self._message_similarity(signal.title, incident.title)
        if signal.description and incident.description:
            msg_score = max(
                msg_score, self._message_similarity(signal.description, incident.description)
            )
        if msg_score > 0.4:
            factors["similar_message"] = msg_score

        # Environment / region from metadata.
        meta = incident.metadata_ or {}
        if signal.environment and meta.get("environment"):
            factors["same_environment"] = (
                1.0
                if signal.environment.lower() == str(meta["environment"]).lower()
                else 0.0
            )
        if signal.region and meta.get("region"):
            factors["same_region"] = (
                1.0 if signal.region.lower() == str(meta["region"]).lower() else 0.0
            )

        soft_score, soft_weight = self._combine_soft_factors(factors)
        relation = self._relation_to_incident(db, signal, incident)
        factors.update(_identity_factor_values(relation))

        if relation.kind == "match" and relation.same_issue_id:
            # Title drift must not open a second incident for the same issue.
            return max(soft_score, _ISSUE_MATCH_SCORE), factors
        if relation.kind == "match" and relation.same_fingerprint:
            return max(soft_score, _FINGERPRINT_MATCH_SCORE), factors
        if relation.kind == "conflict":
            return _dilute_for_identity_conflict(soft_score, soft_weight), factors
        return soft_score, factors

    @staticmethod
    def _combine_soft_factors(factors: dict[str, float]) -> tuple[float, float]:
        """Return ``(score, total_weight)`` for the non-identity factors.

        Organization is already enforced as a filter. Time proximity alone is
        not enough to merge alerts into unrelated incidents: with no other
        positive factor the score is 0.
        """
        substantive = {
            k: v
            for k, v in factors.items()
            if k not in ("same_organization", "close_time_window") and v > 0
        }
        if not substantive:
            return 0.0, 0.0

        total_weight = sum(_SOFT_WEIGHTS[k] for k in factors)
        score = sum(factors[k] * _SOFT_WEIGHTS.get(k, 0.1) for k in factors) / total_weight
        return min(score, 1.0), total_weight

    def _relation_to_incident(
        self,
        db: Session,
        signal: AlertSignal,
        incident: Incident,
    ) -> IdentityRelation:
        """Compare the new alert with each alert already on the incident.

        One agreeing sibling is enough to match (an incident may later hold
        more than one issue). A sibling with no identity is not a conflict.
        """
        incoming = _identity_from_parts(signal.source, signal.raw_payload or {})
        saw_issue_match = False
        saw_issue_conflict = False
        saw_fingerprint_match = False
        saw_fingerprint_conflict = False
        alerts = db.scalars(select(Alert).where(Alert.incident_id == incident.id)).all()
        for alert in alerts:
            relation = _compare_identities(
                incoming,
                _identity_from_parts(alert.source, alert.raw_payload or {}),
            )
            # Issue-id agreement wins over a fingerprint match on a different
            # sibling. Issue-id conflict blocks attaching through fingerprint
            # alone, so two Sentry issues are not glued together by a coarse
            # fingerprint.
            saw_issue_match = saw_issue_match or relation.same_issue_id
            saw_issue_conflict = saw_issue_conflict or relation.conflicting_issue_id
            saw_fingerprint_match = saw_fingerprint_match or relation.same_fingerprint
            saw_fingerprint_conflict = (
                saw_fingerprint_conflict or relation.conflicting_fingerprint
            )
        if saw_issue_match:
            return IdentityRelation(
                "match",
                same_issue_id=True,
                same_fingerprint=saw_fingerprint_match,
                conflicting_fingerprint=saw_fingerprint_conflict and not saw_fingerprint_match,
            )
        if saw_issue_conflict:
            return IdentityRelation(
                "conflict",
                conflicting_issue_id=True,
                conflicting_fingerprint=saw_fingerprint_conflict,
            )
        if saw_fingerprint_match:
            return IdentityRelation("match", same_fingerprint=True)
        if saw_fingerprint_conflict:
            return IdentityRelation("conflict", conflicting_fingerprint=True)
        return IdentityRelation("unknown")

    def _sibling_alert_services(self, db: Session, incident_id: uuid.UUID) -> set[str]:
        alerts = db.scalars(
            select(Alert).where(Alert.incident_id == incident_id)
        ).all()
        services: set[str] = set()
        for a in alerts:
            payload = a.raw_payload or {}
            svc = payload.get("service") or payload.get("service_name")
            if svc:
                services.add(str(svc).lower())
        return services

    def _sibling_alert_types(self, db: Session, incident_id: uuid.UUID) -> set[str]:
        alerts = db.scalars(
            select(Alert).where(Alert.incident_id == incident_id)
        ).all()
        types: set[str] = set()
        for a in alerts:
            payload = a.raw_payload or {}
            at = payload.get("alert_type") or payload.get("type")
            if at:
                types.add(str(at).lower())
        return types

    @staticmethod
    def _message_similarity(a: str, b: str) -> float:
        return SequenceMatcher(None, a.lower(), b.lower()).ratio()

    @staticmethod
    def _correlation_key(signal: AlertSignal) -> str:
        parts = [
            signal.organization_id.hex,
            (signal.service or "").lower(),
            (signal.alert_type or "").lower(),
            _TOKEN_SPLIT.sub(" ", signal.title.lower()).strip(),
        ]
        digest = hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]
        return f"corr:{digest}"

    def _create_incident(
        self, db: Session, signal: AlertSignal, fired_at: datetime
    ) -> Incident:
        metadata: dict = {}
        if signal.service:
            metadata["service"] = signal.service
        if signal.environment:
            metadata["environment"] = signal.environment
        if signal.region:
            metadata["region"] = signal.region

        incident = Incident(
            organization_id=signal.organization_id,
            title=signal.title,
            description=signal.description,
            status="open",
            detected_at=fired_at,
            metadata_=metadata or None,
        )
        db.add(incident)
        db.flush()
        return incident


def _identity_rank(factors: dict[str, float]) -> int:
    """Prefer an issue-id match over a fingerprint match over soft scoring."""
    if factors.get("same_issue_id") == 1.0:
        return 2
    if factors.get("same_fingerprint") == 1.0:
        return 1
    return 0


def _identity_factor_values(relation: IdentityRelation) -> dict[str, float]:
    factors: dict[str, float] = {}
    if relation.same_issue_id:
        factors["same_issue_id"] = 1.0
    if relation.same_fingerprint:
        factors["same_fingerprint"] = 1.0
    if relation.conflicting_issue_id:
        factors["conflicting_issue_id"] = 1.0
    if relation.conflicting_fingerprint:
        factors["conflicting_fingerprint"] = 1.0
    if relation.kind == "conflict":
        factors["identity_conflict"] = 1.0
    return factors


def _dilute_for_identity_conflict(soft_score: float, soft_weight: float) -> float:
    """Pull a soft score below the attach threshold when identity disagrees.

    The conflict adds weight and zero points. With today's soft weights the
    result stays under ``_CORRELATION_THRESHOLD``. A later evidence signal
    that adds enough positive weight can still clear it — disagreement is
    not a permanent ban.
    """
    if soft_weight <= 0 or soft_score <= 0:
        return 0.0
    return (soft_score * soft_weight) / (soft_weight + _IDENTITY_CONFLICT_WEIGHT)


def _compare_identities(left: AlertIdentity, right: AlertIdentity) -> IdentityRelation:
    """Compare two alerts' issue ids and fingerprints.

    Event ids are ignored on purpose. They name one occurrence, not the
    group, so two different event ids for one issue still match, and two
    equal event ids are not a reason to drop an alert.
    """
    if not left.provider or not right.provider or left.provider != right.provider:
        return IdentityRelation("unknown")

    scope = _project_scope(left, right)
    issue_rel = _issue_relation(left, right, scope)
    fingerprint_rel = _scoped_value_relation(
        left.fingerprint if left.fingerprint_reliable else None,
        right.fingerprint if right.fingerprint_reliable else None,
        scope,
    )

    if issue_rel == "match":
        return IdentityRelation(
            "match",
            same_issue_id=True,
            same_fingerprint=fingerprint_rel == "match",
            conflicting_fingerprint=fingerprint_rel == "conflict",
        )
    if issue_rel == "conflict":
        # A shared fingerprint does not override two different issue ids.
        return IdentityRelation(
            "conflict",
            conflicting_issue_id=True,
            conflicting_fingerprint=fingerprint_rel == "conflict",
        )
    if fingerprint_rel == "match":
        return IdentityRelation("match", same_fingerprint=True)
    if fingerprint_rel == "conflict":
        return IdentityRelation("conflict", conflicting_fingerprint=True)
    return IdentityRelation("unknown")


def _issue_relation(left: AlertIdentity, right: AlertIdentity, scope: str) -> str:
    if left.issue_fields_conflict or right.issue_fields_conflict:
        # The payload names two different issue ids. Don't pick one, and
        # don't let title similarity attach it to an alert that has a real id.
        if (
            left.issue_id
            or right.issue_id
            or (left.issue_fields_conflict and right.issue_fields_conflict)
        ):
            return "conflict"
        return "unknown"
    return _scoped_value_relation(left.issue_id, right.issue_id, scope)


def _scoped_value_relation(left: object, right: object, scope: str) -> str:
    """Match, conflict, or unknown for one identifier inside a project scope.

    Missing values are unknown — ``None`` is never equal to ``None`` here.
    The same value in a different project is a conflict, not a match.
    """
    if left is None or right is None:
        return "unknown"
    if scope != "different" and left == right:
        return "match"
    return "conflict"


def _project_scope(left: AlertIdentity, right: AlertIdentity) -> str:
    """Return ``same``, ``different``, or ``unknown``.

    Project applies when both alerts carry the same kind of project fact.
    Numeric ids win over names. If only one side names a project, scope is
    unknown and an equal issue id may still match.
    """
    if left.project_id and right.project_id:
        return "same" if left.project_id == right.project_id else "different"
    if left.project_name and right.project_name:
        return "same" if left.project_name == right.project_name else "different"
    if left.project_id or left.project_name or right.project_id or right.project_name:
        return "unknown"
    return "same"


def _identity_from_parts(source: str, raw: dict) -> AlertIdentity:
    provider = (source or "").strip().lower()
    if not provider:
        fallback = raw.get("provider")
        provider = fallback.strip().lower() if isinstance(fallback, str) else ""

    issue_ids: list[str] = []
    for key in _ISSUE_ID_KEYS:
        cleaned = _clean_id(raw.get(key))
        if cleaned and cleaned not in issue_ids:
            issue_ids.append(cleaned)
    fingerprint, reliable = _normalize_fingerprint(raw.get("fingerprint"))
    return AlertIdentity(
        provider=provider,
        project_id=_project_id(raw),
        project_name=_project_name(raw),
        issue_id=issue_ids[0] if len(issue_ids) == 1 else None,
        event_id=_first_event_id(raw),
        fingerprint=fingerprint,
        fingerprint_reliable=reliable,
        issue_fields_conflict=len(issue_ids) > 1,
    )


def _first_event_id(raw: dict) -> str | None:
    for key in _EVENT_ID_KEYS:
        cleaned = _clean_id(raw.get(key))
        if cleaned:
            return cleaned
    return None


def _project_id(raw: dict) -> str | None:
    direct = _clean_id(raw.get("project_id"))
    if direct:
        return direct
    project = raw.get("project")
    if isinstance(project, dict):
        return _clean_id(project.get("id"))
    if isinstance(project, int) and not isinstance(project, bool):
        return str(project)
    if isinstance(project, str) and project.strip().isdigit():
        return project.strip()
    return None


def _project_name(raw: dict) -> str | None:
    project = raw.get("project")
    if isinstance(project, dict):
        name = _clean_text(project.get("slug")) or _clean_text(project.get("name"))
        return name.lower() if name else None
    if isinstance(project, str):
        text = project.strip()
        if text and not text.isdigit():
            return text.lower()
    return None


def _normalize_fingerprint(value: object) -> tuple[tuple[str, ...] | None, bool]:
    """Return a canonical fingerprint and whether it is specific enough to trust.

    Lists and ``|``-joined strings compare equal after trimming and lowercasing.
    A fingerprint whose every part is generic (for example Sentry's
    ``{{ default }}``) is not reliable.
    """
    parts: list[str] = []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None, False
        chunks = text.split("|") if "|" in text else [text]
        parts = [chunk.strip() for chunk in chunks if chunk.strip()]
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str):
                text = item.strip()
            elif isinstance(item, int) and not isinstance(item, bool):
                text = str(item)
            else:
                continue
            if text:
                parts.append(text)
    else:
        return None, False

    if not parts:
        return None, False
    canonical = tuple(part.lower() for part in parts)
    reliable = any(part not in _GENERIC_FINGERPRINT_PARTS for part in canonical)
    return canonical, reliable


def _clean_id(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None


def _clean_text(value: object) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None

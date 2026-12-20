"use client";

import { StatusBadge } from "@/components/ui/Primitives";
import type { InvestigationRunDetail } from "@/lib/api";

const OUTCOME_LABELS: Record<string, string> = {
  insufficient_evidence: "Insufficient evidence",
  unconfirmed_hypotheses: "Unconfirmed hypotheses",
  no_supported_hypothesis: "No supported hypothesis",
  verified_root_cause: "Verified root cause",
};

export default function InvestigationFindings({
  run,
}: {
  run: InvestigationRunDetail | null;
}) {
  if (!run) {
    return <p className="muted">No investigation run selected.</p>;
  }

  const steps = run.collection_steps ?? [];
  const exclusions = run.planning_exclusions ?? [];
  const missing = run.missing_evidence ?? [];
  const resolution = run.resolution_context ?? null;
  const affected = resolutionField(resolution, "affected_service");
  const repository = resolutionField(resolution, "repository");
  const release = resolutionField(resolution, "release");
  const outcome = run.diagnostic_outcome
    ? OUTCOME_LABELS[run.diagnostic_outcome] ?? run.diagnostic_outcome
    : null;

  return (
    <div className="stack">
      <div className="card">
        <div className="card-row">
          <strong>Diagnostic outcome</strong>
          {outcome ? <StatusBadge status={run.diagnostic_outcome ?? ""} /> : null}
        </div>
        <p className="muted small">
          {outcome ?? "No diagnostic outcome recorded for this run."}
          {run.reasoning_status ? ` · Reasoning: ${run.reasoning_status}` : ""}
        </p>
      </div>

      <div className="card">
        <strong>Resolved context</strong>
        {resolution ? (
          <ul className="data-list">
            <li>Affected service: {affected}</li>
            <li>Repository: {repository}</li>
            <li>Release: {release}</li>
          </ul>
        ) : (
          <p className="muted small">No resolution context was recorded for this run.</p>
        )}
      </div>

      <div className="card">
        <strong>Collection steps</strong>
        {steps.length === 0 ? (
          <p className="muted small">No collection steps were recorded for this run.</p>
        ) : (
          <ul className="data-list">
            {steps.map((step) => (
              <li key={step.id}>
                <div className="card-row">
                  <span>
                    {step.collector}
                    {step.target_service ? ` · ${step.target_service}` : ""}
                  </span>
                  <StatusBadge status={step.status} />
                </div>
                <p className="muted small">
                  Retrieved {step.evidence_retrieved ?? 0} · Accepted{" "}
                  {step.evidence_accepted ?? 0}
                  {step.status_reason ? ` · ${step.status_reason}` : ""}
                </p>
              </li>
            ))}
          </ul>
        )}
      </div>

      {exclusions.length > 0 && (
        <div className="card">
          <strong>Not included in the plan</strong>
          <ul className="data-list">
            {exclusions.map((item) => (
              <li key={item.collector}>
                <p>
                  {item.collector}: {item.reason}
                </p>
                {item.detail ? <p className="muted small">{item.detail}</p> : null}
              </li>
            ))}
          </ul>
        </div>
      )}

      <div className="card">
        <strong>Missing evidence</strong>
        {missing.length === 0 ? (
          <p className="muted small">No missing-evidence findings were recorded.</p>
        ) : (
          <ul className="data-list">
            {missing.map((item, index) => (
              <li key={`${item.category}-${index}`}>
                <p>
                  {item.category}: {item.description}
                </p>
                {item.rationale ? <p className="muted small">{item.rationale}</p> : null}
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

function resolutionField(
  resolution: Record<string, unknown> | null,
  key: string
): string {
  if (!resolution) return "unresolved";
  const field = resolution[key];
  if (!field || typeof field !== "object") return "unresolved";
  const record = field as { value?: unknown; status?: unknown };
  const status = typeof record.status === "string" ? record.status : "unresolved";
  if (record.value == null || record.value === "") return status;
  return `${String(record.value)} (${status})`;
}

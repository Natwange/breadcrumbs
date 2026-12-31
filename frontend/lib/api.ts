import {
  getOrganizationAbortSignal,
  getOrganizationRequestContext,
  isCurrentRequestContext,
  isLostOrganizationAccess,
  isOrganizationScopedPath,
  notifyOrganizationAccessLost,
  type OrganizationRequestContext,
} from "@/lib/organizationRuntime";
import { getSupabaseClient, isSupabaseConfigured } from "@/lib/supabase";

export const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

export class ApiError extends Error {
  status: number;
  detail: string;

  constructor(status: number, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

export class StaleOrganizationError extends Error {
  constructor() {
    super("Ignored a response from a previous organization or session");
    this.name = "StaleOrganizationError";
  }
}

export class MissingOrganizationContextError extends Error {
  constructor() {
    super("Organization context is not ready");
    this.name = "MissingOrganizationContextError";
  }
}

export function isIgnorableRequestError(error: unknown): boolean {
  if (error instanceof StaleOrganizationError) return true;
  if (error instanceof MissingOrganizationContextError) return true;
  if (error instanceof DOMException && error.name === "AbortError") return true;
  if (error instanceof Error && error.name === "AbortError") return true;
  return false;
}

export interface HealthResponse {
  status: string;
}

export async function fetchHealth(signal?: AbortSignal): Promise<HealthResponse> {
  const response = await fetch(`${API_BASE_URL}/health`, {
    signal,
    cache: "no-store",
  });

  if (!response.ok) {
    throw new Error(`Backend responded with ${response.status}`);
  }

  return (await response.json()) as HealthResponse;
}

function mergeAbortSignals(
  first?: AbortSignal,
  second?: AbortSignal
): AbortSignal | undefined {
  if (!first) return second;
  if (!second) return first;
  if (first.aborted || second.aborted) {
    const aborted = new AbortController();
    aborted.abort();
    return aborted.signal;
  }
  const controller = new AbortController();
  const onAbort = () => controller.abort();
  first.addEventListener("abort", onAbort, { once: true });
  second.addEventListener("abort", onAbort, { once: true });
  return controller.signal;
}

export function captureOrganizationOperation(): OrganizationRequestContext {
  return getOrganizationRequestContext();
}

export async function apiFetch(
  path: string,
  options: RequestInit = {},
  boundContext?: OrganizationRequestContext
): Promise<Response> {
  const started = boundContext ?? getOrganizationRequestContext();
  const scoped = isOrganizationScopedPath(path);
  if (scoped && !started.organizationId) {
    throw new MissingOrganizationContextError();
  }
  if (boundContext && !isCurrentRequestContext(started, scoped)) {
    throw new StaleOrganizationError();
  }

  const headers = new Headers(options.headers);

  if (isSupabaseConfigured) {
    const supabase = getSupabaseClient();
    const {
      data: { session },
    } = await supabase.auth.getSession();
    if (session?.access_token) {
      headers.set("Authorization", `Bearer ${session.access_token}`);
    }
  }

  if (!isCurrentRequestContext(started, scoped)) {
    throw new StaleOrganizationError();
  }

  if (scoped && started.organizationId) {
    headers.set("X-Organization-Id", started.organizationId);
  } else {
    headers.delete("X-Organization-Id");
  }

  if (options.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const signal = mergeAbortSignals(
    options.signal ?? undefined,
    scoped ? getOrganizationAbortSignal() : undefined
  );

  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, {
      ...options,
      headers,
      signal,
      cache: "no-store",
    });
  } catch (error) {
    if (!isCurrentRequestContext(started, scoped)) {
      throw new StaleOrganizationError();
    }
    throw error;
  }

  if (!isCurrentRequestContext(started, scoped)) {
    throw new StaleOrganizationError();
  }

  if (response.status === 403 && scoped) {
    const detail = await readErrorDetail(response.clone());
    if (isLostOrganizationAccess(response.status, detail)) {
      notifyOrganizationAccessLost(detail);
    }
  }

  return response;
}

export interface CurrentUser {
  id: string;
  email: string;
  full_name: string | null;
  organization: {
    id: string;
    name: string;
    slug: string;
    onboarding_status: string;
  };
  role: string;
}

export interface OrganizationAccess {
  id: string;
  name: string;
  slug: string;
  role: string;
}

export interface OrganizationListResponse {
  organizations: OrganizationAccess[];
}

export async function listOrganizations(): Promise<OrganizationAccess[]> {
  const response = await apiFetch("/organizations");
  if (!response.ok) throw await toError(response);
  const body = (await response.json()) as OrganizationListResponse;
  return body.organizations ?? [];
}

export async function fetchCurrentUser(): Promise<CurrentUser> {
  const response = await apiFetch("/auth/me");
  if (!response.ok) throw await toError(response);
  return (await response.json()) as CurrentUser;
}

async function readErrorDetail(response: Response): Promise<string> {
  let detail = `Request failed with ${response.status}`;
  try {
    const body = (await response.json()) as { detail?: string };
    if (body?.detail) detail = body.detail;
  } catch {
    // Non-JSON error body.
  }
  return detail;
}

async function toError(response: Response): Promise<ApiError> {
  return new ApiError(response.status, await readErrorDetail(response));
}

// --- Incidents ----------------------------------------------------------------

export interface Incident {
  id: string;
  title: string;
  description: string | null;
  status: string;
  severity: string | null;
  created_at: string;
}

export async function listIncidents(): Promise<Incident[]> {
  const response = await apiFetch("/incidents");
  if (!response.ok) throw await toError(response);
  return (await response.json()) as Incident[];
}

export async function getIncident(incidentId: string): Promise<Incident> {
  const response = await apiFetch(`/incidents/${incidentId}`);
  if (!response.ok) throw await toError(response);
  return (await response.json()) as Incident;
}

export async function createIncident(
  payload: {
    title: string;
    description?: string;
    severity?: string;
  },
  organizationContext: OrganizationRequestContext = captureOrganizationOperation()
): Promise<Incident> {
  const response = await apiFetch(
    "/incidents",
    {
      method: "POST",
      body: JSON.stringify(payload),
    },
    organizationContext
  );
  if (!response.ok) throw await toError(response);
  return (await response.json()) as Incident;
}

export async function resolveIncident(
  incidentId: string,
  organizationContext: OrganizationRequestContext = captureOrganizationOperation()
): Promise<Incident> {
  const response = await apiFetch(
    `/incidents/${incidentId}/resolve`,
    {
      method: "POST",
    },
    organizationContext
  );
  if (!response.ok) throw await toError(response);
  return (await response.json()) as Incident;
}

// --- Investigation runs -------------------------------------------------------

export interface InvestigationRun {
  id: string;
  incident_id: string | null;
  status: string;
  trigger: string | null;
  summary: string | null;
  started_at: string | null;
  completed_at: string | null;
  evidence_count: number;
  timeline_count: number;
}

export interface CollectionStep {
  id: string;
  step_order: number | null;
  action: string | null;
  collector: string;
  target_service: string | null;
  status: string;
  status_reason: string | null;
  evidence_retrieved: number | null;
  evidence_accepted: number | null;
  started_at: string | null;
  completed_at: string | null;
}

export interface MissingEvidenceItem {
  category: string;
  description: string;
  rationale: string;
}

export interface PlanningExclusion {
  collector: string;
  reason: string;
  detail: string;
}

export interface InvestigationRunDetail extends InvestigationRun {
  executive_summary: string | null;
  reasoning_status: string | null;
  diagnostic_outcome: string | null;
  missing_evidence: MissingEvidenceItem[];
  collection_steps: CollectionStep[];
  planning_exclusions: PlanningExclusion[];
  resolution_context: Record<string, unknown> | null;
  hypothesis: {
    id: string;
    title: string;
    description: string | null;
    status: string;
    confidence: number | null;
  } | null;
  slack_draft: {
    id: string;
    channel: string | null;
    content: string | null;
    status: string;
  } | null;
}

export interface EvidenceItem {
  id: string;
  source: string;
  evidence_type: string;
  title: string | null;
  content: string | null;
  relevance_score: number | null;
  relevance_label: string | null;
  relevance_confidence: string | null;
  relevance_reason: string | null;
  observed_at: string | null;
}

export interface TimelineItem {
  id: string;
  event_time: string | null;
  title: string;
  description: string | null;
  source: string | null;
  event_type: string | null;
}

export interface HypothesisItem {
  id: string;
  title: string;
  description: string | null;
  status: string;
  confidence: number | null;
}

export interface SuggestedActionItem {
  id: string;
  title: string;
  description: string | null;
  action_type: string | null;
  status: string;
  requires_human_approval: boolean;
}

export interface AlertItem {
  id: string;
  source: string;
  title: string;
  description: string | null;
  status: string;
  severity: string | null;
  fired_at: string | null;
}

export interface ImpactItem {
  id: string;
  impact_type: string;
  description: string | null;
  severity: string | null;
  affected_services: Record<string, unknown> | null;
  metrics: Record<string, unknown> | null;
}

export interface PostmortemSummary {
  id: string;
  title: string;
  status: string;
  postmortem_source: string;
  sections: Record<string, unknown> | null;
  created_at: string;
}

export interface IncidentWorkspace {
  incident: Incident;
  alerts: AlertItem[];
  runs: InvestigationRun[];
  run: InvestigationRunDetail | null;
  evidence: EvidenceItem[];
  timeline: TimelineItem[];
  hypotheses: HypothesisItem[];
  suggested_actions: SuggestedActionItem[];
  impacts: ImpactItem[];
  postmortem: PostmortemSummary | null;
}

export async function getIncidentWorkspace(
  incidentId: string,
  runId?: string
): Promise<IncidentWorkspace> {
  const query = runId ? `?run_id=${encodeURIComponent(runId)}` : "";
  const response = await apiFetch(`/api/incidents/${incidentId}/workspace${query}`);
  if (!response.ok) throw await toError(response);
  return (await response.json()) as IncidentWorkspace;
}

export async function startInvestigation(
  incidentId: string,
  organizationContext: OrganizationRequestContext = captureOrganizationOperation()
): Promise<InvestigationRun> {
  const response = await apiFetch(
    `/api/incidents/${incidentId}/investigation-runs`,
    { method: "POST" },
    organizationContext
  );
  if (!response.ok) throw await toError(response);
  return (await response.json()) as InvestigationRun;
}

export async function getInvestigationRun(
  runId: string
): Promise<InvestigationRunDetail> {
  const response = await apiFetch(`/api/investigation-runs/${runId}`);
  if (!response.ok) throw await toError(response);
  return (await response.json()) as InvestigationRunDetail;
}

export const TERMINAL_RUN_STATUSES = ["completed", "failed"] as const;

export function isTerminalRunStatus(status: string): boolean {
  return (TERMINAL_RUN_STATUSES as readonly string[]).includes(status);
}

// --- Knowledge ----------------------------------------------------------------

export interface KnowledgeGraph {
  services: { id: string; name: string; service_type: string | null; description: string | null }[];
  dependencies: {
    id: string;
    upstream_name: string;
    downstream_name: string;
    dependency_type: string | null;
  }[];
  runbooks: { id: string; title: string; content: string | null }[];
}

export interface KnowledgeProposal {
  id: string;
  proposal_type: string;
  status: string;
  confidence: number | null;
  payload: Record<string, unknown> | null;
  created_at: string;
}

export async function getKnowledgeGraph(): Promise<KnowledgeGraph> {
  const response = await apiFetch("/api/knowledge/graph");
  if (!response.ok) throw await toError(response);
  return (await response.json()) as KnowledgeGraph;
}

export async function listKnowledgeProposals(): Promise<KnowledgeProposal[]> {
  const response = await apiFetch("/api/knowledge/proposals");
  if (!response.ok) throw await toError(response);
  return (await response.json()) as KnowledgeProposal[];
}

// --- Integrations -------------------------------------------------------------

export interface IntegrationProvider {
  provider: string;
  configured: boolean;
}

export interface IntegrationsStatus {
  connections: { id: string; provider: string; name: string | null; status: string }[];
  providers: IntegrationProvider[];
}

export async function getIntegrations(): Promise<IntegrationsStatus> {
  const response = await apiFetch("/api/integrations");
  if (!response.ok) throw await toError(response);
  return (await response.json()) as IntegrationsStatus;
}

export async function testGithubIntegration(
  organizationContext: OrganizationRequestContext = captureOrganizationOperation()
): Promise<{ ok: boolean; detail: string }> {
  const response = await apiFetch(
    "/api/integrations/github/test",
    { method: "POST" },
    organizationContext
  );
  if (!response.ok) throw await toError(response);
  return (await response.json()) as { ok: boolean; detail: string };
}

export async function testRenderIntegration(
  organizationContext: OrganizationRequestContext = captureOrganizationOperation()
): Promise<{ ok: boolean; detail: string }> {
  const response = await apiFetch(
    "/api/integrations/render/test",
    { method: "POST" },
    organizationContext
  );
  if (!response.ok) throw await toError(response);
  return (await response.json()) as { ok: boolean; detail: string };
}

// --- Organization settings ----------------------------------------------------

export interface OrganizationSettings {
  id: string;
  timezone: string;
  default_severity: string | null;
  preferences: Record<string, unknown> | null;
  notes: string | null;
}

export interface OrganizationMember {
  id: string;
  user_id: string;
  role: string;
  status: string;
  created_at: string;
}

export async function getOrganizationSettings(): Promise<OrganizationSettings> {
  const response = await apiFetch("/organizations/settings");
  if (!response.ok) throw await toError(response);
  return (await response.json()) as OrganizationSettings;
}

export async function listOrganizationMembers(): Promise<OrganizationMember[]> {
  const response = await apiFetch("/organizations/members");
  if (!response.ok) throw await toError(response);
  return (await response.json()) as OrganizationMember[];
}

// --- Postmortem ---------------------------------------------------------------

export async function generatePostmortem(
  incidentId: string,
  resolutionNotes?: string,
  organizationContext: OrganizationRequestContext = captureOrganizationOperation()
): Promise<PostmortemSummary> {
  const response = await apiFetch(
    `/api/incidents/${incidentId}/postmortem`,
    {
      method: "POST",
      body: JSON.stringify({ resolution_notes: resolutionNotes ?? null }),
    },
    organizationContext
  );
  if (!response.ok) throw await toError(response);
  const body = (await response.json()) as { postmortem: PostmortemSummary };
  return body.postmortem;
}

export interface OrganizationRequestContext {
  userId: string | null;
  organizationId: string | null;
  generation: number;
}

type AccessLostListener = (detail: string) => void;

let userId: string | null = null;
let organizationId: string | null = null;
let generation = 0;
let abortController = new AbortController();
const accessLostListeners = new Set<AccessLostListener>();

const ORGANIZATION_INDEPENDENT_PATHS = new Set([
  "/health",
  "/organizations",
  "/organizations/invitations/accept",
]);

export function pathnameOf(path: string): string {
  return path.split("?")[0] ?? path;
}

export function isOrganizationScopedPath(path: string): boolean {
  return !ORGANIZATION_INDEPENDENT_PATHS.has(pathnameOf(path));
}

export function getOrganizationRequestContext(): OrganizationRequestContext {
  return { userId, organizationId, generation };
}

export function getOrganizationAbortSignal(): AbortSignal {
  return abortController.signal;
}

export function beginOrganizationSession(nextUserId: string): void {
  if (userId === nextUserId) return;
  userId = nextUserId;
  organizationId = null;
  bumpOrganizationGeneration();
}

export function setRuntimeOrganizationId(nextOrganizationId: string | null): void {
  organizationId = nextOrganizationId;
}

export function bumpOrganizationGeneration(): number {
  abortController.abort();
  abortController = new AbortController();
  generation += 1;
  return generation;
}

export function clearOrganizationRuntime(): void {
  userId = null;
  organizationId = null;
  bumpOrganizationGeneration();
}

export function isCurrentRequestContext(
  started: OrganizationRequestContext,
  scoped: boolean
): boolean {
  if (started.generation !== generation || started.userId !== userId) {
    return false;
  }
  if (scoped && started.organizationId !== organizationId) {
    return false;
  }
  return true;
}

export function subscribeOrganizationAccessLost(
  listener: AccessLostListener
): () => void {
  accessLostListeners.add(listener);
  return () => {
    accessLostListeners.delete(listener);
  };
}

export function notifyOrganizationAccessLost(detail: string): void {
  for (const listener of accessLostListeners) {
    listener(detail);
  }
}

export function isLostOrganizationAccess(status: number, detail: string): boolean {
  if (status !== 403) return false;
  const normalized = detail.toLowerCase();
  return (
    normalized.includes("not a member") ||
    normalized.includes("no active organization")
  );
}

export function resetOrganizationRuntimeForTests(): void {
  userId = null;
  organizationId = null;
  generation = 0;
  abortController = new AbortController();
  accessLostListeners.clear();
}

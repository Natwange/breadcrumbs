const STORAGE_PREFIX = "breadcrumbs.orgSelection.";

export function organizationStorageKey(userId: string): string {
  return `${STORAGE_PREFIX}${userId}`;
}

export function readStoredOrganizationId(userId: string): string | null {
  if (typeof window === "undefined") return null;
  try {
    const value = window.sessionStorage.getItem(organizationStorageKey(userId));
    return value && value.trim() ? value : null;
  } catch {
    return null;
  }
}

export function writeStoredOrganizationId(userId: string, organizationId: string): void {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.setItem(organizationStorageKey(userId), organizationId);
  } catch {
    // Storage can be unavailable; selection still works for this page lifetime.
  }
}

export function clearStoredOrganizationId(userId: string): void {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.removeItem(organizationStorageKey(userId));
  } catch {
    // Ignore storage failures during logout or user changes.
  }
}

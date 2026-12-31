import type { OrganizationAccess } from "@/lib/api";

export function chooseInitialOrganizationId(
  organizations: OrganizationAccess[],
  storedOrganizationId: string | null
): string | null {
  if (organizations.length === 0) return null;
  if (
    storedOrganizationId &&
    organizations.some((organization) => organization.id === storedOrganizationId)
  ) {
    return storedOrganizationId;
  }
  return organizations[0]?.id ?? null;
}

export function isSafeWorkspacePath(pathname: string): boolean {
  return pathname === "/dashboard" || pathname === "/incidents";
}

import { describe, expect, it } from "vitest";

import {
  chooseInitialOrganizationId,
  isSafeWorkspacePath,
} from "@/lib/organizationSelection";
import {
  clearStoredOrganizationId,
  organizationStorageKey,
  readStoredOrganizationId,
  writeStoredOrganizationId,
} from "@/lib/organizationStorage";

import { ORG_A, ORG_B } from "./helpers";

describe("organization selection helpers", () => {
  it("selects the first backend organization by default", () => {
    expect(chooseInitialOrganizationId([ORG_A, ORG_B], null)).toBe(ORG_A.id);
  });

  it("restores a saved selection when it is still authorized", () => {
    expect(chooseInitialOrganizationId([ORG_A, ORG_B], ORG_B.id)).toBe(ORG_B.id);
  });

  it("rejects an unauthorized saved selection", () => {
    expect(chooseInitialOrganizationId([ORG_A], ORG_B.id)).toBe(ORG_A.id);
  });

  it("returns null when the user has no organizations", () => {
    expect(chooseInitialOrganizationId([], ORG_A.id)).toBeNull();
  });

  it("treats dashboard and incident listing as safe switch destinations", () => {
    expect(isSafeWorkspacePath("/dashboard")).toBe(true);
    expect(isSafeWorkspacePath("/incidents")).toBe(true);
    expect(isSafeWorkspacePath("/incidents/abc")).toBe(false);
    expect(isSafeWorkspacePath("/knowledge")).toBe(false);
  });
});

describe("organization session storage", () => {
  it("namespaces stored selections by user id and stores only the organization id", () => {
    writeStoredOrganizationId("user-1", ORG_A.id);
    writeStoredOrganizationId("user-2", ORG_B.id);

    expect(organizationStorageKey("user-1")).toBe(
      "breadcrumbs.orgSelection.user-1"
    );
    expect(readStoredOrganizationId("user-1")).toBe(ORG_A.id);
    expect(readStoredOrganizationId("user-2")).toBe(ORG_B.id);
    expect(window.sessionStorage.getItem("breadcrumbs.orgSelection.user-1")).toBe(
      ORG_A.id
    );

    clearStoredOrganizationId("user-1");
    expect(readStoredOrganizationId("user-1")).toBeNull();
    expect(readStoredOrganizationId("user-2")).toBe(ORG_B.id);
  });
});

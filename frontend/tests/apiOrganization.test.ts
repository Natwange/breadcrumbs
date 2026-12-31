import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  apiFetch,
  captureOrganizationOperation,
  createIncident,
  fetchCurrentUser,
  generatePostmortem,
  listIncidents,
  listOrganizations,
  MissingOrganizationContextError,
  resolveIncident,
  startInvestigation,
  StaleOrganizationError,
  testGithubIntegration,
} from "@/lib/api";
import {
  beginOrganizationSession,
  bumpOrganizationGeneration,
  clearOrganizationRuntime,
  resetOrganizationRuntimeForTests,
  setRuntimeOrganizationId,
} from "@/lib/organizationRuntime";

import { deferred, jsonResponse, ORG_A, ORG_B } from "./helpers";

vi.mock("@/lib/supabase", () => ({
  isSupabaseConfigured: true,
  getSupabaseClient: () => ({
    auth: {
      getSession: async () => ({
        data: {
          session: {
            access_token: "test-token",
            user: { id: "user-1" },
          },
        },
      }),
    },
  }),
}));

describe("organization-aware API client", () => {
  beforeEach(() => {
    resetOrganizationRuntimeForTests();
    beginOrganizationSession("user-1");
    setRuntimeOrganizationId(ORG_A.id);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    resetOrganizationRuntimeForTests();
  });

  it("sends the JWT and selected organization header on scoped requests", async () => {
    const fetchMock = vi.fn(async () => jsonResponse([]));
    vi.stubGlobal("fetch", fetchMock);

    await listIncidents();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    const headers = new Headers(init.headers);
    expect(headers.get("Authorization")).toBe("Bearer test-token");
    expect(headers.get("X-Organization-Id")).toBe(ORG_A.id);
  });

  it("does not attach an organization header to organization discovery", async () => {
    const fetchMock = vi.fn(async () =>
      jsonResponse({ organizations: [ORG_A, ORG_B] })
    );
    vi.stubGlobal("fetch", fetchMock);

    await listOrganizations();

    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    const headers = new Headers(init.headers);
    expect(headers.get("Authorization")).toBe("Bearer test-token");
    expect(headers.get("X-Organization-Id")).toBeNull();
  });

  it("does not attach an organization header to invitation acceptance", async () => {
    const fetchMock = vi.fn(async () => jsonResponse({ ok: true }));
    vi.stubGlobal("fetch", fetchMock);

    await apiFetch("/organizations/invitations/accept", {
      method: "POST",
      body: JSON.stringify({ token: "invite-token" }),
    });

    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    const headers = new Headers(init.headers);
    expect(headers.get("X-Organization-Id")).toBeNull();
  });

  it("refuses organization-scoped requests before a context exists", async () => {
    setRuntimeOrganizationId(null);
    await expect(listIncidents()).rejects.toBeInstanceOf(
      MissingOrganizationContextError
    );
  });

  it("binds a mutation to the organization selected when it started", async () => {
    const gate = deferred<Response>();
    const fetchMock = vi.fn(() => gate.promise);
    vi.stubGlobal("fetch", fetchMock);

    const pending = apiFetch("/incidents", {
      method: "POST",
      body: JSON.stringify({ title: "from A" }),
    });
    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledTimes(1);
    });
    setRuntimeOrganizationId(ORG_B.id);
    bumpOrganizationGeneration();
    gate.resolve(jsonResponse({ id: "inc-1" }));

    await expect(pending).rejects.toBeInstanceOf(StaleOrganizationError);
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    const headers = new Headers(init.headers);
    expect(headers.get("X-Organization-Id")).toBe(ORG_A.id);
  });

  it("discards a delayed Organization A response after switching to B", async () => {
    let resolveFetch: ((value: Response) => void) | undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            resolveFetch = resolve;
          })
      )
    );

    const pending = fetchCurrentUser();
    setRuntimeOrganizationId(ORG_B.id);
    bumpOrganizationGeneration();
    resolveFetch?.(
      jsonResponse({
        id: "user-1",
        email: "user-1@example.com",
        full_name: null,
        role: "owner",
        organization: {
          id: ORG_A.id,
          name: ORG_A.name,
          slug: ORG_A.slug,
          onboarding_status: "complete",
        },
      })
    );

    await expect(pending).rejects.toBeInstanceOf(StaleOrganizationError);
  });

  it("discards an A response after switching A to B and back to A", async () => {
    let resolveFetch: ((value: Response) => void) | undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            resolveFetch = resolve;
          })
      )
    );

    const pending = listIncidents();
    setRuntimeOrganizationId(ORG_B.id);
    bumpOrganizationGeneration();
    setRuntimeOrganizationId(ORG_A.id);
    bumpOrganizationGeneration();
    resolveFetch?.(jsonResponse([{ id: "stale-incident" }]));

    await expect(pending).rejects.toBeInstanceOf(StaleOrganizationError);
  });

  it("does not submit a delayed Organization A mutation against Organization B", async () => {
    const fetchMock = vi.fn(async () => jsonResponse({ id: "inc-1" }));
    vi.stubGlobal("fetch", fetchMock);

    const operation = captureOrganizationOperation();
    setRuntimeOrganizationId(ORG_B.id);
    bumpOrganizationGeneration();

    await expect(
      createIncident({ title: "created in A" }, operation)
    ).rejects.toBeInstanceOf(StaleOrganizationError);
    await expect(resolveIncident("inc-a", operation)).rejects.toBeInstanceOf(
      StaleOrganizationError
    );
    await expect(startInvestigation("inc-a", operation)).rejects.toBeInstanceOf(
      StaleOrganizationError
    );
    await expect(
      generatePostmortem("inc-a", undefined, operation)
    ).rejects.toBeInstanceOf(StaleOrganizationError);
    await expect(testGithubIntegration(operation)).rejects.toBeInstanceOf(
      StaleOrganizationError
    );

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not submit a delayed mutation after logout or a session change", async () => {
    const fetchMock = vi.fn(async () => jsonResponse({ id: "inc-1" }));
    vi.stubGlobal("fetch", fetchMock);

    const operation = captureOrganizationOperation();
    clearOrganizationRuntime();
    beginOrganizationSession("user-2");
    setRuntimeOrganizationId(ORG_B.id);

    await expect(
      createIncident({ title: "created in A" }, operation)
    ).rejects.toBeInstanceOf(StaleOrganizationError);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode, useEffect, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  OrganizationProvider,
  useOrganization,
} from "@/components/OrganizationProvider";
import OrganizationSwitcher from "@/components/OrganizationSwitcher";
import RequireOrganization from "@/components/RequireOrganization";
import { listIncidents } from "@/lib/api";
import { resetOrganizationRuntimeForTests } from "@/lib/organizationRuntime";
import {
  readStoredOrganizationId,
  writeStoredOrganizationId,
} from "@/lib/organizationStorage";

import {
  currentUserFor,
  deferred,
  jsonResponse,
  ORG_A,
  ORG_B,
  ORG_C,
} from "./helpers";

const replace = vi.fn();
let pathname = "/dashboard";

const authState = {
  session: {
    user: { id: "user-1", email: "user-1@example.com" },
    access_token: "token-1",
  } as { user: { id: string; email: string }; access_token: string } | null,
  loading: false,
  configured: true,
  signUp: vi.fn(),
  signIn: vi.fn(),
  signOut: vi.fn(),
};

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace, push: vi.fn() }),
  usePathname: () => pathname,
}));

vi.mock("@/components/AuthProvider", () => ({
  useAuth: () => authState,
}));

vi.mock("@/lib/supabase", () => ({
  isSupabaseConfigured: true,
  getSupabaseClient: () => ({
    auth: {
      getSession: async () => ({
        data: {
          session: authState.session
            ? {
                access_token: authState.session.access_token,
                user: authState.session.user,
              }
            : null,
        },
      }),
    },
  }),
}));

function Probe() {
  const {
    status,
    selectedOrganizationId,
    membershipRole,
    organizations,
    error,
    selectOrganization,
    refreshOrganizations,
  } = useOrganization();
  return (
    <div>
      <div data-testid="status">{status}</div>
      <div data-testid="selected">{selectedOrganizationId ?? ""}</div>
      <div data-testid="role">{membershipRole ?? ""}</div>
      <div data-testid="org-ids">
        {organizations.map((organization) => organization.id).join(",")}
      </div>
      <div data-testid="error">{error ?? ""}</div>
      <button type="button" onClick={() => void selectOrganization(ORG_B.id)}>
        Select B
      </button>
      <button type="button" onClick={() => void selectOrganization(ORG_C.id)}>
        Select C
      </button>
      <button type="button" onClick={() => void selectOrganization(ORG_A.id)}>
        Select A
      </button>
      <button type="button" onClick={() => void refreshOrganizations()}>
        Refresh list
      </button>
    </div>
  );
}

function IncidentProbe() {
  const [titles, setTitles] = useState<string[]>([]);
  useEffect(() => {
    let active = true;
    listIncidents()
      .then((incidents) => {
        if (active) setTitles(incidents.map((incident) => incident.title));
      })
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, []);
  return <div data-testid="incidents">{titles.join(",")}</div>;
}

function PollingProbe() {
  useEffect(() => {
    const timer = setInterval(() => {
      void listIncidents().catch(() => undefined);
    }, 20);
    void listIncidents().catch(() => undefined);
    return () => clearInterval(timer);
  }, []);
  return <div data-testid="polling">polling</div>;
}

type Handler = (url: string, init?: RequestInit) => Promise<Response> | Response;

function installFetch(handler: Handler) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    return handler(String(input), init);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function orgHeader(init?: RequestInit): string | null {
  return new Headers(init?.headers).get("X-Organization-Id");
}

function orgById(id: string | null) {
  if (id === ORG_B.id) return ORG_B;
  if (id === ORG_C.id) return ORG_C;
  return ORG_A;
}

function renderWorkspace(children?: React.ReactNode) {
  return render(
    <OrganizationProvider>
      <Probe />
      <RequireOrganization>
        <OrganizationSwitcher />
        {children}
      </RequireOrganization>
    </OrganizationProvider>
  );
}

describe("OrganizationProvider", () => {
  beforeEach(() => {
    resetOrganizationRuntimeForTests();
    window.sessionStorage.clear();
    replace.mockReset();
    pathname = "/dashboard";
    authState.session = {
      user: { id: "user-1", email: "user-1@example.com" },
      access_token: "token-1",
    };
    authState.loading = false;
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    resetOrganizationRuntimeForTests();
  });

  it("initializes a user with one organization", async () => {
    installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        expect(orgHeader(init)).toBeNull();
        return jsonResponse({ organizations: [ORG_A] });
      }
      if (url.endsWith("/auth/me")) {
        expect(orgHeader(init)).toBe(ORG_A.id);
        return jsonResponse(currentUserFor(ORG_A));
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace();

    await waitFor(() => {
      expect(screen.getByTestId("status")).toHaveTextContent("ready");
    });
    expect(screen.getByTestId("selected")).toHaveTextContent(ORG_A.id);
    expect(screen.getByTestId("role")).toHaveTextContent("owner");
    expect(screen.getByLabelText("Switch organization")).toHaveDisplayValue(
      "Alpha Org (selected)"
    );
  });

  it("defaults to the first organization when several are available", async () => {
    installFetch((url) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A, ORG_B] });
      }
      if (url.endsWith("/auth/me")) {
        return jsonResponse(currentUserFor(ORG_A));
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace();

    await waitFor(() => {
      expect(screen.getByTestId("selected")).toHaveTextContent(ORG_A.id);
    });
    expect(screen.getByLabelText("Switch organization")).toBeInTheDocument();
  });

  it("restores a valid saved selection", async () => {
    writeStoredOrganizationId("user-1", ORG_B.id);
    installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A, ORG_B] });
      }
      if (url.endsWith("/auth/me")) {
        expect(orgHeader(init)).toBe(ORG_B.id);
        return jsonResponse(currentUserFor(ORG_B));
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace();

    await waitFor(() => {
      expect(screen.getByTestId("selected")).toHaveTextContent(ORG_B.id);
    });
    expect(screen.getByTestId("role")).toHaveTextContent("member");
  });

  it("rejects an unauthorized saved selection", async () => {
    writeStoredOrganizationId("user-1", ORG_B.id);
    installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A] });
      }
      if (url.endsWith("/auth/me")) {
        expect(orgHeader(init)).toBe(ORG_A.id);
        return jsonResponse(currentUserFor(ORG_A));
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace();

    await waitFor(() => {
      expect(screen.getByTestId("selected")).toHaveTextContent(ORG_A.id);
    });
  });

  it("shows the no-organization-access state for an empty membership list", async () => {
    const fetchMock = installFetch((url) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [] });
      }
      return jsonResponse({ detail: "should not be called" }, 500);
    });

    renderWorkspace(<IncidentProbe />);

    expect(await screen.findByText("No organization access")).toBeInTheDocument();
    expect(
      screen.getByText(/does not currently have access to an organization/)
    ).toBeInTheDocument();
    expect(
      fetchMock.mock.calls.some(([url]) => String(url).includes("/incidents"))
    ).toBe(false);
    expect(
      fetchMock.mock.calls.some(([url]) => String(url).includes("/auth/me"))
    ).toBe(false);
  });

  it("shows an error when organization listing fails", async () => {
    installFetch((url) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ detail: "Listing failed" }, 500);
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace();

    expect(await screen.findByRole("alert")).toHaveTextContent("Listing failed");
    expect(
      screen.getByRole("button", { name: "Refresh organizations" })
    ).toBeInTheDocument();
  });

  it("treats an expired session as an authentication error", async () => {
    installFetch((url) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ detail: "Not authenticated" }, 401);
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Your session expired. Sign in again to continue."
    );
  });

  it("switches organizations, updates the role, and sends the new header", async () => {
    const fetchMock = installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A, ORG_B] });
      }
      if (url.endsWith("/auth/me")) {
        return jsonResponse(currentUserFor(orgById(orgHeader(init))));
      }
      if (url.endsWith("/incidents")) {
        const selected = orgHeader(init);
        return jsonResponse([
          {
            id: "1",
            title: selected === ORG_B.id ? "Beta incident" : "Alpha incident",
          },
        ]);
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace(<IncidentProbe />);

    expect(await screen.findByTestId("incidents")).toHaveTextContent(
      "Alpha incident"
    );

    await userEvent.click(screen.getByRole("button", { name: "Select B" }));

    await waitFor(() => {
      expect(screen.getByTestId("selected")).toHaveTextContent(ORG_B.id);
    });
    expect(screen.getByTestId("role")).toHaveTextContent("member");
    expect(await screen.findByTestId("incidents")).toHaveTextContent(
      "Beta incident"
    );

    const incidentCalls = fetchMock.mock.calls.filter(([url]) =>
      String(url).endsWith("/incidents")
    );
    expect(orgHeader(incidentCalls.at(-1)?.[1])).toBe(ORG_B.id);
  });

  it("clears previous organization data while switching", async () => {
    const switchGate = deferred<Response>();
    installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A, ORG_B] });
      }
      if (url.endsWith("/auth/me")) {
        if (orgHeader(init) === ORG_B.id) return switchGate.promise;
        return jsonResponse(currentUserFor(ORG_A));
      }
      if (url.endsWith("/incidents")) {
        return jsonResponse([{ id: "1", title: "Alpha incident" }]);
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace(<IncidentProbe />);
    expect(await screen.findByTestId("incidents")).toHaveTextContent(
      "Alpha incident"
    );

    await userEvent.click(screen.getByRole("button", { name: "Select B" }));

    expect(await screen.findByText("Switching organization…")).toBeInTheDocument();
    expect(screen.queryByTestId("incidents")).not.toBeInTheDocument();

    switchGate.resolve(jsonResponse(currentUserFor(ORG_B)));
    await waitFor(() => {
      expect(screen.getByTestId("selected")).toHaveTextContent(ORG_B.id);
    });
  });

  it("navigates away from organization-specific resource details when switching", async () => {
    pathname = "/incidents/incident-from-a";
    installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A, ORG_B] });
      }
      if (url.endsWith("/auth/me")) {
        return jsonResponse(currentUserFor(orgById(orgHeader(init))));
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace();
    await waitFor(() => {
      expect(screen.getByTestId("status")).toHaveTextContent("ready");
    });

    await userEvent.click(screen.getByRole("button", { name: "Select B" }));

    await waitFor(() => {
      expect(replace).toHaveBeenCalledWith("/dashboard");
    });
  });

  it("recovers safely when an organization switch fails", async () => {
    installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A, ORG_B] });
      }
      if (url.endsWith("/auth/me")) {
        if (orgHeader(init) === ORG_B.id) {
          return jsonResponse({ detail: "Switch failed" }, 500);
        }
        return jsonResponse(currentUserFor(ORG_A));
      }
      if (url.endsWith("/incidents")) {
        return jsonResponse([{ id: "1", title: "Alpha incident" }]);
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace(<IncidentProbe />);
    expect(await screen.findByTestId("incidents")).toHaveTextContent(
      "Alpha incident"
    );

    await userEvent.click(screen.getByRole("button", { name: "Select B" }));

    await waitFor(() => {
      expect(screen.getByTestId("status")).toHaveTextContent("ready");
    });
    expect(screen.getByTestId("selected")).toHaveTextContent(ORG_A.id);
    expect(screen.getByTestId("selected")).not.toHaveTextContent(ORG_B.id);
    expect(await screen.findByTestId("incidents")).toHaveTextContent(
      "Alpha incident"
    );
    expect(screen.getByTestId("incidents")).not.toHaveTextContent("Beta incident");
  });

  it("ignores a delayed Organization A incident response after switching to B", async () => {
    const delayedA = deferred<Response>();
    let incidentCalls = 0;
    installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A, ORG_B] });
      }
      if (url.endsWith("/auth/me")) {
        return jsonResponse(currentUserFor(orgById(orgHeader(init))));
      }
      if (url.endsWith("/incidents")) {
        incidentCalls += 1;
        if (orgHeader(init) === ORG_A.id && incidentCalls === 1) {
          return delayedA.promise;
        }
        return jsonResponse([{ id: "b", title: "Beta incident" }]);
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace(<IncidentProbe />);
    await waitFor(() => {
      expect(screen.getByTestId("status")).toHaveTextContent("ready");
    });

    await userEvent.click(screen.getByRole("button", { name: "Select B" }));
    expect(await screen.findByTestId("incidents")).toHaveTextContent(
      "Beta incident"
    );

    delayedA.resolve(jsonResponse([{ id: "a", title: "Alpha incident" }]));
    await waitFor(() => {
      expect(screen.getByTestId("incidents")).toHaveTextContent("Beta incident");
    });
    expect(screen.getByTestId("incidents")).not.toHaveTextContent("Alpha incident");
  });

  it("keeps the final organization after A to B to A with outstanding requests", async () => {
    const delayedB = deferred<Response>();
    installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A, ORG_B] });
      }
      if (url.endsWith("/auth/me")) {
        if (orgHeader(init) === ORG_B.id) return delayedB.promise;
        return jsonResponse(currentUserFor(ORG_A));
      }
      if (url.endsWith("/incidents")) {
        return jsonResponse([
          {
            id: "1",
            title:
              orgHeader(init) === ORG_B.id ? "Beta incident" : "Alpha incident",
          },
        ]);
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace(<IncidentProbe />);
    expect(await screen.findByTestId("incidents")).toHaveTextContent(
      "Alpha incident"
    );

    await userEvent.click(screen.getByRole("button", { name: "Select B" }));
    expect(await screen.findByText("Switching organization…")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Select A" }));

    delayedB.resolve(jsonResponse(currentUserFor(ORG_B)));

    await waitFor(() => {
      expect(screen.getByTestId("selected")).toHaveTextContent(ORG_A.id);
    });
    expect(await screen.findByTestId("incidents")).toHaveTextContent(
      "Alpha incident"
    );
    expect(screen.getByTestId("role")).toHaveTextContent("owner");
  });

  it("stops previous investigation polling after switching", async () => {
    const fetchMock = installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A, ORG_B] });
      }
      if (url.endsWith("/auth/me")) {
        return jsonResponse(currentUserFor(orgById(orgHeader(init))));
      }
      if (url.endsWith("/incidents")) {
        return jsonResponse([]);
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace(<PollingProbe />);
    await waitFor(() => {
      expect(screen.getByTestId("polling")).toBeInTheDocument();
    });

    await userEvent.click(screen.getByRole("button", { name: "Select B" }));
    await waitFor(() => {
      expect(screen.getByTestId("selected")).toHaveTextContent(ORG_B.id);
    });

    const callsAfterSwitch = fetchMock.mock.calls.filter(
      ([url, init]) =>
        String(url).endsWith("/incidents") && orgHeader(init) === ORG_A.id
    ).length;

    await new Promise((resolve) => setTimeout(resolve, 80));

    const laterACalls = fetchMock.mock.calls.filter(
      ([url, init]) =>
        String(url).endsWith("/incidents") && orgHeader(init) === ORG_A.id
    ).length;
    expect(laterACalls).toBe(callsAfterSwitch);
  });

  it("does not apply outstanding responses after logout", async () => {
    const delayedIncidents = deferred<Response>();
    installFetch((url) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A] });
      }
      if (url.endsWith("/auth/me")) {
        return jsonResponse(currentUserFor(ORG_A));
      }
      if (url.endsWith("/incidents")) {
        return delayedIncidents.promise;
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    const view = renderWorkspace(<IncidentProbe />);
    await waitFor(() => {
      expect(screen.getByTestId("status")).toHaveTextContent("ready");
    });

    authState.session = null;
    view.rerender(
      <OrganizationProvider>
        <Probe />
        <RequireOrganization>
          <OrganizationSwitcher />
          <IncidentProbe />
        </RequireOrganization>
      </OrganizationProvider>
    );

    delayedIncidents.resolve(
      jsonResponse([{ id: "1", title: "Alpha incident" }])
    );

    await waitFor(() => {
      expect(screen.getByTestId("status")).toHaveTextContent("idle");
    });
    expect(screen.queryByText("Alpha incident")).not.toBeInTheDocument();
    expect(readStoredOrganizationId("user-1")).toBeNull();
  });

  it("does not restore the previous user's organization for a new user", async () => {
    writeStoredOrganizationId("user-1", ORG_B.id);
    installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        const user = authState.session?.user.id;
        return jsonResponse({
          organizations: user === "user-2" ? [ORG_C] : [ORG_A, ORG_B],
        });
      }
      if (url.endsWith("/auth/me")) {
        return jsonResponse(
          currentUserFor(orgById(orgHeader(init)), authState.session?.user.id)
        );
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    const view = renderWorkspace();
    await waitFor(() => {
      expect(screen.getByTestId("selected")).toHaveTextContent(ORG_B.id);
    });

    authState.session = null;
    view.rerender(
      <OrganizationProvider>
        <Probe />
        <RequireOrganization>
          <OrganizationSwitcher />
        </RequireOrganization>
      </OrganizationProvider>
    );
    await waitFor(() => {
      expect(screen.getByTestId("status")).toHaveTextContent("idle");
    });

    authState.session = {
      user: { id: "user-2", email: "user-2@example.com" },
      access_token: "token-2",
    };
    view.rerender(
      <OrganizationProvider>
        <Probe />
        <RequireOrganization>
          <OrganizationSwitcher />
        </RequireOrganization>
      </OrganizationProvider>
    );

    await waitFor(() => {
      expect(screen.getByTestId("selected")).toHaveTextContent(ORG_C.id);
    });
    expect(readStoredOrganizationId("user-2")).toBe(ORG_C.id);
    expect(screen.getByTestId("selected")).not.toHaveTextContent(ORG_B.id);
  });

  it("detects a removed membership and selects another authorized organization", async () => {
    let membershipRemoved = false;
    installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({
          organizations: membershipRemoved ? [ORG_B] : [ORG_A, ORG_B],
        });
      }
      if (url.endsWith("/auth/me")) {
        return jsonResponse(currentUserFor(orgById(orgHeader(init))));
      }
      if (url.endsWith("/incidents")) {
        if (!membershipRemoved && orgHeader(init) === ORG_A.id) {
          membershipRemoved = true;
          return jsonResponse(
            { detail: "Not a member of the requested organization" },
            403
          );
        }
        return jsonResponse([{ id: "b", title: "Beta incident" }]);
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace(<IncidentProbe />);

    await waitFor(() => {
      expect(screen.getByTestId("selected")).toHaveTextContent(ORG_B.id);
    });
    expect(screen.getByTestId("org-ids")).toHaveTextContent(ORG_B.id);
    expect(screen.getByTestId("org-ids")).not.toHaveTextContent(ORG_A.id);
    expect(await screen.findByTestId("incidents")).toHaveTextContent(
      "Beta incident"
    );
  });

  it("does not switch organizations after an ordinary permission denial", async () => {
    installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A, ORG_B] });
      }
      if (url.endsWith("/auth/me")) {
        return jsonResponse(currentUserFor(orgById(orgHeader(init))));
      }
      if (url.endsWith("/incidents")) {
        return jsonResponse({ detail: "Insufficient permissions" }, 403);
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace(<IncidentProbe />);

    await waitFor(() => {
      expect(screen.getByTestId("status")).toHaveTextContent("ready");
    });
    expect(screen.getByTestId("selected")).toHaveTextContent(ORG_A.id);
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(screen.getByTestId("selected")).toHaveTextContent(ORG_A.id);
    expect(screen.getByTestId("role")).toHaveTextContent("owner");
  });

  it("lands on the last organization during rapid repeated switching", async () => {
    const gates = {
      [ORG_B.id]: deferred<Response>(),
      [ORG_C.id]: deferred<Response>(),
    };
    installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A, ORG_B, ORG_C] });
      }
      if (url.endsWith("/auth/me")) {
        const selected = orgHeader(init);
        if (selected === ORG_B.id) return gates[ORG_B.id].promise;
        if (selected === ORG_C.id) return gates[ORG_C.id].promise;
        return jsonResponse(currentUserFor(ORG_A));
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    renderWorkspace();
    await waitFor(() => {
      expect(screen.getByTestId("status")).toHaveTextContent("ready");
    });

    await userEvent.click(screen.getByRole("button", { name: "Select B" }));
    await userEvent.click(screen.getByRole("button", { name: "Select C" }));
    gates[ORG_B.id].resolve(jsonResponse(currentUserFor(ORG_B)));
    gates[ORG_C.id].resolve(jsonResponse(currentUserFor(ORG_C)));

    await waitFor(() => {
      expect(screen.getByTestId("selected")).toHaveTextContent(ORG_C.id);
    });
    expect(screen.getByTestId("role")).toHaveTextContent("viewer");
  });

  it("keeps a stable organization selection under React Strict Mode remounts", async () => {
    const fetchMock = installFetch((url, init) => {
      if (url.endsWith("/organizations")) {
        return jsonResponse({ organizations: [ORG_A, ORG_B] });
      }
      if (url.endsWith("/auth/me")) {
        return jsonResponse(currentUserFor(orgById(orgHeader(init))));
      }
      return jsonResponse({ detail: "unexpected" }, 500);
    });

    render(
      <StrictMode>
        <OrganizationProvider>
          <Probe />
          <RequireOrganization>
            <OrganizationSwitcher />
          </RequireOrganization>
        </OrganizationProvider>
      </StrictMode>
    );

    await waitFor(() => {
      expect(screen.getByTestId("status")).toHaveTextContent("ready");
    });
    expect(screen.getByTestId("selected")).toHaveTextContent(ORG_A.id);

    await userEvent.click(screen.getByRole("button", { name: "Select B" }));
    await waitFor(() => {
      expect(screen.getByTestId("selected")).toHaveTextContent(ORG_B.id);
    });

    const organizationCalls = fetchMock.mock.calls.filter(([url]) =>
      String(url).endsWith("/organizations")
    );
    expect(organizationCalls.length).toBeGreaterThan(0);
    expect(screen.getByTestId("selected")).toHaveTextContent(ORG_B.id);
    expect(screen.getByTestId("role")).toHaveTextContent("member");
  });
});

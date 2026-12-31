import type { CurrentUser, OrganizationAccess } from "@/lib/api";

export const ORG_A: OrganizationAccess = {
  id: "11111111-1111-1111-1111-111111111111",
  name: "Alpha Org",
  slug: "alpha",
  role: "owner",
};

export const ORG_B: OrganizationAccess = {
  id: "22222222-2222-2222-2222-222222222222",
  name: "Beta Org",
  slug: "beta",
  role: "member",
};

export const ORG_C: OrganizationAccess = {
  id: "33333333-3333-3333-3333-333333333333",
  name: "Gamma Org",
  slug: "gamma",
  role: "viewer",
};

export function currentUserFor(
  organization: OrganizationAccess,
  userId = "user-1"
): CurrentUser {
  return {
    id: userId,
    email: `${userId}@example.com`,
    full_name: null,
    role: organization.role,
    organization: {
      id: organization.id,
      name: organization.name,
      slug: organization.slug,
      onboarding_status: "complete",
    },
  };
}

export function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

export function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

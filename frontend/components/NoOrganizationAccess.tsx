"use client";

import { useAuth } from "@/components/AuthProvider";
import { useOrganization } from "@/components/OrganizationProvider";

export default function NoOrganizationAccess() {
  const { session, signOut } = useAuth();
  const { refreshOrganizations, error } = useOrganization();

  return (
    <main className="page">
      <section className="card stack">
        <h1 className="page-title">No organization access</h1>
        <p className="muted">
          You are signed in
          {session?.user.email ? ` as ${session.user.email}` : ""}, but this
          account does not currently have access to an organization.
        </p>
        {error && <p className="error-text">{error}</p>}
        <div className="card-row">
          <button
            type="button"
            className="btn"
            onClick={() => {
              void refreshOrganizations();
            }}
          >
            Refresh organizations
          </button>
          <button type="button" className="btn btn-ghost" onClick={() => signOut()}>
            Sign out
          </button>
        </div>
      </section>
    </main>
  );
}

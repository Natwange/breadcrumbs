"use client";

import { useAuth } from "@/components/AuthProvider";
import { useOrganization } from "@/components/OrganizationProvider";
import NoOrganizationAccess from "@/components/NoOrganizationAccess";
import { ErrorBanner, LoadingCard } from "@/components/ui/Primitives";

export default function RequireOrganization({
  children,
}: {
  children: React.ReactNode;
}) {
  const { signOut } = useAuth();
  const { status, error, refreshOrganizations, generation, selectedOrganizationId } =
    useOrganization();

  if (status === "idle" || status === "initializing") {
    return (
      <main className="page">
        <LoadingCard message="Loading organizations…" />
      </main>
    );
  }

  if (status === "empty") {
    return <NoOrganizationAccess />;
  }

  if (status === "error") {
    return (
      <main className="page">
        <ErrorBanner message={error ?? "Failed to load organizations"} />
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
      </main>
    );
  }

  if (status === "switching" || !selectedOrganizationId) {
    return (
      <main className="page">
        <LoadingCard message="Switching organization…" />
      </main>
    );
  }

  return <div key={`${generation}:${selectedOrganizationId}`}>{children}</div>;
}

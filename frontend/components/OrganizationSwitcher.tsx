"use client";

import { useOrganization } from "@/components/OrganizationProvider";

export default function OrganizationSwitcher() {
  const {
    organizations,
    selectedOrganization,
    selectedOrganizationId,
    membershipRole,
    status,
    error,
    selectOrganization,
    refreshOrganizations,
  } = useOrganization();

  const disabled = status === "switching" || status === "initializing";

  return (
    <div className="org-switcher">
      <label className="field" htmlFor="organization-switcher">
        <span className="field-label">Organization</span>
        <select
          id="organization-switcher"
          className="input"
          value={selectedOrganizationId ?? ""}
          disabled={disabled || organizations.length === 0}
          aria-label="Switch organization"
          onChange={(event) => {
            const nextId = event.target.value;
            if (nextId) void selectOrganization(nextId);
          }}
        >
          {organizations.length === 0 ? (
            <option value="">No organizations</option>
          ) : (
            organizations.map((organization) => (
              <option key={organization.id} value={organization.id}>
                {organization.id === selectedOrganizationId
                  ? `${organization.name} (selected)`
                  : organization.name}
              </option>
            ))
          )}
        </select>
      </label>
      <p className="muted small org-switcher-meta">
        {status === "switching"
          ? "Switching organization…"
          : selectedOrganization
            ? `${selectedOrganization.name} · ${membershipRole ?? "member"}`
            : "No organization selected"}
      </p>
      {error && status !== "ready" && (
        <p className="error-text small" role="alert">
          {error}
        </p>
      )}
      {status === "error" && (
        <button
          type="button"
          className="btn btn-ghost"
          onClick={() => {
            void refreshOrganizations();
          }}
        >
          Retry
        </button>
      )}
    </div>
  );
}

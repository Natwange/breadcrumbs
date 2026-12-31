"use client";

import { usePathname, useRouter } from "next/navigation";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import { useAuth } from "@/components/AuthProvider";
import {
  ApiError,
  fetchCurrentUser,
  isIgnorableRequestError,
  listOrganizations,
  type CurrentUser,
  type OrganizationAccess,
} from "@/lib/api";
import {
  beginOrganizationSession,
  bumpOrganizationGeneration,
  clearOrganizationRuntime,
  getOrganizationRequestContext,
  setRuntimeOrganizationId,
  subscribeOrganizationAccessLost,
} from "@/lib/organizationRuntime";
import {
  chooseInitialOrganizationId,
  isSafeWorkspacePath,
} from "@/lib/organizationSelection";
import {
  clearStoredOrganizationId,
  readStoredOrganizationId,
  writeStoredOrganizationId,
} from "@/lib/organizationStorage";

export type OrganizationStatus =
  | "idle"
  | "initializing"
  | "ready"
  | "switching"
  | "empty"
  | "error";

interface OrganizationContextValue {
  organizations: OrganizationAccess[];
  selectedOrganizationId: string | null;
  selectedOrganization: OrganizationAccess | null;
  currentUser: CurrentUser | null;
  membershipRole: string | null;
  status: OrganizationStatus;
  error: string | null;
  generation: number;
  selectOrganization: (organizationId: string) => Promise<void>;
  refreshOrganizations: () => Promise<void>;
}

const OrganizationContext = createContext<OrganizationContextValue | undefined>(
  undefined
);

function errorMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiError) return error.detail;
  if (error instanceof Error) return error.message;
  return fallback;
}

export function OrganizationProvider({ children }: { children: React.ReactNode }) {
  const { session, loading: authLoading } = useAuth();
  const router = useRouter();
  const pathname = usePathname();

  const [organizations, setOrganizations] = useState<OrganizationAccess[]>([]);
  const [selectedOrganizationId, setSelectedOrganizationId] = useState<string | null>(
    null
  );
  const [currentUser, setCurrentUser] = useState<CurrentUser | null>(null);
  const [status, setStatus] = useState<OrganizationStatus>("idle");
  const [error, setError] = useState<string | null>(null);
  const [generation, setGeneration] = useState(0);

  const userId = session?.user.id ?? null;
  const userIdRef = useRef<string | null>(null);
  const organizationsRef = useRef<OrganizationAccess[]>([]);
  const selectedIdRef = useRef<string | null>(null);
  const statusRef = useRef<OrganizationStatus>("idle");
  const recoveringRef = useRef(false);
  const initUserRef = useRef<string | null>(null);

  organizationsRef.current = organizations;
  selectedIdRef.current = selectedOrganizationId;
  statusRef.current = status;

  const applyGeneration = useCallback(() => {
    setGeneration(getOrganizationRequestContext().generation);
  }, []);

  const resetState = useCallback((nextStatus: OrganizationStatus) => {
    setOrganizations([]);
    setSelectedOrganizationId(null);
    setCurrentUser(null);
    setError(null);
    setStatus(nextStatus);
    applyGeneration();
  }, [applyGeneration]);

  const activateOrganization = useCallback(
    async (
      nextUserId: string,
      organizationId: string,
      available: OrganizationAccess[],
      nextStatus: OrganizationStatus
    ) => {
      const startedGeneration = getOrganizationRequestContext().generation;
      setRuntimeOrganizationId(organizationId);
      const me = await fetchCurrentUser();
      if (
        getOrganizationRequestContext().generation !== startedGeneration ||
        userIdRef.current !== nextUserId
      ) {
        return false;
      }
      if (me.organization.id !== organizationId) {
        throw new Error("Organization context did not match the selected organization");
      }
      const listed = available.find((organization) => organization.id === organizationId);
      setOrganizations(available);
      setSelectedOrganizationId(organizationId);
      setCurrentUser(me);
      setError(null);
      setStatus(nextStatus);
      writeStoredOrganizationId(nextUserId, organizationId);
      applyGeneration();
      if (listed && listed.role !== me.role) {
        setOrganizations(
          available.map((organization) =>
            organization.id === organizationId
              ? { ...organization, role: me.role }
              : organization
          )
        );
      }
      return true;
    },
    [applyGeneration]
  );

  const recoverAccess = useCallback(
    async (nextUserId: string) => {
      if (recoveringRef.current) return;
      recoveringRef.current = true;
      try {
        bumpOrganizationGeneration();
        applyGeneration();
        setSelectedOrganizationId(null);
        setCurrentUser(null);
        setStatus("switching");
        setRuntimeOrganizationId(null);

        const available = await listOrganizations();
        if (userIdRef.current !== nextUserId) return;
        setOrganizations(available);

        const nextId = chooseInitialOrganizationId(
          available,
          readStoredOrganizationId(nextUserId)
        );
        if (!nextId) {
          clearStoredOrganizationId(nextUserId);
          setStatus("empty");
          setError(null);
          return;
        }
        await activateOrganization(nextUserId, nextId, available, "ready");
      } catch (err) {
        if (isIgnorableRequestError(err) || userIdRef.current !== nextUserId) return;
        setStatus("error");
        setError(errorMessage(err, "Failed to recover organization access"));
      } finally {
        recoveringRef.current = false;
      }
    },
    [activateOrganization, applyGeneration]
  );

  const initialize = useCallback(
    async (nextUserId: string) => {
      beginOrganizationSession(nextUserId);
      bumpOrganizationGeneration();
      applyGeneration();
      setStatus("initializing");
      setError(null);
      setOrganizations([]);
      setSelectedOrganizationId(null);
      setCurrentUser(null);
      setRuntimeOrganizationId(null);

      try {
        const available = await listOrganizations();
        if (userIdRef.current !== nextUserId) return;
        setOrganizations(available);

        const nextId = chooseInitialOrganizationId(
          available,
          readStoredOrganizationId(nextUserId)
        );
        if (!nextId) {
          clearStoredOrganizationId(nextUserId);
          setStatus("empty");
          return;
        }

        await activateOrganization(nextUserId, nextId, available, "ready");
      } catch (err) {
        if (isIgnorableRequestError(err) || userIdRef.current !== nextUserId) return;
        if (err instanceof ApiError && err.status === 401) {
          setStatus("error");
          setError("Your session expired. Sign in again to continue.");
          return;
        }
        if (err instanceof ApiError && err.status === 403) {
          await recoverAccess(nextUserId);
          return;
        }
        setStatus("error");
        setError(errorMessage(err, "Failed to load organizations"));
      }
    },
    [activateOrganization, applyGeneration, recoverAccess]
  );

  useEffect(() => {
    if (authLoading) return;

    const previousUserId = userIdRef.current;
    if (!userId) {
      if (previousUserId) {
        clearStoredOrganizationId(previousUserId);
      }
      userIdRef.current = null;
      initUserRef.current = null;
      clearOrganizationRuntime();
      resetState("idle");
      return;
    }

    if (previousUserId && previousUserId !== userId) {
      clearStoredOrganizationId(previousUserId);
      clearOrganizationRuntime();
    }

    userIdRef.current = userId;
    if (initUserRef.current === userId) {
      return;
    }
    initUserRef.current = userId;
    void initialize(userId);
  }, [authLoading, userId, initialize, resetState]);

  useEffect(() => {
    return subscribeOrganizationAccessLost(() => {
      const currentUserId = userIdRef.current;
      if (!currentUserId) return;
      if (statusRef.current === "initializing" || statusRef.current === "switching") {
        return;
      }
      void recoverAccess(currentUserId);
    });
  }, [recoverAccess]);

  const selectOrganization = useCallback(
    async (organizationId: string) => {
      const currentUserId = userIdRef.current;
      if (!currentUserId) return;
      if (organizationId === selectedIdRef.current && statusRef.current === "ready") {
        return;
      }
      const available = organizationsRef.current;
      if (!available.some((organization) => organization.id === organizationId)) {
        setError("That organization is not available for this account.");
        return;
      }

      bumpOrganizationGeneration();
      applyGeneration();
      setStatus("switching");
      setError(null);
      setSelectedOrganizationId(null);
      setCurrentUser(null);
      setRuntimeOrganizationId(organizationId);

      if (!isSafeWorkspacePath(pathname)) {
        router.replace("/dashboard");
      }

      try {
        const activated = await activateOrganization(
          currentUserId,
          organizationId,
          available,
          "ready"
        );
        if (!activated) return;
      } catch (err) {
        if (isIgnorableRequestError(err) || userIdRef.current !== currentUserId) {
          return;
        }
        await recoverAccess(currentUserId);
        if (statusRef.current !== "ready" && statusRef.current !== "empty") {
          setError(errorMessage(err, "Failed to switch organization"));
        }
      }
    },
    [activateOrganization, applyGeneration, pathname, recoverAccess, router]
  );

  const refreshOrganizations = useCallback(async () => {
    const currentUserId = userIdRef.current;
    if (!currentUserId) return;
    try {
      const available = await listOrganizations();
      if (userIdRef.current !== currentUserId) return;
      setOrganizations(available);
      const selectedId = selectedIdRef.current;
      if (available.length === 0) {
        bumpOrganizationGeneration();
        applyGeneration();
        setRuntimeOrganizationId(null);
        setSelectedOrganizationId(null);
        setCurrentUser(null);
        clearStoredOrganizationId(currentUserId);
        setStatus("empty");
        setError(null);
        return;
      }
      if (selectedId && available.some((organization) => organization.id === selectedId)) {
        const match = available.find((organization) => organization.id === selectedId);
        setCurrentUser((current) =>
          current && match ? { ...current, role: match.role } : current
        );
        setStatus("ready");
        setError(null);
        return;
      }
      await recoverAccess(currentUserId);
    } catch (err) {
      if (isIgnorableRequestError(err) || userIdRef.current !== currentUserId) return;
      setStatus("error");
      setError(errorMessage(err, "Failed to refresh organizations"));
    }
  }, [applyGeneration, recoverAccess]);

  const selectedOrganization = useMemo(() => {
    if (!selectedOrganizationId) return null;
    return (
      organizations.find((organization) => organization.id === selectedOrganizationId) ??
      null
    );
  }, [organizations, selectedOrganizationId]);

  const value = useMemo<OrganizationContextValue>(
    () => ({
      organizations,
      selectedOrganizationId,
      selectedOrganization,
      currentUser,
      membershipRole: currentUser?.role ?? selectedOrganization?.role ?? null,
      status,
      error,
      generation,
      selectOrganization,
      refreshOrganizations,
    }),
    [
      organizations,
      selectedOrganizationId,
      selectedOrganization,
      currentUser,
      status,
      error,
      generation,
      selectOrganization,
      refreshOrganizations,
    ]
  );

  return (
    <OrganizationContext.Provider value={value}>
      {children}
    </OrganizationContext.Provider>
  );
}

export function useOrganization(): OrganizationContextValue {
  const ctx = useContext(OrganizationContext);
  if (ctx === undefined) {
    throw new Error("useOrganization must be used within an OrganizationProvider");
  }
  return ctx;
}

import RequireAuth from "@/components/RequireAuth";
import RequireOrganization from "@/components/RequireOrganization";
import WorkspaceShell from "@/components/workspace/WorkspaceShell";

export default function WorkspaceLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <RequireAuth>
      <RequireOrganization>
        <WorkspaceShell>{children}</WorkspaceShell>
      </RequireOrganization>
    </RequireAuth>
  );
}

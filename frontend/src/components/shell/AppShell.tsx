import { useQueryClient } from "@tanstack/react-query";
import { Outlet } from "react-router";
import { SignOutButton } from "../../auth/SignOutButton";
import { useOptionalHouseholdId } from "../../households/HouseholdContext";
import { HouseholdSwitcher } from "../../households/HouseholdSwitcher";
import { Nav } from "./Nav";
import { PanelProvider, usePanelSections } from "./PanelContext";
import { SidePanel } from "./SidePanel";

function PagePanel() {
  return <SidePanel sections={usePanelSections()} />;
}

export function AppShell() {
  const queryClient = useQueryClient();
  const householdId = useOptionalHouseholdId();
  const user = queryClient.getQueryData<{ email: string; display_name: string }>([
    "auth",
    "me",
  ]);

  return (
    <PanelProvider>
      <div className="min-h-dvh lg:grid lg:grid-cols-[auto_minmax(0,1fr)_auto]">
        <div className="border-b border-border bg-surface lg:w-56 lg:border-r lg:border-b-0">
          <header className="border-b border-border px-4 py-3">
            <p className="font-medium">{user?.display_name ?? "Duckets"}</p>
            {user?.email ? (
              <p className="mt-1 break-all text-xs text-muted">{user.email}</p>
            ) : null}
            <SignOutButton />
          </header>
          {householdId ? <HouseholdSwitcher /> : null}
          <Nav />
        </div>
        <main className="min-w-0 p-6 lg:p-8">
          <Outlet />
        </main>
        <PagePanel />
      </div>
    </PanelProvider>
  );
}

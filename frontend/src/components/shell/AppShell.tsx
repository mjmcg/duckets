import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useNavigate } from "react-router";
import { Outlet } from "react-router";
import { api, discardPendingConfirmation } from "../../api/client";
import { authErrorMessage } from "../../auth/messages";
import { HouseholdSwitcher } from "../../households/HouseholdSwitcher";
import { Nav } from "./Nav";
import { PanelProvider, usePanelSections } from "./PanelContext";
import { SidePanel } from "./SidePanel";

function PagePanel() {
  return <SidePanel sections={usePanelSections()} />;
}

export function AppShell() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [signOutError, setSignOutError] = useState<string | null>(null);
  const [signingOut, setSigningOut] = useState(false);
  const user = queryClient.getQueryData<{ email: string; display_name: string }>([
    "auth",
    "me",
  ]);

  async function signOut() {
    if (signingOut) return;
    setSigningOut(true);
    setSignOutError(null);
    try {
      await api.send<void>("POST", "/api/auth/sign-out");
      discardPendingConfirmation();
      window.dispatchEvent(new CustomEvent("duckets:signed-out"));
      queryClient.clear();
      navigate("/sign-in", { replace: true });
    } catch (caught) {
      setSignOutError(authErrorMessage(caught));
    } finally {
      setSigningOut(false);
    }
  }

  return (
    <PanelProvider>
      <div className="min-h-dvh lg:grid lg:grid-cols-[auto_minmax(0,1fr)_auto]">
        <div className="border-b border-border bg-surface lg:w-56 lg:border-r lg:border-b-0">
          <header className="border-b border-border px-4 py-3">
            <p className="font-medium">{user?.display_name ?? "Duckets"}</p>
            {user?.email ? (
              <p className="mt-1 break-all text-xs text-muted">{user.email}</p>
            ) : null}
            <button
              className="mt-2 text-sm font-medium text-muted underline disabled:opacity-60"
              disabled={signingOut}
              type="button"
              onClick={() => void signOut()}
            >
              {signingOut ? "Signing out…" : "Sign out"}
            </button>
            {signOutError ? (
              <p className="mt-2 text-xs font-medium" role="alert">
                {signOutError}
              </p>
            ) : null}
          </header>
          <HouseholdSwitcher />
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

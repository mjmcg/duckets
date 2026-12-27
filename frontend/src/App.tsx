import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useEffect, useState, type ReactNode } from "react";
import { BrowserRouter, Navigate, Outlet, Route, Routes, useParams } from "react-router";
import { AcceptInvite } from "./auth/AcceptInvite";
import { AuthGate, useAuth } from "./auth/AuthGate";
import { isDecodablePath } from "./auth/navigation";
import { ResetSignIn } from "./auth/ResetSignIn";
import { SignIn } from "./auth/SignIn";
import { SignOutProvider } from "./auth/SignOutButton";
import { Setup } from "./auth/Setup";
import { ApiError, pageNavigation } from "./api/client";
import { AppShell } from "./components/shell/AppShell";
import {
  HouseholdLayout,
  householdPath,
  useCanImport,
  useHouseholdId,
} from "./households/HouseholdContext";
import { AdminUsers } from "./pages/AdminUsers";
import { CheckAccounts } from "./pages/CheckAccounts";
import { ChooseHousehold } from "./pages/ChooseHousehold";
import { CreateHousehold } from "./pages/CreateHousehold";
import { Imports } from "./pages/Imports";
import { MySecurity } from "./pages/MySecurity";
import { PeopleAccess } from "./pages/PeopleAccess";
import { Placeholder } from "./pages/Placeholder";
import { HouseholdLog, InstallLog } from "./pages/SecurityLog";
import { Settings } from "./pages/Settings";
import { Appearance } from "./pages/settings/Appearance";
import { DataSources, MarketData } from "./pages/settings/Connections";
import { General } from "./pages/settings/General";
import { HouseholdPage } from "./pages/settings/HouseholdPage";

type Props = {
  queryClient?: QueryClient;
};

export function App({ queryClient: suppliedQueryClient }: Props = {}) {
  if (!isDecodablePath(window.location.pathname)) {
    window.history.replaceState({}, "", "/");
  }

  const [queryClient] = useState(
    () =>
      new QueryClient({
        defaultOptions: {
          queries: {
            retry: (failureCount, error) =>
              !(
                error instanceof ApiError &&
                (error.status === 401 || error.status === 403)
              ) && failureCount < 1,
          },
        },
      }),
  );
  const client = suppliedQueryClient ?? queryClient;

  return (
    <QueryClientProvider client={client}>
      <BrowserRouter>
        <SignOutProvider>
          <AuthGate>
            <Routes>
              <Route path="/setup" element={<Setup />} />
              <Route path="/sign-in" element={<SignIn />} />
              <Route path="/invite/:token" element={<InviteRoute />} />
              <Route path="/reset/:token" element={<ResetSignIn />} />
              <Route element={<AppShell />}>
                <Route path="/" element={<ChooseHousehold />} />
                <Route element={<Settings />}>
                  <Route path="/settings/*" element={<Appearance />} />
                  <Route path="/households/new" element={<CreateHousehold />} />
                  <Route path="/me/security" element={<MySecurity />} />
                  <Route
                    path="/admin/users"
                    element={
                      <AdminRoute>
                        <AdminUsers />
                      </AdminRoute>
                    }
                  />
                  <Route
                    path="/admin/log"
                    element={
                      <AdminRoute>
                        <InstallLog />
                      </AdminRoute>
                    }
                  />
                </Route>
                <Route path="/h/:householdId" element={<HouseholdLayout />}>
                  <Route index element={<Placeholder />} />
                  <Route element={<ImportersOnly />}>
                    <Route path="imports" element={<Imports />} />
                    <Route path="imports/check" element={<CheckAccounts />} />
                  </Route>
                  <Route element={<Settings />}>
                    <Route path="settings/*" element={<General />} />
                    <Route path="settings/appearance" element={<Appearance />} />
                    <Route path="settings/household" element={<HouseholdPage />} />
                    <Route path="settings/household/new" element={<CreateHousehold />} />
                    <Route path="settings/data-sources" element={<DataSources />} />
                    <Route path="settings/market-data" element={<MarketData />} />
                    <Route path="settings/people" element={<PeopleAccess />} />
                    <Route path="settings/log" element={<HouseholdLog />} />
                    <Route path="settings/security" element={<MySecurity />} />
                  </Route>
                </Route>
              </Route>
              <Route path="*" element={<Navigate to="/" replace />} />
            </Routes>
          </AuthGate>
        </SignOutProvider>
      </BrowserRouter>
    </QueryClientProvider>
  );
}

// One page per invite: a late answer about one can't change another's.
function InviteRoute() {
  const { token } = useParams();
  return <AcceptInvite key={token} />;
}

function ImportersOnly() {
  const householdId = useHouseholdId();
  return useCanImport() ? <Outlet /> : <Navigate to={householdPath(householdId)} replace />;
}

function AdminRoute({ children }: { children: ReactNode }) {
  const { user } = useAuth();

  useEffect(() => {
    if (user && !user.is_admin) pageNavigation.load("/me/security");
  }, [user]);

  if (!user?.is_admin) return null;
  return children;
}

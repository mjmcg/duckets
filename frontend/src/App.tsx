import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";
import { BrowserRouter, Navigate, Outlet, Route, Routes, useParams } from "react-router";
import { AcceptInvite } from "./auth/AcceptInvite";
import { AuthGate } from "./auth/AuthGate";
import { isDecodablePath } from "./auth/navigation";
import { ResetSignIn } from "./auth/ResetSignIn";
import { SignIn } from "./auth/SignIn";
import { SignOutProvider } from "./auth/SignOutButton";
import { Setup } from "./auth/Setup";
import { ApiError } from "./api/client";
import { AppShell } from "./components/shell/AppShell";
import {
  HouseholdLayout,
  householdPath,
  useCanImport,
  useHouseholdId,
} from "./households/HouseholdContext";
import { CheckAccounts } from "./pages/CheckAccounts";
import { ChooseHousehold } from "./pages/ChooseHousehold";
import { CreateHousehold } from "./pages/CreateHousehold";
import { Imports } from "./pages/Imports";
import { Placeholder } from "./pages/Placeholder";
import { Settings } from "./pages/Settings";
import { Appearance } from "./pages/settings/Appearance";
import { DataSources, MarketData } from "./pages/settings/Connections";
import { General } from "./pages/settings/General";
import { HouseholdPage } from "./pages/settings/HouseholdPage";
import { Logs } from "./pages/settings/Logs";
import { Security } from "./pages/settings/Security";
import { Users } from "./pages/settings/Users";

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
                  <Route path="/me/security" element={<Security />} />
                  <Route path="/admin/users" element={<Users />} />
                  <Route path="/admin/log" element={<Logs />} />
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
                    <Route path="settings/people" element={<Users />} />
                    <Route path="settings/log" element={<Logs />} />
                    <Route path="settings/security" element={<Security />} />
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
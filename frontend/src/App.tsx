import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router";
import { AcceptInvite } from "./auth/AcceptInvite";
import { AuthGate } from "./auth/AuthGate";
import { isDecodablePath } from "./auth/navigation";
import { SignIn } from "./auth/SignIn";
import { Setup } from "./auth/Setup";
import { ApiError } from "./api/client";
import { HouseholdLayout } from "./households/HouseholdContext";
import { ChooseHousehold } from "./pages/ChooseHousehold";
import { CreateHousehold } from "./pages/CreateHousehold";
import { Placeholder } from "./pages/Placeholder";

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
                (error.status === 401 || error.status === 403 || error.status === 423)
              ) && failureCount < 1,
          },
        },
      }),
  );
  const client = suppliedQueryClient ?? queryClient;

  return (
    <QueryClientProvider client={client}>
      <BrowserRouter>
        <AuthGate>
          <Routes>
            <Route path="/setup" element={<Setup />} />
            <Route path="/sign-in" element={<SignIn />} />
            <Route path="/invite/:token" element={<AcceptInvite />} />
            <Route path="/reset/:token" element={<Placeholder title="Reset sign-in" />} />
            <Route path="/" element={<ChooseHousehold />} />
            <Route path="/households/new" element={<CreateHousehold />} />
            <Route path="/h/:householdId" element={<HouseholdLayout />}>
              <Route index element={<Placeholder title="Where You Stand" />} />
              <Route path="accounts" element={<Placeholder title="Accounts & Imports" />} />
              <Route path="settings" element={<Placeholder title="Settings" />} />
            </Route>
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </AuthGate>
      </BrowserRouter>
    </QueryClientProvider>
  );
}

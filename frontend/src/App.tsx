import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router";
import { HouseholdLayout } from "./households/HouseholdContext";
import { ChooseHousehold } from "./pages/ChooseHousehold";
import { CreateHousehold } from "./pages/CreateHousehold";
import { Placeholder } from "./pages/Placeholder";

export function App() {
  const [queryClient] = useState(
    () =>
      new QueryClient({
        defaultOptions: { queries: { retry: 1 } },
      }),
  );

  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <Routes>
          <Route path="/" element={<ChooseHousehold />} />
          <Route path="/households/new" element={<CreateHousehold />} />
          <Route path="/h/:householdId" element={<HouseholdLayout />}>
            <Route index element={<Placeholder title="Where You Stand" />} />
            <Route path="accounts" element={<Placeholder title="Accounts & Imports" />} />
            <Route path="settings" element={<Placeholder title="Settings" />} />
          </Route>
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </BrowserRouter>
    </QueryClientProvider>
  );
}

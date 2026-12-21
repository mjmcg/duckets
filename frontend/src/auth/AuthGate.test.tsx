import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { api } from "../api/client";
import { AuthGate, refreshAuth, useAuth } from "./AuthGate";

function Account() {
  const { user } = useAuth();
  return <h1>{user?.id}</h1>;
}

afterEach(() => vi.unstubAllGlobals());

test("an account switch clears old protected data before rendering the new identity", async () => {
  let userId = "user-1";
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: userId,
        email: `${userId}@example.test`,
        display_name: userId,
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <Account />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("heading", { name: "user-1" })).not.toBeNull();
  queryClient.setQueryData(["household", "known", "old-account"], "stale");
  userId = "user-2";
  await act(() => refreshAuth(queryClient));

  expect(await screen.findByRole("heading", { name: "user-2" })).not.toBeNull();
  expect(queryClient.getQueryData(["household", "known", "old-account"])).toBeUndefined();
});

test("an account switch discards an open confirmation", async () => {
  let userId = "user-1";
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: userId,
        email: `${userId}@example.test`,
        display_name: userId,
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    if (input === "/api/protected") {
      return Response.json(
        { error: { code: "confirm_required", message: "ignored" } },
        { status: 403 },
      );
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <Account />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  const rejected = expect(action).rejects.toMatchObject({ code: "confirm_required" });
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  userId = "user-2";
  await act(() => refreshAuth(queryClient));

  await rejected;
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(await screen.findByRole("heading", { name: "user-2" })).not.toBeNull();
});

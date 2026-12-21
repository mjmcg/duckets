import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { api } from "../api/client";
import { AuthGate, refreshAuth, useAuth } from "./AuthGate";

function Account() {
  const { user } = useAuth();
  return <h1>{user?.id}</h1>;
}

function RefreshAccount() {
  const { refresh, user } = useAuth();
  return (
    <>
      <h1>{user?.id}</h1>
      <button type="button" onClick={() => void refresh().catch(() => undefined)}>
        Refresh account
      </button>
    </>
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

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

test("a late signed_out answer cannot clear a newer identity", async () => {
  let resolveLate!: (response: Response) => void;
  const late = new Promise<Response>((resolve) => {
    resolveLate = resolve;
  });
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
    if (input === "/api/auth/late") return late;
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

  const answer = api.get("/api/auth/late");
  const rejected = expect(answer).rejects.toBeTruthy();
  userId = "user-2";
  await act(() => refreshAuth(queryClient));
  resolveLate(
    Response.json(
      { error: { code: "signed_out", message: "ignored" } },
      { status: 401 },
    ),
  );

  await rejected;
  expect(await screen.findByRole("heading", { name: "user-2" })).not.toBeNull();
  expect(screen.queryByRole("heading", { name: "Sign in" })).toBeNull();
});

test("a late confirm_required answer cannot open a dialog for a newer identity", async () => {
  let resolveLate!: (response: Response) => void;
  const late = new Promise<Response>((resolve) => {
    resolveLate = resolve;
  });
  let userId = "user-1";
  const onConfirmation = vi.fn((event: Event) => {
    const detail = (event as CustomEvent<{ handled: boolean; reject: (error: unknown) => void }>)
      .detail;
    detail.handled = true;
    detail.reject(new Error("late confirmation"));
  });
  window.addEventListener("duckets:confirm-required", onConfirmation);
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
    if (input === "/api/auth/late") return late;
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

  const answer = api.send("POST", "/api/auth/late", { value: 1 });
  const rejected = expect(answer).rejects.toBeTruthy();
  userId = "user-2";
  await act(() => refreshAuth(queryClient));
  resolveLate(
    Response.json(
      { error: { code: "confirm_required", message: "ignored" } },
      { status: 403 },
    ),
  );

  await rejected;
  expect(onConfirmation).not.toHaveBeenCalled();
  window.removeEventListener("duckets:confirm-required", onConfirmation);
});

test("an older auth refresh cannot overwrite a newer refresh", async () => {
  let resolveOldState!: (response: Response) => void;
  const oldState = new Promise<Response>((resolve) => {
    resolveOldState = resolve;
  });
  let stateCalls = 0;
  let userId = "user-1";
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      stateCalls += 1;
      if (stateCalls === 2) return oldState;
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
  await screen.findByRole("heading", { name: "user-1" });

  const older = expect(refreshAuth(queryClient)).rejects.toBeTruthy();
  userId = "user-2";
  await act(() => refreshAuth(queryClient));
  resolveOldState(Response.json({ setup_needed: false, signed_in: false }));

  await older;
  expect(await screen.findByRole("heading", { name: "user-2" })).not.toBeNull();
});

test("a failed auth-state refresh fails closed even with cached signed-in data", async () => {
  let stateCalls = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      stateCalls += 1;
      return stateCalls === 1
        ? Response.json({ setup_needed: false, signed_in: true })
        : Response.json(
            { error: { code: "request_timeout", message: "ignored" } },
            { status: 408 },
          );
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "user-1@example.test",
        display_name: "user-1",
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
          <RefreshAccount />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });
  queryClient.setQueryData(["household", "known", "private"], "private data");

  await userEvent.click(screen.getByRole("button", { name: "Refresh account" }));

  expect(await screen.findByRole("heading", { name: "Can't check sign-in" })).not.toBeNull();
  expect(screen.queryByRole("heading", { name: "user-1" })).toBeNull();
  expect(queryClient.getQueryData(["household", "known", "private"])).toBeUndefined();
});

test("a cross-tab auth change clears and revalidates before showing identity", async () => {
  let resolveState!: (response: Response) => void;
  const recheck = new Promise<Response>((resolve) => {
    resolveState = resolve;
  });
  let stateCalls = 0;
  let userId = "user-1";
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      stateCalls += 1;
      return stateCalls === 1
        ? Response.json({ setup_needed: false, signed_in: true })
        : recheck;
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
  await screen.findByRole("heading", { name: "user-1" });
  queryClient.setQueryData(["household", "known", "private"], "private data");
  userId = "user-2";

  act(() => {
    window.dispatchEvent(new StorageEvent("storage", {
      key: "duckets.authChange",
      newValue: "another-tab",
      storageArea: localStorage,
    }));
  });

  expect(await screen.findByText("Checking sign-in…")).not.toBeNull();
  expect(screen.queryByRole("heading", { name: "user-1" })).toBeNull();
  expect(queryClient.getQueryData(["household", "known", "private"])).toBeUndefined();
  resolveState(Response.json({ setup_needed: false, signed_in: true }));
  expect(await screen.findByRole("heading", { name: "user-2" })).not.toBeNull();
});

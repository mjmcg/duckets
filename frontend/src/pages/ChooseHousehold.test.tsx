import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { pageNavigation } from "../api/client";
import { AuthGate } from "../auth/AuthGate";
import { SignOutProvider } from "../auth/SignOutButton";
import { ChooseHousehold } from "./ChooseHousehold";

function LocationPage() {
  const location = useLocation();
  return <h1>{location.pathname}</h1>;
}

function answerAuth(input: RequestInfo | URL, isAdmin: boolean): Response | undefined {
  if (input === "/api/auth/state") {
    return Response.json({ setup_needed: false, signed_in: true });
  }
  if (input === "/api/auth/me") {
    return Response.json({
      id: "user-1",
      email: "alex@example.test",
      display_name: "Alex",
      is_admin: isAdmin,
      has_password: true,
      totp_on: false,
    });
  }
  return undefined;
}

function renderChooser() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/"]}>
        <SignOutProvider>
          <AuthGate>
            <Routes>
              <Route path="/" element={<ChooseHousehold />} />
              <Route path="/h/:householdId" element={<LocationPage />} />
              <Route path="/households/new" element={<LocationPage />} />
              <Route path="/sign-in" element={<LocationPage />} />
            </Routes>
          </AuthGate>
        </SignOutProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("chooses the stored listed household", async () => {
  localStorage.setItem("duckets.lastHousehold", "last");
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) =>
    answerAuth(input, true) ??
    Response.json({
      households: [
        { id: "first", name: "First" },
        { id: "last", name: "Last" },
      ],
    }),
  ));

  renderChooser();

  expect(await screen.findByRole("heading", { name: "/h/last" })).not.toBeNull();
});

test("chooses the first listed household when the stored one is missing", async () => {
  localStorage.setItem("duckets.lastHousehold", "removed");
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) =>
    answerAuth(input, true) ??
    Response.json({ households: [{ id: "first", name: "First" }] }),
  ));

  renderChooser();

  expect(await screen.findByRole("heading", { name: "/h/first" })).not.toBeNull();
});

test("chooses the first household when browser storage is unavailable", async () => {
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
    throw new DOMException("Blocked", "SecurityError");
  });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) =>
    answerAuth(input, true) ??
    Response.json({ households: [{ id: "first", name: "First" }] }),
  ));

  renderChooser();

  expect(await screen.findByRole("heading", { name: "/h/first" })).not.toBeNull();
});

test("goes to create when the list is empty", async () => {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) =>
    answerAuth(input, true) ?? Response.json({ households: [] }),
  ));

  renderChooser();

  expect(
    await screen.findByRole("heading", { name: "/households/new" }),
  ).not.toBeNull();
});

test("a non-Admin with no households sees an invite message", async () => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  localStorage.setItem("duckets.lastHousehold", "remembered");
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (input === "/api/auth/sign-out" && init?.method === "POST") {
      return new Response(null, { status: 204 });
    }
    return answerAuth(input, false) ?? Response.json({ households: [] });
  });
  vi.stubGlobal("fetch", fetch);

  renderChooser();

  expect(
    await screen.findByRole("heading", { level: 2, name: "You're not in a household yet" }),
  ).not.toBeNull();
  expect(screen.getByText("Ask an Admin to invite you.")).not.toBeNull();
  expect(window.location.pathname).not.toBe("/households/new");
  // The gate is the only reader of /me.
  expect(fetch.mock.calls.filter(([input]) => input === "/api/auth/me")).toHaveLength(1);

  await userEvent.click(screen.getByRole("button", { name: "Sign out" }));

  expect(assign).toHaveBeenCalledWith("/sign-in?next=%2F");
  expect(localStorage.getItem("duckets.lastHousehold")).toBe("remembered");
});

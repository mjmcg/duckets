import { QueryClient } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { pageNavigation } from "./api/client";
import { App } from "./App";

type Household = { id: string; name: string };

function stubHouseholds(households: Household[]) {
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: true,
      });
    }
    if (input === "/api/households") return Response.json({ households });
    throw new Error(`Unexpected fetch: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

// The frame has the title before the household list is read: wait for the page in it too.
async function homeIsOpen() {
  expect(await screen.findByRole("heading", { name: "Home" })).not.toBeNull();
  await waitFor(() => expect(screen.getByRole("main").textContent).toBe(""));
}

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("/ goes to the last household", async () => {
  localStorage.setItem("duckets.lastHousehold", "b");
  window.history.replaceState({}, "", "/");
  stubHouseholds([
    { id: "a", name: "First" },
    { id: "b", name: "Last opened" },
  ]);

  render(<App />);

  await waitFor(() => expect(window.location.pathname).toBe("/h/b"));
  await homeIsOpen();
});

test("/ goes to the first household when none was stored", async () => {
  window.history.replaceState({}, "", "/");
  stubHouseholds([
    { id: "a", name: "First" },
    { id: "b", name: "Second" },
  ]);

  render(<App />);

  await waitFor(() => expect(window.location.pathname).toBe("/h/a"));
  await homeIsOpen();
});

test("/ goes to create when there are no households", async () => {
  window.history.replaceState({}, "", "/");
  stubHouseholds([]);

  render(<App />);

  expect(await screen.findByRole("heading", { name: "Create a household" })).not.toBeNull();
  expect(window.location.pathname).toBe("/households/new");
});

test("a stored household that is not listed is ignored", async () => {
  localStorage.setItem("duckets.lastHousehold", "removed");
  window.history.replaceState({}, "", "/");
  stubHouseholds([{ id: "current", name: "Current" }]);

  render(<App />);

  await waitFor(() => expect(window.location.pathname).toBe("/h/current"));
  await homeIsOpen();
});

test("an unknown path goes to / and chooses a household", async () => {
  window.history.replaceState({}, "", "/not-a-route");
  stubHouseholds([{ id: "first", name: "First" }]);

  render(<App />);

  await waitFor(() => expect(window.location.pathname).toBe("/h/first"));
  await homeIsOpen();
});

test("the old Accounts & Imports address is gone", async () => {
  window.history.replaceState({}, "", "/h/first/accounts");
  stubHouseholds([{ id: "first", name: "First" }]);

  render(<App />);

  await waitFor(() => expect(window.location.pathname).toBe("/h/first"));
  await homeIsOpen();
});

test("waits for auth state before mounting household routes", async () => {
  let resolveState!: (response: Response) => void;
  const state = new Promise<Response>((resolve) => {
    resolveState = resolve;
  });
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") return state;
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: true,
      });
    }
    if (input === "/api/households") {
      return Response.json({ households: [{ id: "first", name: "First" }] });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  window.history.replaceState({}, "", "/h/first");

  render(<App />);

  expect(fetch).toHaveBeenCalledWith("/api/auth/state", undefined);
  expect(fetch).not.toHaveBeenCalledWith("/api/households", undefined);
  resolveState(Response.json({ setup_needed: false, signed_in: true }));
  await homeIsOpen();
});

test("routes a signed-out person to sign in instead of loading households", async () => {
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: false });
    }
    if (input === "/api/households") {
      throw new Error("The household list must not mount while signed out");
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  window.history.replaceState({}, "", "/h/private");

  render(<App />);

  expect(await screen.findByRole("heading", { name: "Sign in" })).not.toBeNull();
  expect(window.location.pathname).toBe("/sign-in");
  expect(new URLSearchParams(window.location.search).get("next")).toBe("/h/private");
  expect(fetch).not.toHaveBeenCalledWith("/api/households", undefined);
});

test.each([
  ["/me/security", "Security"],
  ["/admin/users", "Duckets Admin"],
  ["/admin/log", "Logs"],
  ["/h/known/settings/people", "People & roles"],
  ["/h/known/settings/log", "Logs"],
  ["/h/known/settings/security", "Security"],
  ["/h/known/settings", "General"],
  ["/h/known/settings/not-built-yet", "General"],
  ["/settings", "Appearance"],
  ["/h/known/imports", "Imports"],
  ["/h/known/imports/check", "Check accounts"],
])("routes %s through the signed-in shell", async (path, heading) => {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const request = String(input);
    if (request === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (request === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: true,
        has_password: true,
        totp_on: false,
      });
    }
    if (request === "/api/households") {
      return Response.json({ households: [{ id: "known", name: "Known", role: "admin" }] });
    }
    if (request === "/api/auth/passkeys") return Response.json({ passkeys: [] });
    if (request === "/api/auth/sessions") return Response.json({ sessions: [] });
    if (request === "/api/admin/users") {
      return Response.json({
        users: [
          {
            id: "user-1",
            email: "alex@example.test",
            display_name: "Alex",
            is_admin: true,
            households: ["known"],
          },
        ],
      });
    }
    if (request === "/api/households/known/security-log") {
      return Response.json({ events: [], next: null });
    }
    if (request === "/api/households/known/settings/household") {
      return Response.json({ time_zone: "America/New_York" });
    }
    if (request === "/api/admin/security-log") {
      return Response.json({ events: [], next: null });
    }
    if (request === "/api/households/known/access/users") {
      return Response.json({
        users: [
          {
            id: "user-1",
            display_name: "Alex",
            role: "admin",
            viewer_until: null,
          },
        ],
      });
    }
    if (request === "/api/households/known/imports") return Response.json({ imports: [] });
    if (request === "/api/households/known/accounts") return Response.json({ accounts: [] });
    if (request === "/api/households/known/people") return Response.json({ people: [] });
    if (request === "/api/households/known/settings/household") {
      return Response.json({ quicken_path_set: false });
    }
    throw new Error(`Unexpected fetch: ${request}`);
  }));
  window.history.replaceState({}, "", path);

  render(<App />);

  expect(await screen.findByRole("heading", { name: heading })).not.toBeNull();
  expect(screen.getByRole("navigation", { name: "Main" })).not.toBeNull();
  await waitFor(() => expect(screen.queryByText("Loading…")).toBeNull());
  expect(window.location.pathname).toBe(path);
});

test("/admin/log sends a person who isn't an Admin away without asking for the log", async () => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const fetch = stubHouseholds([]);
  fetch.mockImplementation(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: false,
      });
    }
    if (input === "/api/households") return Response.json({ households: [] });
    throw new Error(`Unexpected fetch: ${String(input)}`);
  });
  window.history.replaceState({}, "", "/admin/log");

  render(<App />);

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/me/security"));
  expect(fetch.mock.calls.map(([input]) => String(input))).not.toContain(
    "/api/admin/security-log",
  );
});

test.each([401, 403])(
  "does not retry household queries that return %s",
  async (status) => {
    let householdCalls = 0;
    const fetch = vi.fn(async (input: RequestInfo | URL) => {
      if (input === "/api/auth/state") {
        return Response.json({ setup_needed: false, signed_in: true });
      }
      if (input === "/api/auth/me") {
        return Response.json({
          id: "user-1",
          email: "alex@example.test",
          display_name: "Alex",
          is_admin: true,
        });
      }
      if (input === "/api/households") {
        householdCalls += 1;
        return Response.json(
          { error: { code: "query_failure", message: "server text" } },
          { status },
        );
      }
      throw new Error(`Unexpected fetch: ${String(input)}`);
    });
    vi.stubGlobal("fetch", fetch);
    window.history.replaceState({}, "", "/");

    render(<App />);

    expect(await screen.findByText("Duckets can't read the household list.")).not.toBeNull();
    expect(householdCalls).toBe(1);
  },
);

test("a failed auth-state check can retry before any household route mounts", async () => {
  const user = userEvent.setup();
  let stateCalls = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      stateCalls += 1;
      return stateCalls === 1
        ? Response.json(
            { error: { code: "request_timeout", message: "server text" } },
            { status: 408 },
          )
        : Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: true,
      });
    }
    if (input === "/api/households") {
      return Response.json({ households: [{ id: "known", name: "Known" }] });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  window.history.replaceState({}, "", "/h/known");

  render(<App />);

  expect(await screen.findByRole("heading", { name: "Can't check sign-in" })).not.toBeNull();
  expect(fetch).not.toHaveBeenCalledWith("/api/households", undefined);
  await user.click(screen.getByRole("button", { name: "Try again" }));
  await homeIsOpen();
});

test("a reset route stays public and is not rewritten to a signed-in destination", async () => {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: true,
      });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  window.history.replaceState({}, "", "/reset/reset-secret");

  render(<App />);

  expect(await screen.findByRole("heading", { name: "Reset sign-in" })).not.toBeNull();
  expect(window.location.pathname).toBe("/reset/reset-secret");
});

test("an invalid reset uses fixed local text without changing the route", async () => {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: false });
    }
    if (input === "/api/auth/reset/expired") {
      return Response.json(
        { error: { code: "reset_invalid", message: "private reset detail" } },
        { status: 404 },
      );
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  window.history.replaceState({}, "", "/reset/expired");

  render(<App />);

  expect((await screen.findByRole("alert")).textContent).toBe(
    "That reset link is no longer valid.",
  );
  expect(screen.queryByText("private reset detail")).toBeNull();
  expect(window.location.pathname).toBe("/reset/expired");
});

test.each(["/INVITE/invite-secret", "/RESET/reset-secret", "/%69nvite/invite-secret"])(
  "a case- or percent-variant public route %s is not rewritten",
  async (path) => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (input === "/api/auth/state") {
        return Response.json({ setup_needed: false, signed_in: false });
      }
      if (String(input).toLowerCase().includes("/api/auth/invite/")) {
        return Response.json({
          household_name: "Known household",
          email: "invited@example.test",
          role: "editor",
        });
      }
      throw new Error(`Unexpected fetch: ${String(input)}`);
    }));
    window.history.replaceState({}, "", path);

    render(<App />);

    if (path.toLowerCase().includes("reset")) {
      expect(await screen.findByRole("heading", { name: "Reset sign-in" })).not.toBeNull();
    } else {
      expect(await screen.findByRole("heading", { name: "Join Known household" })).not.toBeNull();
    }
    expect(window.location.pathname).toBe(path);
    expect(window.location.search).toBe("");
  },
);

test("an undecodable invite path never enters next", async () => {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: false });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  window.history.replaceState({}, "", "/invite/%");
  const replaceState = vi.spyOn(window.history, "replaceState");

  render(<App />);

  expect(replaceState).toHaveBeenCalledWith({}, "", "/");
  expect(await screen.findByRole("heading", { name: "Sign in" })).not.toBeNull();
  expect(window.location.pathname).toBe("/sign-in");
  expect(new URLSearchParams(window.location.search).get("next")).toBe("/");
});

test.each([
  ["/invite/invite-history-secret", "invite-history-secret", "Join Known household"],
  ["/reset/reset-history-secret", "reset-history-secret", "Reset sign-in"],
  ["/invite/%ZZbad-invite-history-secret", "bad-invite-history-secret", "Sign in"],
])(
  "real history routing creates no app return entry for %s",
  async (path, secret, heading) => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (input === "/api/auth/state") {
        return Response.json({ setup_needed: false, signed_in: false });
      }
      if (String(input).startsWith("/api/auth/invite/")) {
        return Response.json({
          household_name: "Known household",
          email: "invited@example.test",
          role: "editor",
        });
      }
      throw new Error(`Unexpected fetch: ${String(input)}`);
    }));
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const error = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    window.history.replaceState({}, "", path);
    const length = window.history.length;

    render(<App queryClient={queryClient} />);

    expect(await screen.findByRole("heading", { name: heading })).not.toBeNull();
    expect(window.history.length).toBe(length);
    expect(JSON.stringify(
      queryClient.getQueryCache().getAll().map(({ queryKey }) => queryKey),
    )).not.toContain(secret);
    expect(JSON.stringify(window.history.state)).not.toContain(secret);
    expect(JSON.stringify(localStorage)).not.toContain(secret);
    expect(JSON.stringify(sessionStorage)).not.toContain(secret);
    expect([log, warn, error].flatMap((spy) => spy.mock.calls).flat().join(" ")).not.toContain(
      secret,
    );
  },
);

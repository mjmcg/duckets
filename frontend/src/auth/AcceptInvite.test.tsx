import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { authChangeStorageKey, pageNavigation } from "../api/client";
import { Placeholder } from "../pages/Placeholder";
import { AcceptInvite } from "./AcceptInvite";
import { AuthGate, refreshAuth } from "./AuthGate";

type Invite = {
  household_name: string | null;
  email: string;
  role: string;
};

type Call = {
  path: string;
  method: string;
  body: Record<string, unknown> | undefined;
};

function appUser() {
  return {
    id: "user-1",
    email: "invited@example.test",
    display_name: "Invited person",
    is_admin: false,
    has_password: true,
    totp_on: false,
  };
}

function installInviteFetch({
  invite,
  signedIn = false,
  signedInAs = appUser().email,
  isAdmin = invite.role === "admin",
  households = invite.household_name
    ? [{ id: "known", name: invite.household_name, role: "editor" }]
    : [],
  accept = () => Response.json({ id: "user-1" }, { status: signedIn ? 200 : 201 }),
  refreshFailures = 0,
  invitesByPath = {},
  refreshHeld,
  signOut,
  firstListHeld,
}: {
  invite: Invite;
  signedIn?: boolean;
  signedInAs?: string;
  isAdmin?: boolean;
  households?: Array<{ id: string; name: string; role?: string }>;
  accept?: (call: Call) => Promise<Response> | Response;
  refreshFailures?: number;
  invitesByPath?: Record<string, Invite>;
  refreshHeld?: Promise<void>;
  signOut?: () => Promise<Response>;
  firstListHeld?: Promise<void>;
}) {
  let session = signedIn;
  let accepted = false;
  const calls: Call[] = [];
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    const call = {
      path,
      method: init?.method ?? "GET",
      body: init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : undefined,
    };
    calls.push(call);
    if (path === "/api/auth/state") {
      if (accepted) await refreshHeld;
      if (accepted && refreshFailures > 0) {
        refreshFailures -= 1;
        return Response.json(
          { error: { code: "request_timeout", message: "ignored" } },
          { status: 408 },
        );
      }
      return Response.json({ setup_needed: false, signed_in: session });
    }
    if (path === "/api/auth/me") {
      return Response.json({
        ...appUser(),
        email: signedInAs,
        is_admin: isAdmin,
      });
    }
    if (path === "/api/households") {
      if (calls.filter((sent) => sent.path === path).length === 1) await firstListHeld;
      return Response.json({ households });
    }
    if (path.startsWith("/api/auth/reset/")) {
      return Response.json({ expires_at: "2026-12-22T17:00:00+00:00" });
    }
    if (path === "/api/auth/sign-out") {
      if (signOut) return signOut();
      session = false;
      return new Response(null, { status: 204 });
    }
    if (path.startsWith("/api/auth/invite/") && call.method === "GET") {
      return Response.json(invitesByPath[path] ?? invite);
    }
    if (path.startsWith("/api/auth/invite/") && call.method === "POST") {
      const response = await accept(call);
      if (response.ok) {
        accepted = true;
        session = true;
      }
      return response;
    }
    throw new Error(`Unexpected fetch: ${call.method} ${path}`);
  });
  vi.stubGlobal("fetch", fetch);
  return calls;
}

function invitePath(token: string): string {
  return `/invite/${token}`;
}

const editorInvite = {
  household_name: "Known household",
  email: "invited@example.test",
  role: "editor",
};

function held<T>() {
  let release!: (value: T) => void;
  const promise = new Promise<T>((resolve) => {
    release = resolve;
  });
  return { promise, release };
}

// Back and Forward move within the app, without loading the page afresh.
async function traverse(go: () => void) {
  await act(async () => {
    const popped = new Promise((resolve) =>
      window.addEventListener("popstate", resolve, { once: true }),
    );
    go();
    await popped;
  });
}

const goBack = () => traverse(() => window.history.back());
const goForward = () => traverse(() => window.history.forward());

async function settle() {
  await act(() => new Promise<void>((resolve) => setTimeout(resolve, 10)));
}

// Someone else is signed in, accepts, and is told to sign in first.
async function acceptAsSomeoneElse(
  households?: Array<{ id: string; name: string }>,
  signOut?: () => Promise<Response>,
) {
  const user = userEvent.setup();
  const calls = installInviteFetch({
    households,
    signOut,
    invite: editorInvite,
    signedIn: true,
    signedInAs: "other@example.test",
    accept: () =>
      Response.json(
        { error: { code: "sign_in_first", message: "server text" } },
        { status: 409 },
      ),
  });
  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Accept invite" }));
  await screen.findByRole("alert");
  return { calls, user, posts: () => calls.filter(({ method }) => method === "POST") };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
  sessionStorage.clear();
});

test.each([
  {
    token: "household-token",
    invite: {
      household_name: "Known household",
      email: "invited@example.test",
      role: "editor",
    },
    heading: "Join Known household",
    role: "Editor",
  },
  {
    token: "viewer-token",
    invite: {
      household_name: "Known household",
      email: "invited@example.test",
      role: "viewer",
    },
    heading: "Join Known household",
    role: "Viewer",
  },
  {
    token: "admin.token",
    invite: {
      household_name: null,
      email: "admin@example.test",
      role: "admin",
    },
    heading: "Join Duckets as an Admin",
    role: "Admin",
  },
])("shows the bound email, role, and household for $token", async ({
  token,
  invite,
  heading,
  role,
}) => {
  installInviteFetch({ invite });
  window.history.replaceState({}, "", invitePath(token));

  render(<App />);

  expect(await screen.findByRole("heading", { name: heading })).not.toBeNull();
  expect(screen.getByText(invite.email)).not.toBeNull();
  expect(screen.getByText(role)).not.toBeNull();
  expect(screen.queryByRole("button", { name: "Use a passkey" })).toBeNull();
});

test.each([
  ["/invite/private-invite-containment", "Join Known household"],
  ["/reset/private-reset-containment", "Reset sign-in"],
])("keeps %s out of query keys, history, storage and console", async (path, heading) => {
  const token = path.split("/").at(-1)!;
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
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
  const info = vi.spyOn(console, "info").mockImplementation(() => undefined);
  const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
  const error = vi.spyOn(console, "error").mockImplementation(() => undefined);
  window.history.replaceState({}, "", "/");

  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>
        <AuthGate>
          <Routes>
            <Route path="/invite/:token" element={<AcceptInvite />} />
            <Route path="/reset/:token" element={<Placeholder title="Reset sign-in" />} />
          </Routes>
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("heading", { name: heading })).not.toBeNull();
  expect(JSON.stringify(
    queryClient.getQueryCache().getAll().map(({ queryKey }) => queryKey),
  )).not.toContain(token);
  expect(JSON.stringify(window.history.state)).not.toContain(token);
  expect(JSON.stringify(localStorage)).not.toContain(token);
  expect(JSON.stringify(sessionStorage)).not.toContain(token);
  expect(
    [log, info, warn, error].flatMap((spy) => spy.mock.calls).flat().join(" "),
  ).not.toContain(token);
});

test("a same-session auth recheck does not discard an invite preview", async () => {
  let resolveInvite!: (response: Response) => void;
  const invite = new Promise<Response>((resolve) => {
    resolveInvite = resolve;
  });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: false });
    }
    if (String(input).startsWith("/api/auth/invite/")) return invite;
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/invite/same-session-invite"]}>
        <AuthGate>
          <Routes>
            <Route path="/invite/:token" element={<AcceptInvite />} />
          </Routes>
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(await screen.findByText("Checking invite…")).not.toBeNull();

  await act(() => refreshAuth(queryClient));
  resolveInvite(Response.json({
    household_name: "Known household",
    email: "invited@example.test",
    role: "editor",
  }));

  expect(await screen.findByRole("heading", { name: "Join Known household" })).not.toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

test("signs up through a household invite without persisting its token", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const token = "private-household-token";
  const calls = installInviteFetch({
    invite: {
      household_name: "Known household",
      email: "invited@example.test",
      role: "editor",
    },
  });
  window.history.replaceState({}, "", invitePath(token));

  render(<App />);
  await user.type(await screen.findByLabelText("Display name"), "Invited person");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Accept invite" }));

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
  expect(calls.find(({ method }) => method === "POST")?.body).toEqual({
    display_name: "Invited person",
    password: "a-made-up-password",
  });
  expect(JSON.stringify(localStorage)).not.toContain(token);
  expect(JSON.stringify(sessionStorage)).not.toContain(token);
  expect(JSON.stringify(window.history.state)).not.toContain(token);
});

test.each([
  ["too_short", "Use at least 12 characters.", true],
  ["too_long", "Use no more than 1024 characters.", true],
  ["too_common", "Choose a less common password.", true],
  ["household_busy", "Duckets is busy. Try again later.", false],
])("a refused signup (%s) marks the password only when it's about it", async (code, message, marked) => {
  const user = userEvent.setup();
  installInviteFetch({
    invite: editorInvite,
    accept: () => Response.json({ error: { code, message: "server text" } }, { status: 422 }),
  });
  window.history.replaceState({}, "", invitePath("household-token"));
  render(<App />);

  await user.type(await screen.findByLabelText("Display name"), "Invited person");
  await user.type(screen.getByLabelText("Password"), "made-up{Enter}");

  expect((await screen.findByRole("alert")).textContent).toBe(message);
  const password = screen.getByLabelText<HTMLInputElement>("Password");
  expect(password.getAttribute("aria-invalid")).toBe(marked ? "true" : null);
  expect(password.getAttribute("aria-describedby")).toBe(
    marked ? screen.getByRole("alert").id : null,
  );
  expect(password.value).toBe("made-up");
  if (!marked) return;

  await user.type(password, "2");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(password.getAttribute("aria-invalid")).toBeNull();
  expect(password.value).toBe("made-up2");
});

test("a new account's fields can't be changed while the invite is accepted", async () => {
  const user = userEvent.setup();
  const answer = held<Response>();
  const calls = installInviteFetch({ invite: editorInvite, accept: () => answer.promise });
  window.history.replaceState({}, "", invitePath("household-token"));
  render(<App />);
  await user.type(await screen.findByLabelText("Display name"), "Invited person");
  await user.type(screen.getByLabelText("Password"), "made-up{Enter}");
  await waitFor(() => expect(calls.some(({ method }) => method === "POST")).toBe(true));

  for (const [label, value] of [["Display name", "Invited person"], ["Password", "made-up"]]) {
    const field = screen.getByLabelText<HTMLInputElement>(label);
    await user.type(field, "x");
    expect(field).toMatchObject({ readOnly: true, value });
  }

  await act(async () =>
    answer.release(
      Response.json({ error: { code: "too_short", message: "ignored" } }, { status: 422 }),
    ),
  );
  expect(screen.getByLabelText("Password")).toHaveProperty("readOnly", false);
});

test("accepts an Admin invite and creates the first Admin membership", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const token = "private-admin-token";
  const calls = installInviteFetch({
    invite: {
      household_name: null,
      email: "admin@example.test",
      role: "admin",
    },
  });
  window.history.replaceState({}, "", invitePath(token));

  render(<App />);
  await user.type(await screen.findByLabelText("Display name"), "First Admin");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Accept invite" }));

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
  expect(calls.find(({ method }) => method === "POST")?.body).toEqual({
    display_name: "First Admin",
    password: "a-made-up-password",
  });
  expect(assign).toHaveBeenCalledWith("/");
  expect(JSON.stringify(localStorage)).not.toContain(token);
  expect(JSON.stringify(sessionStorage)).not.toContain(token);
});

test("a signed-in invited account accepts with an empty body", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const calls = installInviteFetch({
    signedIn: true,
    invite: {
      household_name: "Known household",
      email: "invited@example.test",
      role: "editor",
    },
    accept: () => Response.json({ id: "user-1" }),
  });
  window.history.replaceState({}, "", invitePath("signed-in-token"));

  render(<App />);
  expect(await screen.findByRole("heading", { name: "Join Known household" })).not.toBeNull();
  await waitFor(() => expect(screen.queryByLabelText("Display name")).toBeNull());
  await user.click(screen.getByRole("button", { name: "Accept invite" }));

  expect(await screen.findByRole("heading", { name: "Home" })).not.toBeNull();
  expect(calls.find(({ method }) => method === "POST")?.body).toEqual({});
  expect(assign).not.toHaveBeenCalled();
});

test("a successful invite signup loads the app as a new sign-in", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const calls = installInviteFetch({
    invite: {
      household_name: "Known household",
      email: "invited@example.test",
      role: "editor",
    },
  });
  window.history.replaceState({}, "", invitePath("fresh-signup-token"));

  render(<App />);
  await user.type(await screen.findByLabelText("Display name"), "Invited person");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Accept invite" }));

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
  expect(screen.queryByLabelText("Password")).toBeNull();
  expect(calls.filter(({ method }) => method === "POST")).toHaveLength(1);
});

test("sign_in_first asks for the bound email without putting the token in next", async () => {
  const user = userEvent.setup();
  const token = "existing-account-secret";
  installInviteFetch({
    invite: {
      household_name: "Known household",
      email: "invited@example.test",
      role: "editor",
    },
    accept: () =>
      Response.json(
        { error: { code: "sign_in_first", message: "server text" } },
        { status: 409 },
      ),
  });
  window.history.replaceState({}, "", invitePath(token));

  render(<App />);
  await user.type(await screen.findByLabelText("Display name"), "Invited person");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Accept invite" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Sign in as the invited email, then reopen this invite link.",
  );
  await user.click(screen.getByRole("link", { name: "Sign in as invited@example.test" }));
  expect(await screen.findByRole("heading", { name: "Sign in" })).not.toBeNull();
  expect(window.location.pathname).toBe("/sign-in");
  expect(window.location.search).toBe("");
  expect(window.location.href).not.toContain(token);
});

test("an invite for someone else offers sign-out or cancel", async () => {
  window.history.replaceState({}, "", invitePath("someone-else-token"));

  await acceptAsSomeoneElse();

  expect(screen.getByRole("alert").textContent).toBe(
    "This invite is for invited@example.test. You're signed in as other@example.test.",
  );
  expect(screen.getByRole("button", { name: "Sign out to accept this invite" })).not.toBeNull();
  expect(screen.getByRole("button", { name: "Cancel" })).not.toBeNull();
  expect(screen.queryByRole("button", { name: "Accept invite" })).toBeNull();
  expect(screen.queryByRole("link", { name: /Sign in as/ })).toBeNull();
});

test("signing out from an invite loads the same invite", async () => {
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  window.history.replaceState({}, "", invitePath("sign-out-token"));
  const { user, posts } = await acceptAsSomeoneElse();

  await user.click(screen.getByRole("button", { name: "Sign out to accept this invite" }));

  // With `load` mocked, the page remounts signed out instead of leaving.
  expect(await screen.findByLabelText("Display name")).not.toBeNull();
  expect(load.mock.calls).toEqual([[invitePath("sign-out-token")]]);
  expect(posts().map(({ path }) => path)).toEqual([
    "/api/auth/invite/sign-out-token",
    "/api/auth/sign-out",
  ]);
  expect(window.location.pathname).toBe(invitePath("sign-out-token"));
});

test.each([
  [
    "a page in the app",
    "/h/known/imports",
    () => screen.findByRole("heading", { name: "Imports" }),
    "/sign-in?next=%2Fh%2Fknown%2Fimports",
  ],
  [
    "a reset link",
    "/reset/made-up-token",
    () => screen.findByLabelText("New password"),
    "/reset/made-up-token",
  ],
])(
  "going Back to %s while signing out from an invite doesn't load that invite",
  async (_name, wentTo, shown, loaded) => {
    const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
    const reply = held<Response>();
    window.history.replaceState({}, "", wentTo);
    window.history.pushState({}, "", invitePath("left-sign-out-token"));
    const { user } = await acceptAsSomeoneElse(undefined, () => reply.promise);

    await user.click(screen.getByRole("button", { name: "Sign out to accept this invite" }));
    await goBack();
    await shown();
    reply.release(new Response(null, { status: 204 }));

    await waitFor(() => expect(load).toHaveBeenCalled());
    expect(load.mock.calls).toEqual([[loaded]]);
  },
);

test("cancel sends nothing and goes back", async () => {
  window.history.replaceState({}, "", "/h/known/imports");
  window.history.pushState({}, "", invitePath("cancel-token"));
  const { user, posts } = await acceptAsSomeoneElse();

  await user.click(screen.getByRole("button", { name: "Cancel" }));

  expect(await screen.findByRole("heading", { name: "Imports" })).not.toBeNull();
  expect(window.location.pathname).toBe("/h/known/imports");
  expect(posts().map(({ path }) => path)).toEqual(["/api/auth/invite/cancel-token"]);
});

test("to / when there's nothing to go back to", async () => {
  vi.spyOn(window.history, "length", "get").mockReturnValue(1);
  window.history.replaceState({}, "", invitePath("first-page-token"));
  const { user, posts } = await acceptAsSomeoneElse([]);
  const pushState = vi.spyOn(window.history, "pushState");

  await user.click(screen.getByRole("button", { name: "Cancel" }));

  expect(await screen.findByText(/You're not in a household yet/)).not.toBeNull();
  expect(window.location.pathname).toBe("/");
  // Replaced, so Back can't return to the invite.
  expect(pushState).not.toHaveBeenCalled();
  expect(posts().map(({ path }) => path)).toEqual(["/api/auth/invite/first-page-token"]);
});

test("keeps invite acceptance visibly pending and reports household_busy locally", async () => {
  const user = userEvent.setup();
  let resolveAccept!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => {
    resolveAccept = resolve;
  });
  installInviteFetch({
    invite: {
      household_name: "Known household",
      email: "invited@example.test",
      role: "editor",
    },
    accept: () => pending,
  });
  window.history.replaceState({}, "", invitePath("slow-invite"));

  render(<App />);
  await user.type(await screen.findByLabelText("Display name"), "Invited person");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Accept invite" }));

  const busyButton = screen.getByRole("button", { name: "Accepting invite…" });
  expect(busyButton).toHaveProperty("disabled", true);
  resolveAccept(
    Response.json(
      { error: { code: "household_busy", message: "ignored server text" } },
      { status: 503 },
    ),
  );
  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets is busy. Try again later.",
  );
  expect(screen.getByRole("button", { name: "Accept invite" })).toHaveProperty(
    "disabled",
    false,
  );
});

test("a signed-in invite acceptance retries only the auth refresh", async () => {
  const user = userEvent.setup();
  const token = "consumed-invite-token";
  const calls = installInviteFetch({
    signedIn: true,
    invite: {
      household_name: "Known household",
      email: "invited@example.test",
      role: "editor",
    },
    refreshFailures: 1,
  });
  window.history.replaceState({}, "", invitePath(token));

  render(<App />);
  expect(await screen.findByRole("heading", { name: "Join Known household" })).not.toBeNull();
  expect(screen.queryByLabelText("Password")).toBeNull();
  await user.click(screen.getByRole("button", { name: "Accept invite" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Invite accepted, but Duckets couldn't refresh your session. Try again.",
  );
  expect(screen.queryByLabelText("Password")).toBeNull();
  expect(calls.filter(({ method }) => method === "POST")).toHaveLength(1);

  await user.click(screen.getByRole("button", { name: "Try again" }));

  expect(await screen.findByRole("heading", { name: "Home" })).not.toBeNull();
  expect(calls.filter(({ method }) => method === "POST")).toHaveLength(1);
  expect(window.location.href).not.toContain(token);
});

test("a late answer about one invite doesn't change another's page", async () => {
  const user = userEvent.setup();
  let answer!: (response: Response) => void;
  const held = new Promise<Response>((resolve) => {
    answer = resolve;
  });
  installInviteFetch({
    invite: { household_name: "Other household", email: "other@example.test", role: "editor" },
    invitesByPath: { "/api/auth/invite/own-token": editorInvite },
    signedIn: true,
    accept: () => held,
  });
  window.history.replaceState({}, "", invitePath("own-token"));
  window.history.pushState({}, "", invitePath("other-token"));
  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Accept invite" }));
  // Back moves to the other invite without loading the page afresh.
  await act(async () => {
    const popped = new Promise((resolve) =>
      window.addEventListener("popstate", resolve, { once: true }),
    );
    window.history.back();
    await popped;
  });
  expect(await screen.findByRole("heading", { name: "Join Known household" })).not.toBeNull();

  await act(async () => {
    answer(
      Response.json(
        { error: { code: "sign_in_first", message: "server text" } },
        { status: 409 },
      ),
    );
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("button", { name: "Sign out to accept this invite" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
  expect(screen.getByRole("button", { name: "Accept invite" })).toHaveProperty("disabled", false);
});

test("accepting doesn't move someone who has gone to another invite", async () => {
  const user = userEvent.setup();
  const reply = held<Response>();
  const calls = installInviteFetch({
    invite: { ...editorInvite, household_name: "Other household" },
    invitesByPath: { "/api/auth/invite/own-token": editorInvite },
    signedIn: true,
    accept: () => reply.promise,
  });
  const accountReads = () => calls.filter(({ path }) => path === "/api/auth/me").length;
  window.history.replaceState({}, "", invitePath("own-token"));
  window.history.pushState({}, "", invitePath("other-token"));
  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Accept invite" }));
  await goBack();
  expect(await screen.findByRole("heading", { name: "Join Known household" })).not.toBeNull();
  const before = accountReads();

  reply.release(Response.json({ id: "user-1" }));
  await waitFor(() => expect(accountReads()).toBe(before + 1));
  await settle();

  expect(window.location.pathname).toBe(invitePath("own-token"));
  expect(screen.getByRole("heading", { name: "Join Known household" })).not.toBeNull();
  expect(calls.filter(({ method }) => method === "POST")).toHaveLength(1);
});

test.each(["reply", "refresh"] as const)(
  "accepting keeps someone who left during the %s on their page, with what they typed",
  async (leftDuring) => {
    const user = userEvent.setup();
    const reply = held<Response>();
    const refresh = held<void>();
    const calls = installInviteFetch({
      invite: editorInvite,
      signedIn: true,
      isAdmin: true, // only an Admin has a Name to type
      accept: () => reply.promise,
      refreshHeld: refresh.promise,
    });
    const reads = (of: string) => calls.filter(({ path }) => path === of).length;
    window.history.replaceState({}, "", "/households/new");
    window.history.pushState({}, "", invitePath("left-token"));
    render(<App />);
    await user.click(await screen.findByRole("button", { name: "Accept invite" }));
    const before = reads("/api/auth/me");

    if (leftDuring === "refresh") {
      const stateReads = reads("/api/auth/state");
      reply.release(Response.json({ id: "user-1" }));
      await waitFor(() => expect(reads("/api/auth/state")).toBe(stateReads + 1));
    }
    await goBack();
    await user.type(await screen.findByLabelText("Name"), "Made-up name");
    reply.release(Response.json({ id: "user-1" }));
    refresh.release();
    await waitFor(() => expect(reads("/api/auth/me")).toBe(before + 1));
    await settle();

    expect(window.location.pathname).toBe("/households/new");
    expect(screen.getByLabelText("Name")).toHaveProperty("value", "Made-up name");
    expect(calls.filter(({ method }) => method === "POST")).toHaveLength(1);
  },
);

test("accepting while signed out keeps the half-filled reset form the person went to", async () => {
  const user = userEvent.setup();
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  const reply = held<Response>();
  const calls = installInviteFetch({ invite: editorInvite, accept: () => reply.promise });
  window.history.replaceState({}, "", "/reset/made-up-token");
  window.history.pushState({}, "", invitePath("signed-out-token"));
  render(<App />);
  await user.type(await screen.findByLabelText("Display name"), "Invited person");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Accept invite" }));
  await goBack();
  const password = await screen.findByLabelText("New password");
  await user.type(password, "half-filled");
  expect(localStorage.getItem(authChangeStorageKey)).toBeNull();

  reply.release(Response.json({ id: "user-1" }, { status: 201 }));
  await waitFor(() => expect(calls.some(({ path }) => path === "/api/auth/me")).toBe(true));
  await settle();

  // The other tabs are told, and this page learns who's signed in without loading.
  expect(localStorage.getItem(authChangeStorageKey)).not.toBeNull();
  expect(load).not.toHaveBeenCalled();
  expect(screen.getByLabelText("New password")).toBe(password);
  expect(password).toHaveProperty("value", "half-filled");
});

test("accepting doesn't move someone who left and came back to the same invite", async () => {
  const user = userEvent.setup();
  const reply = held<Response>();
  const calls = installInviteFetch({
    invite: editorInvite,
    signedIn: true,
    isAdmin: true,
    accept: () => reply.promise,
  });
  const accountReads = () => calls.filter(({ path }) => path === "/api/auth/me").length;
  window.history.replaceState({}, "", "/households/new");
  window.history.pushState({}, "", invitePath("returned-token"));
  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Accept invite" }));
  await goBack();
  await screen.findByLabelText("Name");
  await goForward();
  await screen.findByRole("button", { name: "Accept invite" });
  const before = accountReads();

  reply.release(Response.json({ id: "user-1" }));
  await waitFor(() => expect(accountReads()).toBe(before + 1));
  await settle();

  expect(window.location.pathname).toBe(invitePath("returned-token"));
  expect(screen.getByRole("heading", { name: "Join Known household" })).not.toBeNull();
});

test("the household list is read again after accepting, wherever the person is", async () => {
  const user = userEvent.setup();
  const reply = held<Response>();
  const calls = installInviteFetch({
    invite: editorInvite,
    signedIn: true,
    accept: () => reply.promise,
  });
  const listReads = () => calls.filter(({ path }) => path === "/api/households").length;
  window.history.replaceState({}, "", "/h/known/imports");
  window.history.pushState({}, "", invitePath("list-token"));
  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Accept invite" }));
  await goBack();
  await screen.findByRole("heading", { name: "Imports" });
  await settle();
  const before = listReads();

  reply.release(Response.json({ id: "user-1" }));

  await waitFor(() => expect(listReads()).toBe(before + 1));
  await settle();
  expect(window.location.pathname).toBe("/h/known/imports");
});

test("a household list still being read when the invite is accepted is read afresh", async () => {
  const user = userEvent.setup();
  const reply = held<Response>();
  const firstList = held<void>();
  const calls = installInviteFetch({
    invite: editorInvite,
    signedIn: true,
    accept: () => reply.promise,
    firstListHeld: firstList.promise,
  });
  const listReads = () => calls.filter(({ path }) => path === "/api/households").length;
  window.history.replaceState({}, "", "/h/known/imports");
  window.history.pushState({}, "", invitePath("early-list-token"));
  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Accept invite" }));
  await goBack();
  await waitFor(() => expect(listReads()).toBe(1));

  reply.release(Response.json({ id: "user-1" }));

  expect(await screen.findByRole("heading", { name: "Imports" })).not.toBeNull();
  firstList.release();
});

test("a failed check after accepting keeps what's typed on the next page", async () => {
  const user = userEvent.setup();
  const reply = held<Response>();
  installInviteFetch({
    invite: editorInvite,
    signedIn: true,
    isAdmin: true,
    accept: () => reply.promise,
    refreshFailures: 1,
  });
  window.history.replaceState({}, "", "/households/new");
  window.history.pushState({}, "", invitePath("failed-check-token"));
  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Accept invite" }));
  await goBack();
  const name = await screen.findByLabelText("Name");
  await user.type(name, "Made-up name");

  reply.release(Response.json({ id: "user-1" }));

  await screen.findByText("Can't check sign-in. Duckets will keep trying.");
  expect(screen.getByLabelText("Name")).toBe(name);
  expect(name).toHaveProperty("value", "Made-up name");
});

test("Cancel goes home when only later pages exist", async () => {
  vi.spyOn(window.history, "length", "get").mockReturnValue(3);
  vi.stubGlobal("navigation", { canGoBack: false });
  window.history.replaceState({}, "", invitePath("later-pages-token"));
  const { user } = await acceptAsSomeoneElse([]);

  await user.click(screen.getByRole("button", { name: "Cancel" }));

  expect(await screen.findByText(/You're not in a household yet/)).not.toBeNull();
  expect(window.location.pathname).toBe("/");
});

test("Cancel waits while signing out", async () => {
  const reply = held<Response>();
  window.history.replaceState({}, "", invitePath("signing-out-token"));
  const { user } = await acceptAsSomeoneElse(undefined, () => reply.promise);
  const cancel = screen.getByRole("button", { name: "Cancel" });
  expect(cancel).toHaveProperty("disabled", false);

  await user.click(screen.getByRole("button", { name: "Sign out to accept this invite" }));
  expect(cancel).toHaveProperty("disabled", true);

  reply.release(
    Response.json(
      { error: { code: "household_busy", message: "ignored" } },
      { status: 503 },
    ),
  );
  await waitFor(() => expect(cancel).toHaveProperty("disabled", false));
  expect(cancel.isConnected).toBe(true);
});

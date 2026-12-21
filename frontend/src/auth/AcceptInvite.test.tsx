import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";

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
  accept = () => Response.json({ id: "user-1" }, { status: signedIn ? 200 : 201 }),
  refreshFailures = 0,
}: {
  invite: Invite;
  signedIn?: boolean;
  accept?: (call: Call) => Promise<Response> | Response;
  refreshFailures?: number;
}) {
  let session = signedIn;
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
      if (session && refreshFailures > 0) {
        refreshFailures -= 1;
        return Response.json(
          { error: { code: "request_timeout", message: "ignored" } },
          { status: 408 },
        );
      }
      return Response.json({ setup_needed: false, signed_in: session });
    }
    if (path === "/api/auth/me") {
      return Response.json({ ...appUser(), is_admin: invite.role === "admin" });
    }
    if (path === "/api/households") {
      return Response.json({
        households: invite.household_name
          ? [{ id: "known", name: invite.household_name }]
          : [],
      });
    }
    if (path.startsWith("/api/auth/invite/") && call.method === "GET") {
      return Response.json(invite);
    }
    if (path.startsWith("/api/auth/invite/") && call.method === "POST") {
      const response = await accept(call);
      if (response.ok) session = true;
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

afterEach(() => {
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
      role: "member",
    },
    heading: "Join Known household",
    role: "Member",
  },
  {
    token: "admin.token",
    invite: {
      household_name: null,
      email: "admin@example.test",
      role: "admin",
    },
    heading: "Join Duckets as an Admin",
    role: "Duckets Admin",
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

test("signs up through a household invite without persisting its token", async () => {
  const user = userEvent.setup();
  const token = "private-household-token";
  const calls = installInviteFetch({
    invite: {
      household_name: "Known household",
      email: "invited@example.test",
      role: "member",
    },
  });
  window.history.replaceState({}, "", invitePath(token));

  render(<App />);
  await user.type(await screen.findByLabelText("Display name"), "Invited person");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Accept invite" }));

  expect(await screen.findByRole("heading", { name: "Where You Stand" })).not.toBeNull();
  expect(calls.find(({ method }) => method === "POST")?.body).toEqual({
    display_name: "Invited person",
    password: "a-made-up-password",
  });
  expect(window.location.pathname).toBe("/h/known");
  expect(JSON.stringify(localStorage)).not.toContain(token);
  expect(JSON.stringify(sessionStorage)).not.toContain(token);
  expect(window.location.href).not.toContain(token);
  expect(JSON.stringify(window.history.state)).not.toContain(token);
});

test("accepts an Admin invite and creates the first Admin membership", async () => {
  const user = userEvent.setup();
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

  expect(await screen.findByRole("heading", { name: "Create a household" })).not.toBeNull();
  expect(calls.find(({ method }) => method === "POST")?.body).toEqual({
    display_name: "First Admin",
    password: "a-made-up-password",
  });
  expect(window.location.href).not.toContain(token);
  expect(JSON.stringify(localStorage)).not.toContain(token);
  expect(JSON.stringify(sessionStorage)).not.toContain(token);
});

test("a signed-in invited account accepts with an empty body", async () => {
  const user = userEvent.setup();
  const calls = installInviteFetch({
    signedIn: true,
    invite: {
      household_name: "Known household",
      email: "invited@example.test",
      role: "member",
    },
    accept: () => Response.json({ id: "user-1" }),
  });
  window.history.replaceState({}, "", invitePath("signed-in-token"));

  render(<App />);
  expect(await screen.findByRole("heading", { name: "Join Known household" })).not.toBeNull();
  await waitFor(() => expect(screen.queryByLabelText("Display name")).toBeNull());
  await user.click(screen.getByRole("button", { name: "Accept invite" }));

  expect(await screen.findByRole("heading", { name: "Where You Stand" })).not.toBeNull();
  expect(calls.find(({ method }) => method === "POST")?.body).toEqual({});
});

test("sign_in_first asks for the bound email without putting the token in next", async () => {
  const user = userEvent.setup();
  const token = "existing-account-secret";
  installInviteFetch({
    invite: {
      household_name: "Known household",
      email: "invited@example.test",
      role: "member",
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
      role: "member",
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

test("an accepted invite retries only the auth refresh", async () => {
  const user = userEvent.setup();
  const token = "consumed-invite-token";
  const calls = installInviteFetch({
    invite: {
      household_name: "Known household",
      email: "invited@example.test",
      role: "member",
    },
    refreshFailures: 1,
  });
  window.history.replaceState({}, "", invitePath(token));

  render(<App />);
  await user.type(await screen.findByLabelText("Display name"), "Invited person");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Accept invite" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Invite accepted, but Duckets couldn't refresh your session. Try again.",
  );
  expect(screen.queryByLabelText("Password")).toBeNull();
  expect(calls.filter(({ method }) => method === "POST")).toHaveLength(1);

  await user.click(screen.getByRole("button", { name: "Try again" }));

  expect(await screen.findByRole("heading", { name: "Where You Stand" })).not.toBeNull();
  expect(calls.filter(({ method }) => method === "POST")).toHaveLength(1);
  expect(window.location.href).not.toContain(token);
});

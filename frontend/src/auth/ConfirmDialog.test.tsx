import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useLayoutEffect } from "react";
import { BrowserRouter, Link, Route, Routes } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { api, authChangeStorageKey, pageNavigation } from "../api/client";
import { AuthGate } from "./AuthGate";
import { confirmAction, needed } from "./ConfirmDialog";

type Call = {
  path: string;
  method: string;
  body: Record<string, unknown> | undefined;
};

function installConfirmFetch({
  confirm = () => new Response(null, { status: 204 }),
  protectedAction = () =>
    Response.json(
      { error: { code: "confirm_required", message: "ignored" } },
      { status: 403 },
    ),
  hasPassword = true,
  confirmOptions = () =>
    Response.json({
      challenge_id: "confirm-challenge",
      challenge: "AQID",
      rpId: "duckets.test",
      allowCredentials: [{ id: "BAUG", type: "public-key" }],
    }),
}: {
  confirm?: (call: Call) => Promise<Response> | Response;
  protectedAction?: (call: Call) => Promise<Response> | Response;
  hasPassword?: boolean;
  confirmOptions?: () => Promise<Response> | Response;
} = {}) {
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
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (path === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: true,
        has_password: hasPassword,
        totp_on: false,
      });
    }
    if (path === "/api/households") {
      return Response.json({
        households: [{ id: "known", name: "Known household", role: "admin" }],
      });
    }
    if (path === "/api/auth/confirm") return confirm(call);
    if (path === "/api/auth/confirm/options") return confirmOptions();
    if (path === "/api/auth/expired") {
      return Response.json(
        { error: { code: "signed_out", message: "ignored" } },
        { status: 401 },
      );
    }
    if (path === "/api/auth/sign-out") {
      return new Response(null, { status: 204 });
    }
    if (path === "/api/protected") return protectedAction(call);
    throw new Error(`Unexpected fetch: ${call.method} ${path}`);
  });
  vi.stubGlobal("fetch", fetch);
  return calls;
}

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

async function openWithHistory(previous = "/h/known/imports") {
  window.history.replaceState({}, "", previous);
  window.history.pushState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });
  // The frame is there first; its Imports comes with the household list.
  await waitFor(() => expect(screen.queryByText("Loading…")).toBeNull());
}

const openPersonMenu = () =>
  userEvent.click(screen.getByRole("button", { name: "Alex: your menu" }));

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
  await act(() => new Promise<void>((resolve) => setTimeout(resolve, 0)));
}

function held<T>() {
  let release!: (value: T) => void;
  const promise = new Promise<T>((resolve) => {
    release = resolve;
  });
  return { promise, release };
}

test("confirms once and retries the protected request with the same body", async () => {
  const user = userEvent.setup();
  let protectedCalls = 0;
  const calls = installConfirmFetch({
    protectedAction: () => {
      protectedCalls += 1;
      return protectedCalls === 1
        ? Response.json(
            { error: { code: "confirm_required", message: "ignored" } },
            { status: 403 },
          )
        : Response.json({ saved: true });
    },
  });
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  expect(await screen.findByRole("dialog", { name: "Confirm it's you" })).not.toBeNull();
  await user.type(screen.getByLabelText("Current password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));

  await expect(action).resolves.toEqual({ saved: true });
  const protectedRequests = calls.filter(({ path }) => path === "/api/protected");
  expect(protectedRequests).toHaveLength(2);
  expect(protectedRequests[1]).toEqual(protectedRequests[0]);
  expect(calls.find(({ path }) => path === "/api/auth/confirm")?.body).toEqual({
    password: "a-made-up-password",
  });
});

function installTwoActions() {
  const attempts = new Map<string, number>();
  // The server asks once for each, then allows it: it's within its confirmed window.
  return installConfirmFetch({
    protectedAction: (call) => {
      const name = String(call.body?.name);
      const count = (attempts.get(name) ?? 0) + 1;
      attempts.set(name, count);
      return count === 1 ? confirmRequired() : Response.json({ saved: name });
    },
  });
}

function sentNames(calls: Call[]) {
  return calls.filter(({ path }) => path === "/api/protected").map(({ body }) => body?.name);
}

test("one confirmation approves one action: a second one answered confirm_required is refused", async () => {
  const user = userEvent.setup();
  const calls = installTwoActions();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  const outcomes = Promise.allSettled([
    api.send("POST", "/api/protected", { name: "first" }),
    api.send("POST", "/api/protected", { name: "second" }),
  ]);
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(screen.getAllByRole("dialog")).toHaveLength(1);
  await user.type(dialog.querySelector("input")!, "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));

  await expect(outcomes).resolves.toMatchObject([
    { status: "fulfilled", value: { saved: "first" } },
    { status: "rejected", reason: { status: 403, code: "confirm_required" } },
  ]);
  expect(sentNames(calls)).toEqual(["first", "second", "first"]);
  expect(screen.queryByRole("dialog")).toBeNull();

  await expect(api.send("POST", "/api/protected", { name: "second" })).resolves.toEqual({
    saved: "second",
  });
});

test("one confirmation approves one action: a second confirmAction is cancelled", async () => {
  const user = userEvent.setup();
  const calls = installConfirmFetch({
    protectedAction: (call) => Response.json({ saved: call.body?.name }),
  });
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });
  const run = (name: string) =>
    confirmAction(needed`save the ${name} change`, () =>
      api.send("POST", "/api/protected", { name }),
    );

  const outcomes = Promise.allSettled([run("first"), run("second")]);
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(screen.getAllByRole("dialog")).toHaveLength(1);
  // It still names the one it approves, not the one that was refused.
  expect(screen.getByText(/^This is needed to/).textContent).toBe(
    "This is needed to save the \u2068first\u2069 change.",
  );
  await user.type(dialog.querySelector("input")!, "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));

  await expect(outcomes).resolves.toMatchObject([
    { status: "fulfilled", value: { saved: "first" } },
    { status: "rejected", reason: { message: "Confirmation cancelled" } },
  ]);
  expect(sentNames(calls)).toEqual(["first"]);
  expect(screen.queryByRole("dialog")).toBeNull();

  const again = run("second");
  again.catch(() => undefined);
  await user.type(await screen.findByLabelText("Current password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  await expect(again).resolves.toEqual({ saved: "second" });
  expect(calls.filter(({ path }) => path === "/api/auth/confirm")).toHaveLength(2);
});

test.each([
  [
    "what an action says it's for",
    () => confirmAction(needed`make a made-up change`, async () => "saved"),
    "This is needed to make a made-up change.",
  ],
  [
    "the words sent with a request",
    () => api.send("POST", "/api/protected", { value: 1 }, needed`send a made-up change`),
    "This is needed to send a made-up change.",
  ],
  [
    "a plain line when a request has no words",
    () => api.send("POST", "/api/protected", { value: 1 }),
    "This is needed to finish what you just started.",
  ],
])("the confirmation says %s", async (_name, act, line) => {
  installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  act().catch(() => undefined);
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(screen.getByText(/^This is needed to/).textContent).toBe(line);
  // Read out with the title, as the cursor starts in the field below it.
  expect(
    document.getElementById(dialog.getAttribute("aria-describedby") ?? "")?.textContent,
  ).toBe(line);
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
});

test.each([
  ["with right-to-left letters", "\u05d3\u05e0\u05d4 3", "\u05d3\u05e0\u05d4 3"],
  ["with a line separator", "Pat\u2028 \u2029Lee", "Pat Lee"],
  ["with tabs, line ends and wide spaces", "Pat\t\r\n\u00a0\u3000Lee", "Pat Lee"],
  ["with a control character that ends a line", "Pat\u001c\u0085Lee", "Pat Lee"],
  ["with an end mark of its own", "Pat\u2069 Lee", "Pat Lee"],
  ["with marks that turn the text around", "\u202ePat\u2067\u200f\u061c Lee\u202c", "Pat Lee"],
])("a name %s stays in its place in the words", async (_name, name, shown) => {
  installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  confirmAction(needed`remove ${name} from ${"Maple Street"}`, async () => "saved").catch(
    () => undefined,
  );
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(screen.getByText(/^This is needed to/).textContent).toBe(
    `This is needed to remove \u2068${shown}\u2069 from \u2068Maple Street\u2069.`,
  );
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
});

// Never run: the typecheck fails if words can be made without `needed`.
void (() => {
  // @ts-expect-error plain words
  void confirmAction(`remove ${"Pat"}`, async () => undefined);
  // @ts-expect-error plain words
  void api.send("DELETE", "/api/protected", undefined, `remove ${"Pat"}`);
});

test("a second confirm_required ends after one retry", async () => {
  const user = userEvent.setup();
  const calls = installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await user.type(screen.getByLabelText("Current password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));

  await expect(action).rejects.toMatchObject({ code: "confirm_required" });
  expect(calls.filter(({ path }) => path === "/api/protected")).toHaveLength(2);
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("confirm_failed stays local and the protected request is not replayed", async () => {
  const user = userEvent.setup();
  const calls = installConfirmFetch({
    confirm: () =>
      Response.json(
        {
          error: {
            code: "confirm_failed",
            message: "<img src=x onerror=alert(1)>",
          },
        },
        { status: 401 },
      ),
  });
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await user.type(screen.getByLabelText("Current password"), "wrong-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "That password doesn't match.",
  );
  const password = screen.getByLabelText<HTMLInputElement>("Current password");
  expect(password.getAttribute("aria-invalid")).toBe("true");
  expect(password.getAttribute("aria-describedby")).toBe(screen.getByRole("alert").id);
  expect(password.value).toBe("wrong-password");
  expect(calls.filter(({ path }) => path === "/api/protected")).toHaveLength(1);
  expect(window.location.pathname).toBe("/h/known");

  // The message was about that password, not the next one.
  await user.type(password, "2");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(password.getAttribute("aria-invalid")).toBeNull();
  expect(password.value).toBe("wrong-password2");
});

test("the confirmation's password can't be changed while it's checked", async () => {
  const user = userEvent.setup();
  const answer = held<Response>();
  installConfirmFetch({ confirm: () => answer.promise });
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });
  confirmAction(needed`save the change`, async () => "saved").catch(() => undefined);
  const password = await screen.findByLabelText<HTMLInputElement>("Current password");
  await user.type(password, "wrong-password{Enter}");
  await screen.findByRole("button", { name: "Confirming…" });

  await user.type(password, "2");
  expect(password).toMatchObject({ readOnly: true, value: "wrong-password" });

  await act(async () =>
    answer.release(
      Response.json({ error: { code: "confirm_failed", message: "ignored" } }, { status: 401 }),
    ),
  );
  expect(password.readOnly).toBe(false);
  expect(password.getAttribute("aria-invalid")).toBe("true");
});

test("a confirmation that failed for another reason doesn't mark the password", async () => {
  const user = userEvent.setup();
  installConfirmFetch({
    confirm: () =>
      Response.json({ error: { code: "busy_try_again", message: "ignored" } }, { status: 503 }),
  });
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  confirmAction(needed`save the change`, async () => "saved").catch(() => undefined);
  await user.type(await screen.findByLabelText("Current password"), "a-made-up-password{Enter}");

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets is busy. Try again later.",
  );
  expect(screen.getByLabelText("Current password").getAttribute("aria-invalid")).toBeNull();
});

test("cancelling an intercepted confirmation does not replay the protected request", async () => {
  const calls = installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

  await expect(action).rejects.toMatchObject({ code: "confirm_required" });
  expect(calls.filter(({ path }) => path === "/api/protected")).toHaveLength(1);
});

test("explicit confirm cancellation does not run its protected action", async () => {
  installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });
  const action = vi.fn(async () => "saved");

  const confirmation = confirmAction(needed`save the change`,action);
  confirmation.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

  await expect(confirmation).rejects.toBeTruthy();
  expect(action).not.toHaveBeenCalled();
});

test("traps confirmation focus and restores the invoking control", async () => {
  const user = userEvent.setup();
  installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });
  await openPersonMenu();
  const trigger = screen.getByRole("button", { name: "Sign out" });
  trigger.focus();

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  const input = await screen.findByLabelText("Current password");
  expect(document.activeElement).toBe(input);

  await user.tab({ shift: true });
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Cancel" }));
  await user.tab();
  expect(document.activeElement).toBe(input);
  await user.click(screen.getByRole("button", { name: "Cancel" }));

  await expect(action).rejects.toMatchObject({ code: "confirm_required" });
  expect(document.activeElement).toBe(trigger);
});

test("focuses the passkey action when password confirmation is unavailable", async () => {
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { get: vi.fn() } });
  installConfirmFetch({ hasPassword: false });
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });
  await openPersonMenu();
  const trigger = screen.getByRole("button", { name: "Sign out" });
  trigger.focus();

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  const passkey = await screen.findByRole("button", { name: "Use a passkey" });

  expect(document.activeElement).toBe(passkey);
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  await expect(action).rejects.toMatchObject({ code: "confirm_required" });
  expect(document.activeElement).toBe(trigger);
});

test("keeps focus in the dialog while confirmation is pending", async () => {
  const user = userEvent.setup();
  let resolveConfirm!: (response: Response) => void;
  const confirmation = new Promise<Response>((resolve) => {
    resolveConfirm = resolve;
  });
  installConfirmFetch({ confirm: () => confirmation });
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  await user.type(await screen.findByLabelText("Current password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  const dialog = screen.getByRole("dialog", { name: "Confirm it's you" });

  await user.tab();

  expect(dialog.contains(document.activeElement)).toBe(true);
  resolveConfirm(
    Response.json(
      { error: { code: "confirm_failed", message: "ignored" } },
      { status: 401 },
    ),
  );
  expect(await screen.findByRole("alert")).not.toBeNull();
  await user.click(screen.getByRole("button", { name: "Cancel" }));
});

test("keeps focus on a passkey-only dialog while its credential is pending", async () => {
  const user = userEvent.setup();
  let resolveCredential!: (credential: Credential) => void;
  const credentialRequest = new Promise<Credential>((resolve) => {
    resolveCredential = resolve;
  });
  const credential = {
    id: "pending-confirm-credential",
    rawId: Uint8Array.from([1, 2]).buffer,
    type: "public-key",
    response: {
      clientDataJSON: Uint8Array.from([3, 4]).buffer,
      authenticatorData: Uint8Array.from([5, 6]).buffer,
      signature: Uint8Array.from([7, 8]).buffer,
      userHandle: null,
    },
    getClientExtensionResults: () => ({}),
  } as unknown as Credential;
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", {
    credentials: {
      get: vi.fn(() => credentialRequest),
    },
  });
  installConfirmFetch({ hasPassword: false });
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  await user.click(await screen.findByRole("button", { name: "Use a passkey" }));
  const dialog = screen.getByRole("dialog", { name: "Confirm it's you" });
  await user.tab();

  expect(document.activeElement).toBe(dialog);
  resolveCredential(credential);
  await expect(action).rejects.toMatchObject({ code: "confirm_required" });
});

test("an explicit confirmation prompts again after the previous confirmation", async () => {
  const user = userEvent.setup();
  installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });
  const action = vi.fn(async () => "saved");

  const first = confirmAction(needed`save the change`,action);
  first.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await user.type(screen.getByLabelText("Current password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  await expect(first).resolves.toBe("saved");

  const second = confirmAction(needed`save the change`,action);
  second.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await user.type(screen.getByLabelText("Current password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  await expect(second).resolves.toBe("saved");

  expect(action).toHaveBeenCalledTimes(2);
});

test("a passwordless account can confirm with a passkey", async () => {
  const user = userEvent.setup();
  const credential = {
    id: "confirm-credential",
    rawId: Uint8Array.from([1, 2]).buffer,
    type: "public-key",
    response: {
      clientDataJSON: Uint8Array.from([3, 4]).buffer,
      authenticatorData: Uint8Array.from([5, 6]).buffer,
      signature: Uint8Array.from([7, 8]).buffer,
      userHandle: null,
    },
    getClientExtensionResults: () => ({}),
  };
  const get = vi.fn(async (_options: CredentialRequestOptions) => (
    credential as unknown as Credential
  ));
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { get } });
  let attempts = 0;
  const calls = installConfirmFetch({
    hasPassword: false,
    protectedAction: () => {
      attempts += 1;
      return attempts === 1
        ? Response.json(
            { error: { code: "confirm_required", message: "ignored" } },
            { status: 403 },
          )
        : Response.json({ saved: true });
    },
  });
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await user.click(screen.getByRole("button", { name: "Use a passkey" }));

  await expect(action).resolves.toEqual({ saved: true });
  expect(calls.find(({ path }) => path === "/api/auth/confirm")?.body).toMatchObject({
    challenge_id: "confirm-challenge",
    passkey: {
      id: "confirm-credential",
    },
  });
  expect(calls.filter(({ path }) => path === "/api/protected")).toHaveLength(2);
});

test("a passkey confirmation failure does not replay the protected request", async () => {
  const user = userEvent.setup();
  const credential = {
    id: "failed-confirm-credential",
    rawId: Uint8Array.from([1, 2]).buffer,
    type: "public-key",
    response: {
      clientDataJSON: Uint8Array.from([3, 4]).buffer,
      authenticatorData: Uint8Array.from([5, 6]).buffer,
      signature: Uint8Array.from([7, 8]).buffer,
      userHandle: null,
    },
    getClientExtensionResults: () => ({}),
  };
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", {
    credentials: {
      get: vi.fn(async () => credential as unknown as Credential),
    },
  });
  const calls = installConfirmFetch({
    hasPassword: false,
    confirm: () =>
      Response.json(
        { error: { code: "passkey_failed", message: "ignored" } },
        { status: 401 },
      ),
  });
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await user.click(screen.getByRole("button", { name: "Use a passkey" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "That passkey isn't recognised.",
  );
  expect(calls.filter(({ path }) => path === "/api/protected")).toHaveLength(1);
});

test("a signed_out response discards a pending confirmation and stale identity", async () => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await expect(api.get("/api/auth/expired")).rejects.toMatchObject({ code: "signed_out" });

  await expect(action).rejects.toMatchObject({ code: "confirm_required" });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(assign).toHaveBeenCalledWith("/sign-in?next=%2Fh%2Fknown");
});

test("an explicit sign-out discards the open confirmation", async () => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await openPersonMenu();
  await userEvent.click(screen.getByRole("button", { name: "Sign out" }));

  await expect(action).rejects.toMatchObject({ code: "confirm_required" });
  expect(assign).toHaveBeenCalledWith("/sign-in?next=%2Fh%2Fknown");
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("leaving the page closes the confirmation and sends nothing", async () => {
  const calls = installConfirmFetch({ protectedAction: () => Response.json({ saved: true }) });
  await openWithHistory();

  const action = confirmAction(needed`save the change`, () =>
    api.send("POST", "/api/protected", { value: 1 }),
  );
  action.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await goBack();

  expect(screen.queryByRole("dialog")).toBeNull();
  await expect(action).rejects.toBeTruthy();
  expect(calls.filter(({ path }) => path === "/api/protected")).toHaveLength(0);
});

test("a confirmation in flight when the page changes sends nothing", async () => {
  const user = userEvent.setup();
  const answer = held<Response>();
  const calls = installConfirmFetch({
    confirm: () => answer.promise,
    protectedAction: () => Response.json({ saved: true }),
  });
  await openWithHistory();

  const action = confirmAction(needed`save the change`, () =>
    api.send("POST", "/api/protected", { value: 1 }),
  );
  action.catch(() => undefined);
  await user.type(await screen.findByLabelText("Current password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  await goBack();
  answer.release(new Response(null, { status: 204 }));
  await settle();

  await expect(action).rejects.toBeTruthy();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(calls.filter(({ path }) => path === "/api/protected")).toHaveLength(0);
});

test("a search change keeps the confirmation open", async () => {
  const user = userEvent.setup();
  installConfirmFetch();
  await openWithHistory("/h/known?view=earlier#details");

  const action = confirmAction(needed`save the change`, async () => "saved");
  action.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await goBack();

  expect(window.location.search).toBe("?view=earlier");
  await user.type(screen.getByLabelText("Current password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  await expect(action).resolves.toBe("saved");
});

function confirmRequired() {
  return Response.json(
    { error: { code: "confirm_required", message: "ignored" } },
    { status: 403 },
  );
}

test.each([
  [
    "Back and Forward",
    async () => {
      await goBack();
      await goForward();
    },
  ],
  [
    "Back and Forward, twice",
    async () => {
      for (let visit = 0; visit < 2; visit += 1) {
        await goBack();
        await goForward();
      }
    },
  ],
  [
    "links through two other pages",
    async () => {
      for (const name of ["Imports", "Settings", "Home"]) {
        await userEvent.click(screen.getByRole("link", { name }));
      }
    },
  ],
])(
  "an answer that arrives after leaving and returning by %s opens no dialog",
  async (_name, leaveAndReturn) => {
    const answer = held<Response>();
    const calls = installConfirmFetch({ protectedAction: () => answer.promise });
    await openWithHistory();

    const action = api.send("POST", "/api/protected", { value: 1 });
    action.catch(() => undefined);
    await leaveAndReturn();
    expect(window.location.pathname).toBe("/h/known");
    answer.release(confirmRequired());
    await settle();

    expect(screen.queryByRole("dialog")).toBeNull();
    await expect(action).rejects.toMatchObject({ code: "confirm_required" });
    expect(calls.filter(({ path }) => path === "/api/protected")).toHaveLength(1);
  },
);

test("an answer that arrives after only the search and hash changed opens the dialog", async () => {
  const answer = held<Response>();
  installConfirmFetch({ protectedAction: () => answer.promise });
  await openWithHistory("/h/known?view=earlier#details");

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  await goBack();
  expect(window.location.search).toBe("?view=earlier");
  await goForward();
  answer.release(confirmRequired());

  expect(await screen.findByRole("dialog", { name: "Confirm it's you" })).not.toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  await expect(action).rejects.toMatchObject({ code: "confirm_required" });
});

function SendsAsItsDrawn({ done }: { done: (outcome: unknown) => void }) {
  useLayoutEffect(() => {
    void api.send("POST", "/api/protected", { name: "drawn" }).then(done, done);
  }, [done]);
  return null;
}

// No page sends this early today. One that does still gets its confirmation.
test("a request a new page sends as it's drawn belongs to that page", async () => {
  const user = userEvent.setup();
  const calls = installTwoActions();
  const done = vi.fn();
  window.history.replaceState({}, "", "/h/known");
  render(
    <QueryClientProvider client={new QueryClient()}>
      <BrowserRouter>
        <AuthGate>
          <Routes>
            <Route path="/h/known" element={<Link to="/h/next">Next page</Link>} />
            <Route path="/h/next" element={<SendsAsItsDrawn done={done} />} />
          </Routes>
        </AuthGate>
      </BrowserRouter>
    </QueryClientProvider>,
  );
  await user.click(await screen.findByRole("link", { name: "Next page" }));

  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await user.type(dialog.querySelector("input")!, "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));

  await waitFor(() => expect(done).toHaveBeenCalledWith({ saved: "drawn" }));
  expect(sentNames(calls)).toEqual(["drawn", "drawn"]);
});

test.each([
  ["succeeds", "confirmed", () => new Response(null, { status: 204 })],
  [
    "fails",
    "confirmed",
    () =>
      Response.json(
        { error: { code: "confirm_failed", message: "ignored" } },
        { status: 401 },
      ),
  ],
  ["succeeds", "cancelled", () => new Response(null, { status: 204 })],
])(
  "a late answer doesn't confirm the next page's action (the first %s, the next is %s)",
  async (_name, ending, lateAnswer) => {
    const user = userEvent.setup();
    const first = held<Response>();
    let confirmations = 0;
    const calls = installConfirmFetch({
      confirm: () => {
        confirmations += 1;
        return confirmations === 1 ? first.promise : new Response(null, { status: 204 });
      },
    });
    await openWithHistory();
    const abandoned = confirmAction(needed`save the change`, async () => "first");
    abandoned.catch(() => undefined);
    await user.type(await screen.findByLabelText("Current password"), "a-made-up-password");
    await user.click(screen.getByRole("button", { name: "Confirm" }));
    await goBack();

    const send = vi.fn(async () => "second");
    const next = confirmAction(needed`save the change`,send);
    next.catch(() => undefined);
    await screen.findByRole("dialog", { name: "Confirm it's you" });
    first.release(lateAnswer());
    await settle();

    expect(send).not.toHaveBeenCalled();
    expect(screen.queryByRole("alert")).toBeNull();
    const confirm = screen.getByRole("button", { name: "Confirm" });
    const cancel = screen.getByRole("button", { name: "Cancel" });
    expect(confirm.hasAttribute("disabled")).toBe(false);
    expect(cancel.hasAttribute("disabled")).toBe(false);
    if (ending === "cancelled") {
      await user.click(cancel);
      await expect(next).rejects.toThrow("Confirmation cancelled");
      expect(send).not.toHaveBeenCalled();
      expect(calls.filter(({ path }) => path === "/api/auth/confirm")).toHaveLength(1);
    } else {
      await user.type(screen.getByLabelText("Current password"), "a-made-up-password");
      await user.click(confirm);
      await expect(next).resolves.toBe("second");
    }
  },
);

test.each(["options", "credential"] as const)(
  "leaving while waiting for the passkey %s confirms nothing",
  async (awaited) => {
    const user = userEvent.setup();
    const hold = held<void>();
    const get = vi.fn(async () => {
      if (awaited === "credential") await hold.promise;
      return {
        id: "left-confirm-credential",
        rawId: Uint8Array.from([1, 2]).buffer,
        type: "public-key",
        response: {
          clientDataJSON: Uint8Array.from([3, 4]).buffer,
          authenticatorData: Uint8Array.from([5, 6]).buffer,
          signature: Uint8Array.from([7, 8]).buffer,
          userHandle: null,
        },
        getClientExtensionResults: () => ({}),
      } as unknown as Credential;
    });
    vi.stubGlobal("PublicKeyCredential", class {});
    vi.stubGlobal("navigator", { credentials: { get } });
    const options = vi.fn(async () => {
      if (awaited === "options") await hold.promise;
      return Response.json({
        challenge_id: "confirm-challenge",
        challenge: "AQID",
        rpId: "duckets.test",
        allowCredentials: [{ id: "BAUG", type: "public-key" }],
      });
    });
    const calls = installConfirmFetch({ hasPassword: false, confirmOptions: options });
    await openWithHistory();
    const action = confirmAction(needed`save the change`, async () => "saved");
    action.catch(() => undefined);
    await user.click(await screen.findByRole("button", { name: "Use a passkey" }));
    await waitFor(() => expect(awaited === "options" ? options : get).toHaveBeenCalled());

    await goBack();
    hold.release();
    await settle();

    expect(get).toHaveBeenCalledTimes(awaited === "options" ? 0 : 1);
    expect(calls.filter(({ path }) => path === "/api/auth/confirm")).toHaveLength(0);
  },
);

// Like a browser: one passkey prompt at a time, until it's answered or its signal aborts.
function installPasskeyPrompt() {
  let answerOpen: (() => void) | undefined;
  const get = vi.fn((options: CredentialRequestOptions) => {
    if (answerOpen) {
      return Promise.reject(new DOMException("A request is already pending.", "NotAllowedError"));
    }
    return new Promise<Credential>((resolve, reject) => {
      answerOpen = () => {
        answerOpen = undefined;
        resolve({
          id: "prompted-credential",
          rawId: Uint8Array.from([1, 2]).buffer,
          type: "public-key",
          response: {
            clientDataJSON: Uint8Array.from([3, 4]).buffer,
            authenticatorData: Uint8Array.from([5, 6]).buffer,
            signature: Uint8Array.from([7, 8]).buffer,
            userHandle: null,
          },
          getClientExtensionResults: () => ({}),
        } as unknown as Credential);
      };
      options.signal?.addEventListener("abort", () => {
        answerOpen = undefined;
        reject(new DOMException("The request was aborted.", "AbortError"));
      });
    });
  });
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { get } });
  return { get, answer: () => answerOpen?.() };
}

test.each([
  ["going Back", goBack],
  [
    "signing out",
    async () => {
      await openPersonMenu();
      await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
    },
  ],
  [
    "a sign-out in another tab",
    async () => {
      act(() => {
        window.dispatchEvent(
          new StorageEvent("storage", { key: authChangeStorageKey, newValue: "made-up" }),
        );
      });
    },
  ],
])("%s ends the browser's passkey prompt", async (_name, leave) => {
  vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  const prompt = installPasskeyPrompt();
  const calls = installConfirmFetch({ hasPassword: false });
  await openWithHistory();
  const action = confirmAction(needed`save the change`, async () => "saved");
  action.catch(() => undefined);
  await userEvent.click(await screen.findByRole("button", { name: "Use a passkey" }));
  await waitFor(() => expect(prompt.get).toHaveBeenCalledTimes(1));

  await leave();
  await settle();

  expect(prompt.get.mock.calls[0]?.[0].signal?.aborted).toBe(true);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();
  await expect(action).rejects.toThrow("Confirmation discarded");
  expect(calls.filter(({ path }) => path === "/api/auth/confirm")).toHaveLength(0);
});

test("after leaving a passkey prompt, the next page can open its own", async () => {
  const prompt = installPasskeyPrompt();
  const calls = installConfirmFetch({ hasPassword: false });
  await openWithHistory();
  const abandoned = confirmAction(needed`save the change`, async () => "first");
  abandoned.catch(() => undefined);
  await userEvent.click(await screen.findByRole("button", { name: "Use a passkey" }));
  await waitFor(() => expect(prompt.get).toHaveBeenCalledTimes(1));
  await goBack();

  const next = confirmAction(needed`save the change`, async () => "second");
  next.catch(() => undefined);
  await userEvent.click(await screen.findByRole("button", { name: "Use a passkey" }));
  await waitFor(() => expect(prompt.get).toHaveBeenCalledTimes(2));
  await settle();
  expect(screen.queryByRole("alert")).toBeNull();
  await act(async () => prompt.answer());

  await expect(next).resolves.toBe("second");
  expect(calls.filter(({ path }) => path === "/api/auth/confirm")).toHaveLength(1);
});

test("closing the dialog after a 401 confirmation failure never races a pending action", async () => {
  const user = userEvent.setup();
  installConfirmFetch({
    confirm: () =>
      Response.json(
        { error: { code: "confirm_failed", message: "ignored" } },
        { status: 401 },
      ),
  });
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Home" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await user.type(screen.getByLabelText("Current password"), "wrong");
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  await waitFor(() => expect(screen.getByRole("alert")).not.toBeNull());
  await user.click(screen.getByRole("button", { name: "Cancel" }));

  expect(screen.queryByRole("dialog")).toBeNull();
});

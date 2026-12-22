import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { api, pageNavigation } from "../api/client";
import { confirmAction } from "./ConfirmDialog";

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
      return Response.json({ households: [{ id: "known", name: "Known household" }] });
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

async function openWithHistory(previous = "/h/known/accounts") {
  window.history.replaceState({}, "", previous);
  window.history.pushState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Where You Stand" });
}

async function goBack() {
  await act(async () => {
    const popped = new Promise((resolve) =>
      window.addEventListener("popstate", resolve, { once: true }),
    );
    window.history.back();
    await popped;
  });
}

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
  await screen.findByRole("heading", { name: "Where You Stand" });

  const action = api.send("POST", "/api/protected", { value: 1 });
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

test("several confirm_required answers share one dialog and one confirmation", async () => {
  const user = userEvent.setup();
  const protectedAttempts = new Map<string, number>();
  const calls = installConfirmFetch({
    protectedAction: (call) => {
      const name = String(call.body?.name);
      const count = (protectedAttempts.get(name) ?? 0) + 1;
      protectedAttempts.set(name, count);
      return count === 1
        ? Response.json(
            { error: { code: "confirm_required", message: "ignored" } },
            { status: 403 },
          )
        : Response.json({ saved: name });
    },
  });
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Where You Stand" });

  const first = api.send("POST", "/api/protected", { name: "first" });
  const second = api.send("POST", "/api/protected", { name: "second" });
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(screen.getAllByRole("dialog")).toHaveLength(1);
  await user.type(dialog.querySelector("input")!, "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));

  await expect(Promise.all([first, second])).resolves.toEqual([
    { saved: "first" },
    { saved: "second" },
  ]);
  expect(calls.filter(({ path }) => path === "/api/auth/confirm")).toHaveLength(1);
});

test("a second confirm_required ends after one retry", async () => {
  const user = userEvent.setup();
  const calls = installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Where You Stand" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  const rejected = expect(action).rejects.toMatchObject({ code: "confirm_required" });
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await user.type(screen.getByLabelText("Current password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));

  await rejected;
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
  await screen.findByRole("heading", { name: "Where You Stand" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await user.type(screen.getByLabelText("Current password"), "wrong-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "That password doesn't match.",
  );
  expect(calls.filter(({ path }) => path === "/api/protected")).toHaveLength(1);
  expect(window.location.pathname).toBe("/h/known");
});

test("cancelling an intercepted confirmation does not replay the protected request", async () => {
  const calls = installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Where You Stand" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  const rejected = expect(action).rejects.toMatchObject({ code: "confirm_required" });
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

  await rejected;
  expect(calls.filter(({ path }) => path === "/api/protected")).toHaveLength(1);
});

test("explicit confirm cancellation does not run its protected action", async () => {
  installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Where You Stand" });
  const action = vi.fn(async () => "saved");

  const confirmation = confirmAction(action);
  const rejected = expect(confirmation).rejects.toBeTruthy();
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

  await rejected;
  expect(action).not.toHaveBeenCalled();
});

test("traps confirmation focus and restores the invoking control", async () => {
  const user = userEvent.setup();
  installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Where You Stand" });
  const trigger = screen.getByRole("button", { name: "Sign out" });
  trigger.focus();

  const action = api.send("POST", "/api/protected", { value: 1 });
  const rejected = expect(action).rejects.toMatchObject({ code: "confirm_required" });
  const input = await screen.findByLabelText("Current password");
  expect(document.activeElement).toBe(input);

  await user.tab({ shift: true });
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Cancel" }));
  await user.tab();
  expect(document.activeElement).toBe(input);
  await user.click(screen.getByRole("button", { name: "Cancel" }));

  await rejected;
  expect(document.activeElement).toBe(trigger);
});

test("focuses the passkey action when password confirmation is unavailable", async () => {
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { get: vi.fn() } });
  installConfirmFetch({ hasPassword: false });
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Where You Stand" });
  const trigger = screen.getByRole("button", { name: "Sign out" });
  trigger.focus();

  const action = api.send("POST", "/api/protected", { value: 1 });
  const rejected = expect(action).rejects.toMatchObject({ code: "confirm_required" });
  const passkey = await screen.findByRole("button", { name: "Use a passkey" });

  expect(document.activeElement).toBe(passkey);
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  await rejected;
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
  await screen.findByRole("heading", { name: "Where You Stand" });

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
  await screen.findByRole("heading", { name: "Where You Stand" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  const rejected = expect(action).rejects.toMatchObject({ code: "confirm_required" });
  await user.click(await screen.findByRole("button", { name: "Use a passkey" }));
  const dialog = screen.getByRole("dialog", { name: "Confirm it's you" });
  await user.tab();

  expect(document.activeElement).toBe(dialog);
  resolveCredential(credential);
  await rejected;
});

test("an explicit confirmation prompts again after the previous confirmation", async () => {
  const user = userEvent.setup();
  installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Where You Stand" });
  const action = vi.fn(async () => "saved");

  const first = confirmAction(action);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await user.type(screen.getByLabelText("Current password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  await expect(first).resolves.toBe("saved");

  const second = confirmAction(action);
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
  await screen.findByRole("heading", { name: "Where You Stand" });

  const action = api.send("POST", "/api/protected", { value: 1 });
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
  await screen.findByRole("heading", { name: "Where You Stand" });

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
  await screen.findByRole("heading", { name: "Where You Stand" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  const rejected = expect(action).rejects.toMatchObject({ code: "confirm_required" });
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await expect(api.get("/api/auth/expired")).rejects.toMatchObject({ code: "signed_out" });

  await rejected;
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(assign).toHaveBeenCalledWith("/sign-in?next=%2Fh%2Fknown");
});

test("an explicit sign-out discards the open confirmation", async () => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  installConfirmFetch();
  window.history.replaceState({}, "", "/h/known");
  render(<App />);
  await screen.findByRole("heading", { name: "Where You Stand" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  const rejected = expect(action).rejects.toMatchObject({ code: "confirm_required" });
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await userEvent.click(screen.getByRole("button", { name: "Sign out" }));

  await rejected;
  expect(assign).toHaveBeenCalledWith("/sign-in?next=%2Fh%2Fknown");
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("leaving the page closes the confirmation and sends nothing", async () => {
  const calls = installConfirmFetch({ protectedAction: () => Response.json({ saved: true }) });
  await openWithHistory();

  const action = confirmAction(() => api.send("POST", "/api/protected", { value: 1 }));
  const rejected = expect(action).rejects.toBeTruthy();
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await goBack();

  expect(screen.queryByRole("dialog")).toBeNull();
  await rejected;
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

  const action = confirmAction(() => api.send("POST", "/api/protected", { value: 1 }));
  const rejected = expect(action).rejects.toBeTruthy();
  await user.type(await screen.findByLabelText("Current password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  await goBack();
  answer.release(new Response(null, { status: 204 }));
  await settle();

  await rejected;
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(calls.filter(({ path }) => path === "/api/protected")).toHaveLength(0);
});

test("a search change keeps the confirmation open", async () => {
  const user = userEvent.setup();
  installConfirmFetch();
  await openWithHistory("/h/known?view=earlier#details");

  const action = confirmAction(async () => "saved");
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await goBack();

  expect(window.location.search).toBe("?view=earlier");
  await user.type(screen.getByLabelText("Current password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  await expect(action).resolves.toBe("saved");
});

test.each([
  ["succeeds", () => new Response(null, { status: 204 })],
  [
    "fails",
    () =>
      Response.json(
        { error: { code: "confirm_failed", message: "ignored" } },
        { status: 401 },
      ),
  ],
])(
  "a late answer doesn't confirm the next page's action (the first %s)",
  async (_name, lateAnswer) => {
    const user = userEvent.setup();
    const first = held<Response>();
    let confirmations = 0;
    installConfirmFetch({
      confirm: () => {
        confirmations += 1;
        return confirmations === 1 ? first.promise : new Response(null, { status: 204 });
      },
    });
    await openWithHistory();
    const abandoned = confirmAction(async () => "first");
    abandoned.catch(() => undefined);
    await user.type(await screen.findByLabelText("Current password"), "a-made-up-password");
    await user.click(screen.getByRole("button", { name: "Confirm" }));
    await goBack();

    const send = vi.fn(async () => "second");
    const next = confirmAction(send);
    next.catch(() => undefined);
    await screen.findByRole("dialog", { name: "Confirm it's you" });
    first.release(lateAnswer());
    await settle();

    expect(send).not.toHaveBeenCalled();
    expect(screen.queryByRole("alert")).toBeNull();
    const confirm = screen.getByRole("button", { name: "Confirm" });
    expect(confirm.hasAttribute("disabled")).toBe(false);
    expect(screen.getByRole("button", { name: "Cancel" }).hasAttribute("disabled")).toBe(false);
    await user.type(screen.getByLabelText("Current password"), "a-made-up-password");
    await user.click(confirm);
    await expect(next).resolves.toBe("second");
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
    const action = confirmAction(async () => "saved");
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
  await screen.findByRole("heading", { name: "Where You Stand" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  action.catch(() => undefined);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await user.type(screen.getByLabelText("Current password"), "wrong");
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  await waitFor(() => expect(screen.getByRole("alert")).not.toBeNull());
  await user.click(screen.getByRole("button", { name: "Cancel" }));

  expect(screen.queryByRole("dialog")).toBeNull();
});

import { focusManager } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { authChangeStorageKey, pageNavigation } from "../api/client";
import * as webauthn from "./webauthn";

type FetchCall = {
  method: string;
  path: string;
  body: Record<string, unknown> | undefined;
};

function appUser() {
  return {
    id: "user-1",
    email: "alex@example.test",
    display_name: "Alex",
    is_admin: true,
    has_password: true,
    totp_on: true,
  };
}

function jsonBody(init: RequestInit | undefined): Record<string, unknown> | undefined {
  return init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : undefined;
}

function installSignInFetch(
  signIn: (call: FetchCall) => Promise<Response> | Response,
  passkeyOptions?: (call: FetchCall) => Promise<Response> | Response,
  setupNeeded = false,
  signedInAlready = false,
) {
  let signedIn = signedInAlready;
  let checksFail = false;
  const calls: FetchCall[] = [];
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    const call = { method: init?.method ?? "GET", path, body: jsonBody(init) };
    calls.push(call);

    if (path === "/api/auth/state") {
      if (checksFail) throw new TypeError("Failed to fetch");
      return Response.json({ setup_needed: setupNeeded, signed_in: signedIn });
    }
    if (path.startsWith("/api/auth/reset/")) {
      return Response.json({ expires_at: "2026-12-22T17:00:00+00:00" });
    }
    if (path === "/api/auth/me") return Response.json(appUser());
    if (path === "/api/households") {
      return Response.json({ households: [{ id: "known", name: "Known household" }] });
    }
    if (path === "/api/auth/sign-in") {
      const response = await signIn(call);
      if (response.ok) signedIn = true;
      return response;
    }
    if (path === "/api/auth/sign-in/code") {
      const response = await signIn(call);
      if (response.ok) signedIn = true;
      return response;
    }
    if (path === "/api/auth/passkey/sign-in/options") {
      if (passkeyOptions) return passkeyOptions(call);
      return Response.json({
        challenge_id: "challenge-1",
        challenge: "AQID",
        rpId: "duckets.test",
        userVerification: "required",
        allowCredentials: [{ id: "BAUG", type: "public-key" }],
      });
    }
    if (path === "/api/auth/passkey/sign-in") {
      const response = await signIn(call);
      if (response.ok) signedIn = true;
      return response;
    }
    throw new Error(`Unexpected fetch: ${call.method} ${path}`);
  });
  vi.stubGlobal("fetch", fetch);
  return {
    calls,
    fetch,
    signInElsewhere: () => {
      signedIn = true;
    },
    failChecks: () => {
      checksFail = true;
    },
  };
}

function bytes(buffer: BufferSource): number[] {
  return Array.from(
    ArrayBuffer.isView(buffer)
      ? new Uint8Array(buffer.buffer, buffer.byteOffset, buffer.byteLength)
      : new Uint8Array(buffer),
  );
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
  focusManager.setFocused(undefined);
});

test.each([
  ["?next=%2Fh%2Fknown%2Faccounts", "/h/known/accounts"],
  // Without a safe `next` it's `/`, which opens the only household.
  ["", "/h/known"],
  [`?next=${encodeURIComponent("//evil.test/household")}`, "/h/known"],
])("a signed-in person is sent on from the sign-in page (%s)", async (search, destination) => {
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  installSignInFetch(() => Response.json({ id: "user-1" }), undefined, false, true);
  window.history.replaceState({}, "", `/sign-in${search}`);
  const entries = window.history.length;

  render(<App />);

  await waitFor(() => expect(window.location.pathname).toBe(destination));
  expect(screen.queryByLabelText("Email")).toBeNull();
  expect(window.history.length).toBe(entries);
  expect(load).not.toHaveBeenCalled();
});

function held<T>() {
  let release!: (value: T) => void;
  const promise = new Promise<T>((resolve) => {
    release = resolve;
  });
  return { promise, release };
}

async function settle() {
  await act(() => new Promise<void>((resolve) => setTimeout(resolve, 10)));
}

// Back moves within the app, without loading the page afresh.
async function goBack() {
  await act(async () => {
    const popped = new Promise((resolve) =>
      window.addEventListener("popstate", resolve, { once: true }),
    );
    window.history.back();
    await popped;
  });
}

const checks = (calls: FetchCall[]) =>
  calls.filter(({ path }) => path === "/api/auth/state").length;

test.each([
  ["the same person is left alone", () => Response.json({ id: "user-1" }), []],
  ["someone else's answer loads the current page", () => Response.json({ id: "user-2" }), [[]]],
  ["an answer with no id loads the current page", () => new Response(null, { status: 204 }), [[]]],
])(
  "a sign-in that finishes after the page was sent on: %s",
  async (_name, answer, loads) => {
    const user = userEvent.setup();
    const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
    const reply = held<Response>();
    const { calls, signInElsewhere } = installSignInFetch(() => reply.promise);
    window.history.replaceState({}, "", "/sign-in?next=%2Fhouseholds%2Fnew");

    render(<App />);
    await user.type(await screen.findByLabelText("Email"), "alex@example.test");
    await user.type(screen.getByLabelText("Password"), "a-made-up-password");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(calls.some(({ path }) => path === "/api/auth/sign-in")).toBe(true));

    signInElsewhere();
    focusManager.setFocused(false);
    act(() => focusManager.setFocused(true));
    const name = await screen.findByLabelText("Name");
    await user.type(name, "Made-up name");
    const checksBefore = checks(calls);
    expect(localStorage.getItem(authChangeStorageKey)).toBeNull();
    reply.release(answer());
    await settle();

    expect(load.mock.calls).toEqual(loads);
    expect(localStorage.getItem(authChangeStorageKey)).not.toBeNull();
    expect(checks(calls)).toBe(checksBefore);
    expect(screen.getByLabelText("Name")).toBe(name);
    expect(name).toHaveProperty("value", "Made-up name");
  },
);

test.each([
  ["with an id", () => Response.json({ id: "user-1" }), false],
  ["with no id", () => new Response(null, { status: 204 }), false],
  ["and the check after it fails", () => Response.json({ id: "user-1" }), true],
])(
  "a sign-in finishing while a half-filled reset form is open keeps the form (%s)",
  async (_name, answer, checkFails) => {
    const user = userEvent.setup();
    const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
    const reply = held<Response>();
    const { calls, failChecks } = installSignInFetch(() => reply.promise);
    window.history.replaceState({}, "", "/reset/made-up-token");
    window.history.pushState({}, "", "/sign-in");

    render(<App />);
    await user.type(await screen.findByLabelText("Email"), "alex@example.test");
    await user.type(screen.getByLabelText("Password"), "a-made-up-password");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    await goBack();
    const password = await screen.findByLabelText("New password");
    await user.type(password, "half-filled");
    const checksBefore = checks(calls);
    if (checkFails) failChecks();
    reply.release(answer());

    await waitFor(() => expect(checks(calls)).toBe(checksBefore + 1));
    await settle();
    expect(calls.some(({ path }) => path === "/api/auth/me")).toBe(!checkFails);
    expect(load).not.toHaveBeenCalled();
    expect(localStorage.getItem(authChangeStorageKey)).not.toBeNull();
    expect(window.location.pathname).toBe("/reset/made-up-token");
    expect(screen.getByLabelText("New password")).toBe(password);
    expect(password).toHaveProperty("value", "half-filled");
  },
);

test("a passkey sign-in left part way through is one visit", async () => {
  const user = userEvent.setup();
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  const get = vi.fn(async () => ({
    id: "credential-json-id",
    rawId: Uint8Array.from([9, 10]).buffer,
    type: "public-key",
    response: {
      clientDataJSON: Uint8Array.from([11, 12]).buffer,
      authenticatorData: Uint8Array.from([13, 14]).buffer,
      signature: Uint8Array.from([15, 16]).buffer,
      userHandle: null,
    },
    getClientExtensionResults: () => ({}),
  }));
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { get } });
  const options = held<Response>();
  const { calls } = installSignInFetch(
    () => Response.json({ id: "user-1" }),
    () => options.promise,
  );
  window.history.replaceState({}, "", "/reset/made-up-token");
  window.history.pushState({}, "", "/sign-in");

  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Use a passkey" }));
  await goBack();
  const password = await screen.findByLabelText("New password");
  await user.type(password, "half-filled");
  options.release(Response.json({ challenge_id: "challenge-1", challenge: "AQID" }));

  await waitFor(() => expect(calls.some(({ path }) => path === "/api/auth/me")).toBe(true));
  await settle();
  expect(load).not.toHaveBeenCalled();
  expect(password.isConnected).toBe(true);
  expect(password).toHaveProperty("value", "half-filled");
});

test.each([
  ["password", "/api/auth/sign-in"],
  ["code", "/api/auth/sign-in/code"],
  ["passkey", "/api/auth/passkey/sign-in"],
])(
  "Back from one destination to another during a slow sign-in loads the one open now (%s)",
  async (way, slowPath) => {
    const user = userEvent.setup();
    const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
    vi.stubGlobal("PublicKeyCredential", class {});
    vi.stubGlobal("navigator", {
      credentials: {
        get: vi.fn(async () => ({
          id: "credential-json-id",
          rawId: Uint8Array.from([9, 10]).buffer,
          type: "public-key",
          response: {
            clientDataJSON: Uint8Array.from([11, 12]).buffer,
            authenticatorData: Uint8Array.from([13, 14]).buffer,
            signature: Uint8Array.from([15, 16]).buffer,
            userHandle: null,
          },
          getClientExtensionResults: () => ({}),
        })),
      },
    });
    const reply = held<Response>();
    const { calls } = installSignInFetch((call) =>
      call.path === slowPath
        ? reply.promise
        : Response.json(
            { error: { code: "code_needed", message: "ignored" }, ticket: "made-up-ticket" },
            { status: 401 },
          ),
    );
    window.history.replaceState({}, "", "/sign-in?next=%2Fhouseholds%2Fnew");
    window.history.pushState({}, "", "/sign-in?next=%2Fh%2Fknown%2Faccounts");

    render(<App />);
    if (way === "passkey") {
      await user.click(await screen.findByRole("button", { name: "Use a passkey" }));
    } else {
      await user.type(await screen.findByLabelText("Email"), "alex@example.test");
      await user.type(screen.getByLabelText("Password"), "a-made-up-password");
      await user.click(screen.getByRole("button", { name: "Sign in" }));
    }
    if (way === "code") {
      await user.type(await screen.findByLabelText("Authenticator code"), "123456");
      await user.click(screen.getByRole("button", { name: "Submit code" }));
    }
    await waitFor(() => expect(calls.some(({ path }) => path === slowPath)).toBe(true));
    await goBack();
    expect(window.location.search).toBe("?next=%2Fhouseholds%2Fnew");
    reply.release(Response.json({ id: "user-1" }));

    await waitFor(() => expect(load).toHaveBeenCalled());
    expect(load.mock.calls).toEqual([["/households/new"]]);
  },
);

test("hides the passkey action when WebAuthn is unavailable", async () => {
  installSignInFetch(() => Response.json({ id: "user-1" }));
  window.history.replaceState({}, "", "/sign-in");

  render(<App />);

  expect(await screen.findByLabelText("Password")).not.toBeNull();
  expect(screen.queryByRole("button", { name: "Use a passkey" })).toBeNull();
});

test("shows the IP passkey guidance when WebAuthn is unavailable", async () => {
  vi.spyOn(webauthn, "passkeysNeedAName").mockReturnValue(true);
  installSignInFetch(() => Response.json({ id: "user-1" }));
  window.history.replaceState({}, "", "/sign-in");

  render(<App />);

  expect(await screen.findByText(
    "Passkeys need a supported name and port. You can still use a password.",
  )).not.toBeNull();
  expect(screen.queryByRole("button", { name: "Use a passkey" })).toBeNull();
});

test("sign-in before setup links to setup without redirecting", async () => {
  installSignInFetch(() => Response.json({ id: "user-1" }), undefined, true);
  window.history.replaceState({}, "", "/sign-in?next=%2Fh%2Fknown");

  render(<App />);

  expect(await screen.findByText("Duckets isn't set up yet.")).not.toBeNull();
  expect(screen.getByRole("link", { name: "Set up Duckets" }).getAttribute("href")).toBe(
    "/setup",
  );
  expect(screen.queryByLabelText("Email")).toBeNull();
  expect(window.location.pathname).toBe("/sign-in");
  expect(new URLSearchParams(window.location.search).get("next")).toBe("/h/known");
});

test("signs in with a password and loads the checked destination", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const { calls } = installSignInFetch(() => Response.json({ id: "user-1" }));
  window.history.replaceState({}, "", "/sign-in?next=%2Fh%2Fknown%2Faccounts");

  render(<App />);

  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  expect(screen.getByLabelText("Password").getAttribute("autocomplete")).toBe(
    "current-password",
  );
  await user.click(screen.getByRole("button", { name: "Sign in" }));

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/h/known/accounts"));
  expect(calls).toContainEqual({
    method: "POST",
    path: "/api/auth/sign-in",
    body: { email: "alex@example.test", password: "a-made-up-password" },
  });
});

test("asks for a code and sends only one ticket request at a time", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  let resolveCode!: (response: Response) => void;
  const codeResponse = new Promise<Response>((resolve) => {
    resolveCode = resolve;
  });
  const { calls } = installSignInFetch((call) => {
    if (call.path.endsWith("/sign-in/code")) return codeResponse;
    return Response.json(
      {
        error: { code: "code_needed", message: "ignored server text" },
        ticket: "kept-only-in-form",
      },
      { status: 401 },
    );
  });
  window.history.replaceState({}, "", "/sign-in");

  render(<App />);

  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  await user.type(
    await screen.findByLabelText("Authenticator code"),
    "123456",
  );
  expect(screen.getByLabelText("Authenticator code").getAttribute("autocomplete")).toBe(
    "one-time-code",
  );
  await user.dblClick(screen.getByRole("button", { name: "Submit code" }));

  await waitFor(() => {
    expect(calls.filter(({ path }) => path.endsWith("/sign-in/code"))).toHaveLength(1);
  });
  expect(calls.find(({ path }) => path.endsWith("/sign-in/code"))?.body).toEqual({
    ticket: "kept-only-in-form",
    code: "123456",
  });
  expect(window.location.href).not.toContain("kept-only-in-form");
  expect(localStorage.getItem("duckets.signInTicket")).toBeNull();
  resolveCode(Response.json({ id: "user-1" }));
  await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
});

test("a wrong authenticator code keeps the active ticket in the form", async () => {
  const user = userEvent.setup();
  const { calls } = installSignInFetch((call) => {
    if (call.path.endsWith("/sign-in/code")) {
      return Response.json(
        { error: { code: "sign_in_failed", message: "ignored" } },
        { status: 401 },
      );
    }
    return Response.json(
      {
        error: { code: "code_needed", message: "ignored" },
        ticket: "active-ticket",
      },
      { status: 401 },
    );
  });
  window.history.replaceState({}, "", "/sign-in");

  render(<App />);
  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  await user.type(await screen.findByLabelText("Authenticator code"), "000000");
  await user.click(screen.getByRole("button", { name: "Submit code" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "That code isn't right. After 10 wrong tries, the password is locked until a Duckets Admin resets it. Passkeys still work.",
  );
  const code = screen.getByLabelText<HTMLInputElement>("Authenticator code");
  // Said about the code, which stays as typed.
  expect(code.getAttribute("aria-invalid")).toBe("true");
  expect(code.getAttribute("aria-describedby")).toBe(screen.getByRole("alert").id);
  expect(code.value).toBe("000000");
  expect(calls.filter(({ path }) => path.endsWith("/sign-in/code"))[0]?.body).toEqual({
    ticket: "active-ticket",
    code: "000000",
  });
  expect(window.location.href).not.toContain("active-ticket");

  // Going back to the password doesn't take the warning away.
  await user.click(screen.getByRole("button", { name: "Use password again" }));
  expect(screen.getByRole("alert").textContent).toMatch(/^That code isn't right\./);
  expect(screen.getByLabelText("Password").getAttribute("aria-invalid")).toBeNull();
});

test("typing another code takes the last one's message away", async () => {
  const user = userEvent.setup();
  installSignInFetch((call) =>
    Response.json(
      call.path.endsWith("/sign-in/code")
        ? { error: { code: "sign_in_failed", message: "ignored" } }
        : { error: { code: "code_needed", message: "ignored" }, ticket: "active-ticket" },
      { status: 401 },
    ),
  );
  window.history.replaceState({}, "", "/sign-in");
  render(<App />);
  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password{Enter}");
  const code = await screen.findByLabelText<HTMLInputElement>("Authenticator code");
  await user.type(code, "000000{Enter}");
  await screen.findByRole("alert");

  await user.type(code, "{Backspace}1");

  expect(screen.queryByRole("alert")).toBeNull();
  expect(code.getAttribute("aria-invalid")).toBeNull();
  expect(code.value).toBe("000001");
  // Nor does it come back with the password.
  await user.click(screen.getByRole("button", { name: "Use password again" }));
  expect(screen.queryByRole("alert")).toBeNull();
});

test("the sign-in fields can't be changed while they're checked", async () => {
  const user = userEvent.setup();
  const signIn = held<Response>();
  const second = held<Response>();
  installSignInFetch((call) =>
    call.path.endsWith("/sign-in/code") ? second.promise : signIn.promise,
  );
  window.history.replaceState({}, "", "/sign-in");
  render(<App />);
  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password{Enter}");
  await screen.findByRole("button", { name: "Signing in…" });
  for (const [label, value] of [
    ["Email", "alex@example.test"],
    ["Password", "a-made-up-password"],
  ]) {
    const field = screen.getByLabelText<HTMLInputElement>(label);
    await user.type(field, "x");
    expect(field).toMatchObject({ readOnly: true, value });
  }

  await act(async () =>
    signIn.release(
      Response.json(
        { error: { code: "code_needed", message: "ignored" }, ticket: "active-ticket" },
        { status: 401 },
      ),
    ),
  );
  const code = screen.getByLabelText<HTMLInputElement>("Authenticator code");
  await user.type(code, "123456{Enter}");
  await screen.findByRole("button", { name: "Submitting…" });
  await user.type(code, "7");
  expect(code).toMatchObject({ readOnly: true, value: "123456" });

  await act(async () =>
    second.release(
      Response.json({ error: { code: "sign_in_failed", message: "ignored" } }, { status: 401 }),
    ),
  );
  expect(code.readOnly).toBe(false);
});

test("a code that couldn't be checked isn't called wrong", async () => {
  const user = userEvent.setup();
  installSignInFetch((call) =>
    call.path.endsWith("/sign-in/code")
      ? Response.json({ error: { code: "busy_try_again", message: "ignored" } }, { status: 503 })
      : Response.json(
          { error: { code: "code_needed", message: "ignored" }, ticket: "active-ticket" },
          { status: 401 },
        ),
  );
  window.history.replaceState({}, "", "/sign-in");

  render(<App />);
  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  await user.type(await screen.findByLabelText("Authenticator code"), "123456{Enter}");

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets is busy. Try again later.",
  );
  expect(screen.getByLabelText("Authenticator code").getAttribute("aria-invalid")).toBeNull();
});

test("a successful code sign-in loads the destination and drops the ticket", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const { calls } = installSignInFetch(
    (call) => {
      if (call.path.endsWith("/sign-in/code")) return new Response(null, { status: 204 });
      return Response.json(
        {
          error: { code: "code_needed", message: "ignored" },
          ticket: "spent-ticket",
        },
        { status: 401 },
      );
    },
    undefined,
    false,
  );
  window.history.replaceState({}, "", "/sign-in?next=%2Fh%2Fknown%2Faccounts");

  render(<App />);
  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  await user.type(await screen.findByLabelText("Authenticator code"), "123456");
  await user.click(screen.getByRole("button", { name: "Submit code" }));

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/h/known/accounts"));
  expect(screen.queryByLabelText("Authenticator code")).toBeNull();
  expect(calls.filter(({ path }) => path.endsWith("/sign-in/code"))).toHaveLength(1);
});

test("a passkey failure uses passkey copy and keeps password sign-in available", async () => {
  const user = userEvent.setup();
  const credential = {
    id: "credential-json-id",
    rawId: Uint8Array.from([9, 10]).buffer,
    type: "public-key",
    authenticatorAttachment: "platform",
    response: {
      clientDataJSON: Uint8Array.from([11, 12]).buffer,
      authenticatorData: Uint8Array.from([13, 14]).buffer,
      signature: Uint8Array.from([15, 16]).buffer,
      userHandle: Uint8Array.from([17, 18]).buffer,
    },
    getClientExtensionResults: () => ({
      prf: { results: { first: Uint8Array.from([19, 20]).buffer } },
    }),
  };
  const get = vi.fn(async (_options: CredentialRequestOptions) => (
    credential as unknown as Credential
  ));
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { get } });
  installSignInFetch(() =>
    Response.json(
      { error: { code: "sign_in_failed", message: "ignored" } },
      { status: 401 },
    ),
  );
  window.history.replaceState({}, "", "/sign-in");

  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Use a passkey" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "That passkey didn't work. Try again or use your password.",
  );
  expect(screen.getByLabelText("Password")).not.toBeNull();
});

test("signs in with a passkey and decodes every WebAuthn input", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const credential = {
    id: "credential-json-id",
    rawId: Uint8Array.from([9, 10]).buffer,
    type: "public-key",
    authenticatorAttachment: "platform",
    response: {
      clientDataJSON: Uint8Array.from([11, 12]).buffer,
      authenticatorData: Uint8Array.from([13, 14]).buffer,
      signature: Uint8Array.from([15, 16]).buffer,
      userHandle: Uint8Array.from([17, 18]).buffer,
    },
    getClientExtensionResults: () => ({
      prf: { results: { first: Uint8Array.from([19, 20]).buffer } },
    }),
  };
  const get = vi.fn(async (_options: CredentialRequestOptions) => (
    credential as unknown as Credential
  ));
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { get } });
  const { calls } = installSignInFetch(() => Response.json({ id: "user-1" }));
  window.history.replaceState({}, "", "/sign-in");

  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Use a passkey" }));

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
  const options = get.mock.calls[0]![0].publicKey as {
    challenge: BufferSource;
    allowCredentials: Array<{ id: BufferSource }>;
  };
  expect(bytes(options.challenge)).toEqual([1, 2, 3]);
  expect(bytes(options.allowCredentials[0].id)).toEqual([4, 5, 6]);
  expect(calls.find(({ path }) => path === "/api/auth/passkey/sign-in")?.body).toEqual({
    challenge_id: "challenge-1",
    passkey: {
      id: "credential-json-id",
      rawId: "CQo",
      type: "public-key",
      authenticatorAttachment: "platform",
      response: {
        clientDataJSON: "Cww",
        authenticatorData: "DQ4",
        signature: "DxA",
        userHandle: "ERI",
      },
    },
  });
});

test("shows a fixed sign-in error and never renders server text", async () => {
  const user = userEvent.setup();
  installSignInFetch(() =>
    Response.json(
      {
        error: {
          code: "sign_in_failed",
          message: "<img src=x onerror=alert(1)>",
        },
      },
      { status: 401 },
    ),
  );
  window.history.replaceState({}, "", "/sign-in");

  render(<App />);
  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "wrong-password");
  await user.click(screen.getByRole("button", { name: "Sign in" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "That email and password don't match. After 10 wrong tries, the password is locked until a Duckets Admin resets it. Passkeys still work.",
  );
  expect(screen.queryByText("<img src=x onerror=alert(1)>")).toBeNull();
  expect(window.location.pathname).toBe("/sign-in");
  // Either could be wrong, so neither field is marked.
  for (const label of ["Email", "Password"]) {
    expect(screen.getByLabelText(label).getAttribute("aria-invalid")).toBeNull();
  }
});

test("explains a rate limit with Retry-After instead of server text", async () => {
  const user = userEvent.setup();
  installSignInFetch(() =>
    Response.json(
      { error: { code: "too_many_attempts", message: "server text" } },
      { status: 429, headers: { "Retry-After": "17" } },
    ),
  );
  window.history.replaceState({}, "", "/sign-in");

  render(<App />);
  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "wrong-password");
  await user.click(screen.getByRole("button", { name: "Sign in" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Too many attempts. Try again in 17 seconds.",
  );
});

test("keeps password sign-in available and explains passkey host errors", async () => {
  const user = userEvent.setup();
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", {
    credentials: {
      get: vi.fn(),
    },
  });
  installSignInFetch(
    () => Response.json({ id: "user-1" }),
    () =>
      Response.json(
        { error: { code: "passkeys_need_a_name", message: "server text" } },
        { status: 409 },
      ),
  );
  window.history.replaceState({}, "", "/sign-in");

  render(<App />);
  await user.click(await screen.findByRole("button", { name: "Use a passkey" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Passkeys need a supported name and port. You can still use a password.",
  );
  expect(screen.getByLabelText("Password")).not.toBeNull();
});

test("an unsafe next path falls back to the app after sign-in", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  installSignInFetch(() => Response.json({ id: "user-1" }));
  const next = encodeURIComponent("//evil.test/household");
  window.history.replaceState({}, "", `/sign-in?next=${next}`);

  render(<App />);
  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Sign in" }));

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
});

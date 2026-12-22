import { focusManager } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { pageNavigation } from "../api/client";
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
  const calls: FetchCall[] = [];
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    const call = { method: init?.method ?? "GET", path, body: jsonBody(init) };
    calls.push(call);

    if (path === "/api/auth/state") {
      return Response.json({ setup_needed: setupNeeded, signed_in: signedIn });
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
        extensions: {
          prf: {
            eval: {
              first: "BwgJ",
              second: "CgsM",
            },
          },
        },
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

test("a sign-in that finishes after the page was sent on still loads once", async () => {
  const user = userEvent.setup();
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  let resolveSignIn!: (response: Response) => void;
  const answer = new Promise<Response>((resolve) => {
    resolveSignIn = resolve;
  });
  const { calls, signInElsewhere } = installSignInFetch(() => answer);
  window.history.replaceState({}, "", "/sign-in?next=%2Fh%2Fknown%2Faccounts");

  render(<App />);
  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  await waitFor(() => expect(calls.some(({ path }) => path === "/api/auth/sign-in")).toBe(true));

  signInElsewhere();
  focusManager.setFocused(false);
  act(() => focusManager.setFocused(true));
  await waitFor(() => expect(window.location.pathname).toBe("/h/known/accounts"));
  await act(async () => resolveSignIn(Response.json({ id: "user-1" })));

  await waitFor(() => expect(load).toHaveBeenCalled());
  expect(load.mock.calls).toEqual([["/h/known/accounts"]]);
});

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
    "That code isn't right.",
  );
  expect(screen.getByLabelText("Authenticator code")).not.toBeNull();
  expect(calls.filter(({ path }) => path.endsWith("/sign-in/code"))[0]?.body).toEqual({
    ticket: "active-ticket",
    code: "000000",
  });
  expect(window.location.href).not.toContain("active-ticket");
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
    extensions: {
      prf: {
        eval: { first: BufferSource; second: BufferSource };
      };
    };
  };
  expect(bytes(options.challenge)).toEqual([1, 2, 3]);
  expect(bytes(options.allowCredentials[0].id)).toEqual([4, 5, 6]);
  expect(bytes(options.extensions.prf.eval.first)).toEqual([7, 8, 9]);
  expect(bytes(options.extensions.prf.eval.second)).toEqual([10, 11, 12]);
  expect(calls.find(({ path }) => path === "/api/auth/passkey/sign-in")?.body).toEqual({
    challenge_id: "challenge-1",
    passkey: {
      id: "credential-json-id",
      rawId: "CQo",
      type: "public-key",
      authenticatorAttachment: "platform",
      clientExtensionResults: {
        prf: { results: { first: "ExQ" } },
      },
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
    "That email and password don't match.",
  );
  expect(screen.queryByText("<img src=x onerror=alert(1)>")).toBeNull();
  expect(window.location.pathname).toBe("/sign-in");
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

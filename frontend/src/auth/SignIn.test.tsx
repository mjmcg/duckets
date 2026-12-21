import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";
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
  refreshFailures = 0,
) {
  let signedIn = false;
  const calls: FetchCall[] = [];
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    const call = { method: init?.method ?? "GET", path, body: jsonBody(init) };
    calls.push(call);

    if (path === "/api/auth/state") {
      if (signedIn && refreshFailures > 0) {
        refreshFailures -= 1;
        return Response.json(
          { error: { code: "request_timeout", message: "ignored" } },
          { status: 408 },
        );
      }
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
  return { calls, fetch };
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

test("signs in with a password and refreshes auth before protected content", async () => {
  const user = userEvent.setup();
  const { calls } = installSignInFetch(() => Response.json({ id: "user-1" }));
  window.history.replaceState({}, "", "/sign-in?next=%2Fh%2Fknown%2Faccounts");

  render(<App />);

  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  expect(screen.getByLabelText("Password").getAttribute("autocomplete")).toBe(
    "current-password",
  );
  await user.click(screen.getByRole("button", { name: "Sign in" }));

  expect(await screen.findByRole("heading", { name: "Accounts & Imports" })).not.toBeNull();
  expect(window.location.pathname).toBe("/h/known/accounts");
  expect(calls).toContainEqual({
    method: "POST",
    path: "/api/auth/sign-in",
    body: { email: "alex@example.test", password: "a-made-up-password" },
  });
});

test("asks for a code and sends only one ticket request at a time", async () => {
  const user = userEvent.setup();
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
  expect(await screen.findByRole("heading", { name: "Where You Stand" })).not.toBeNull();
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

test("a completed code sign-in retries only the refresh", async () => {
  const user = userEvent.setup();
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
    1,
  );
  window.history.replaceState({}, "", "/sign-in");

  render(<App />);
  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  await user.type(await screen.findByLabelText("Authenticator code"), "123456");
  await user.click(screen.getByRole("button", { name: "Submit code" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Sign-in succeeded, but Duckets couldn't refresh your session. Try again.",
  );
  expect(screen.queryByLabelText("Authenticator code")).toBeNull();
  expect(calls.filter(({ path }) => path.endsWith("/sign-in/code"))).toHaveLength(1);

  await user.click(screen.getByRole("button", { name: "Try again" }));

  expect(await screen.findByRole("heading", { name: "Where You Stand" })).not.toBeNull();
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

  expect(await screen.findByRole("heading", { name: "Where You Stand" })).not.toBeNull();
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
  installSignInFetch(() => Response.json({ id: "user-1" }));
  const next = encodeURIComponent("//evil.test/household");
  window.history.replaceState({}, "", `/sign-in?next=${next}`);

  render(<App />);
  await user.type(await screen.findByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Sign in" }));

  expect(await screen.findByRole("heading", { name: "Where You Stand" })).not.toBeNull();
  expect(window.location.pathname).toBe("/h/known");
  expect(window.location.search).toBe("");
});

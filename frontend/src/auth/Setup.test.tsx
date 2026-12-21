import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";
import * as webauthn from "./webauthn";

type Call = {
  path: string;
  method: string;
  body: Record<string, unknown> | undefined;
};

function appUser() {
  return {
    id: "user-1",
    email: "alex@example.test",
    display_name: "Alex",
    is_admin: true,
    has_password: true,
    totp_on: false,
  };
}

function installSetupFetch({
  setup = () => Response.json({ id: "user-1" }, { status: 201 }),
  options,
  initiallyComplete = false,
  refreshFailures = 0,
}: {
  setup?: (call: Call) => Promise<Response> | Response;
  options?: () => Promise<Response> | Response;
  initiallyComplete?: boolean;
  refreshFailures?: number;
} = {}) {
  let complete = initiallyComplete;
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
      if (complete && refreshFailures > 0) {
        refreshFailures -= 1;
        return Response.json(
          { error: { code: "request_timeout", message: "ignored" } },
          { status: 408 },
        );
      }
      return Response.json({ setup_needed: !complete, signed_in: complete });
    }
    if (path === "/api/auth/me") return Response.json(appUser());
    if (path === "/api/households") return Response.json({ households: [] });
    if (path === "/api/auth/setup/passkey-options") {
      return options?.() ?? Response.json({
        challenge_id: "setup-challenge",
        challenge: "AQID",
        rp: { id: "duckets.test", name: "Duckets" },
        user: {
          id: "BAUG",
          name: "Duckets setup",
          displayName: "Duckets first user",
        },
        excludeCredentials: [{ id: "BwgJ", type: "public-key" }],
        pubKeyCredParams: [{ alg: -7, type: "public-key" }],
        extensions: {
          prf: {
            eval: { first: "CgsM" },
            evalByCredential: {
              "credential-json": { first: "DQ4P", second: "EBES" },
            },
          },
          largeBlob: { write: "ERIT" },
        },
      });
    }
    if (path === "/api/auth/setup") {
      const response = await setup(call);
      if (response.ok) complete = true;
      return response;
    }
    throw new Error(`Unexpected fetch: ${call.method} ${path}`);
  });
  vi.stubGlobal("fetch", fetch);
  return calls;
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
});

test("requires the printed setup code and normalizes it before password setup", async () => {
  const user = userEvent.setup();
  const calls = installSetupFetch();
  window.history.replaceState({}, "", "/setup");

  render(<App />);
  await user.type(await screen.findByLabelText("Setup code"), "ab-cd efgh 1234");
  await user.type(screen.getByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Display name"), "Alex");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  expect(screen.getByLabelText("Password").getAttribute("autocomplete")).toBe(
    "new-password",
  );
  expect(screen.getByText(
    "With only a password, anyone who learns it can get in. " +
      "Add an authenticator code on your security page to stop that.",
  )).not.toBeNull();
  expect(screen.queryByRole("button", { name: /passkey/i })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Set up Duckets" }));

  expect(await screen.findByRole("heading", { name: "Create a household" })).not.toBeNull();
  expect(calls.find(({ path }) => path === "/api/auth/setup")?.body).toEqual({
    code: "ABCDEFGH1234",
    email: "alex@example.test",
    display_name: "Alex",
    password: "a-made-up-password",
  });
});

test("shows the IP passkey guidance without WebAuthn", async () => {
  vi.spyOn(webauthn, "passkeysNeedAName").mockReturnValue(true);
  installSetupFetch();
  window.history.replaceState({}, "", "/setup");

  render(<App />);

  expect(await screen.findByText(
    "Passkeys need a supported name and port. You can still use a password.",
  )).not.toBeNull();
  expect(screen.queryByRole("button", { name: /Use a passkey instead/i })).toBeNull();
});

test("setup after setup links to sign-in without redirecting", async () => {
  installSetupFetch({ initiallyComplete: true });
  window.history.replaceState({}, "", "/setup");

  render(<App />);

  expect(await screen.findByText("Duckets is already set up.")).not.toBeNull();
  expect(screen.getByRole("link", { name: "Sign in" }).getAttribute("href")).toBe(
    "/sign-in",
  );
  expect(screen.queryByLabelText("Setup code")).toBeNull();
  expect(window.location.pathname).toBe("/setup");
});

test("uses a passkey by default and converts all registration input and output", async () => {
  const user = userEvent.setup();
  const credential = {
    id: "setup-credential",
    rawId: Uint8Array.from([9, 10]).buffer,
    type: "public-key",
    authenticatorAttachment: "platform",
    response: {
      clientDataJSON: Uint8Array.from([11, 12]).buffer,
      attestationObject: Uint8Array.from([13, 14]).buffer,
      getTransports: () => ["internal"],
    },
    getClientExtensionResults: () => ({
      prf: { enabled: true },
    }),
  };
  const create = vi.fn(async (_options: CredentialCreationOptions) => (
    credential as unknown as Credential
  ));
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { create } });
  const calls = installSetupFetch();
  window.history.replaceState({}, "", "/setup");

  render(<App />);
  await user.type(await screen.findByLabelText("Setup code"), "ab-cd efgh 1234");
  await user.type(screen.getByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Display name"), "Alex");
  await user.click(screen.getByRole("button", { name: "Set up with a passkey" }));

  expect(await screen.findByRole("heading", { name: "Create a household" })).not.toBeNull();
  const publicKey = create.mock.calls[0]![0].publicKey as {
    challenge: BufferSource;
    user: { id: BufferSource };
    excludeCredentials: Array<{ id: BufferSource }>;
    extensions: {
      prf: {
        eval: { first: BufferSource };
        evalByCredential: Record<string, { first: BufferSource; second: BufferSource }>;
      };
      largeBlob: { write: BufferSource };
    };
  };
  expect(Array.from(new Uint8Array(publicKey.challenge as ArrayBuffer))).toEqual([1, 2, 3]);
  expect(Array.from(new Uint8Array(publicKey.user.id as ArrayBuffer))).toEqual([4, 5, 6]);
  expect(Array.from(
    new Uint8Array(publicKey.excludeCredentials[0]!.id as ArrayBuffer),
  )).toEqual([7, 8, 9]);
  expect(Array.from(
    new Uint8Array(publicKey.extensions.prf.eval.first as ArrayBuffer),
  )).toEqual([10, 11, 12]);
  expect(
    Array.from(
      new Uint8Array(
        publicKey.extensions.prf.evalByCredential["credential-json"]!.first as ArrayBuffer,
      ),
    ),
  ).toEqual([13, 14, 15]);
  expect(
    Array.from(
      new Uint8Array(
        publicKey.extensions.prf.evalByCredential["credential-json"]!.second as ArrayBuffer,
      ),
    ),
  ).toEqual([16, 17, 18]);
  expect(
    Array.from(new Uint8Array(publicKey.extensions.largeBlob.write as ArrayBuffer)),
  ).toEqual([17, 18, 19]);
  expect(calls.find(({ path }) => path === "/api/auth/setup/passkey-options")?.body).toEqual({
    code: "ABCDEFGH1234",
  });
  expect(calls.find(({ path }) => path === "/api/auth/setup")?.body).toEqual({
    code: "ABCDEFGH1234",
    email: "alex@example.test",
    display_name: "Alex",
    challenge_id: "setup-challenge",
    passkey: {
      id: "setup-credential",
      rawId: "CQo",
      type: "public-key",
      authenticatorAttachment: "platform",
      clientExtensionResults: { prf: { enabled: true } },
      response: {
        clientDataJSON: "Cww",
        attestationObject: "DQ4",
        transports: ["internal"],
      },
    },
  });
});

test("renders a fixed setup error instead of server text", async () => {
  const user = userEvent.setup();
  installSetupFetch({
    setup: () =>
      Response.json(
        {
          error: {
            code: "setup_failed",
            message: "<strong>printed secret-looking text</strong>",
          },
        },
        { status: 401 },
      ),
  });
  window.history.replaceState({}, "", "/setup");

  render(<App />);
  await user.type(await screen.findByLabelText("Setup code"), "ABCDEFGH1234");
  await user.type(screen.getByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Display name"), "Alex");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Set up Duckets" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "The setup code isn't correct.",
  );
  expect(screen.queryByText("<strong>printed secret-looking text</strong>")).toBeNull();
});

test("a completed setup retries only the auth refresh", async () => {
  const user = userEvent.setup();
  const calls = installSetupFetch({ refreshFailures: 1 });
  window.history.replaceState({}, "", "/setup");

  render(<App />);
  await user.type(await screen.findByLabelText("Setup code"), "ABCDEFGH1234");
  await user.type(screen.getByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Display name"), "Alex");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Set up Duckets" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Setup succeeded, but Duckets couldn't refresh your session. Try again.",
  );
  expect(screen.queryByLabelText("Setup code")).toBeNull();
  expect(screen.queryByLabelText("Password")).toBeNull();
  expect(calls.filter(({ path }) => path === "/api/auth/setup")).toHaveLength(1);

  await user.click(screen.getByRole("button", { name: "Try again" }));

  expect(await screen.findByRole("heading", { name: "Create a household" })).not.toBeNull();
  expect(calls.filter(({ path }) => path === "/api/auth/setup")).toHaveLength(1);
});

test("keeps password setup when the server refuses passkeys", async () => {
  const user = userEvent.setup();
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { create: vi.fn() } });
  installSetupFetch({
    options: () =>
      Response.json(
        { error: { code: "passkeys_need_a_name", message: "server text" } },
        { status: 409 },
      ),
  });
  window.history.replaceState({}, "", "/setup");

  render(<App />);
  await user.type(await screen.findByLabelText("Setup code"), "ABCDEFGH1234");
  await user.type(screen.getByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Display name"), "Alex");
  await user.click(screen.getByRole("button", { name: "Set up with a passkey" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Passkeys need a supported name and port. You can still use a password.",
  );
  await user.click(screen.getByRole("button", { name: "Use a password instead" }));
  expect(screen.getByLabelText("Password")).not.toBeNull();
  expect(screen.getByRole("button", { name: "Set up Duckets" })).not.toBeNull();
});

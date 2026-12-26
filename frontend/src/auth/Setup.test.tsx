import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { authChangeStorageKey, pageNavigation } from "../api/client";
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
}: {
  setup?: (call: Call) => Promise<Response> | Response;
  options?: () => Promise<Response> | Response;
  initiallyComplete?: boolean;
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
      return Response.json({ setup_needed: !complete, signed_in: complete });
    }
    if (path === "/api/auth/me") return Response.json(appUser());
    if (path === "/api/households") return Response.json({ households: [] });
    if (path.startsWith("/api/auth/reset/")) {
      return Response.json({ expires_at: "2026-12-22T17:00:00+00:00" });
    }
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
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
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

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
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

test("a completed setup loads the app as a new sign-in", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const calls = installSetupFetch();
  window.history.replaceState({}, "", "/setup");

  render(<App />);
  await user.type(await screen.findByLabelText("Setup code"), "ABCDEFGH1234");
  await user.type(screen.getByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Display name"), "Alex");
  await user.type(screen.getByLabelText("Password"), "a-made-up-password");
  await user.click(screen.getByRole("button", { name: "Set up Duckets" }));

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
  expect(screen.queryByLabelText("Setup code")).toBeNull();
  expect(calls.filter(({ path }) => path === "/api/auth/setup")).toHaveLength(1);
});

test.each(["password", "passkey"] as const)(
  "a setup that finishes after the person has gone to a reset form keeps the form (%s)",
  async (method) => {
    const user = userEvent.setup();
    const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
    let release!: () => void;
    const hold = new Promise<void>((resolve) => {
      release = resolve;
    });
    if (method === "passkey") {
      vi.stubGlobal("PublicKeyCredential", class {});
      vi.stubGlobal("navigator", {
        credentials: {
          create: vi.fn(async () => ({
            id: "setup-credential",
            rawId: Uint8Array.from([9, 10]).buffer,
            type: "public-key",
            response: {
              clientDataJSON: Uint8Array.from([11, 12]).buffer,
              attestationObject: Uint8Array.from([13, 14]).buffer,
            },
            getClientExtensionResults: () => ({}),
          })),
        },
      });
    }
    // The first request is held: every step after it belongs to the visit that sent it.
    const calls = installSetupFetch({
      setup: async () => {
        if (method === "password") await hold;
        return Response.json({ id: "user-1" }, { status: 201 });
      },
      options: async () => {
        await hold;
        return Response.json({
          challenge_id: "setup-challenge",
          challenge: "AQID",
          rp: { id: "duckets.test", name: "Duckets" },
          user: { id: "BAUG", name: "Duckets setup", displayName: "Duckets first user" },
          pubKeyCredParams: [{ alg: -7, type: "public-key" }],
        });
      },
    });
    window.history.replaceState({}, "", "/reset/made-up-token");
    window.history.pushState({}, "", "/setup");

    render(<App />);
    await user.type(await screen.findByLabelText("Setup code"), "ABCDEFGH1234");
    await user.type(screen.getByLabelText("Email"), "alex@example.test");
    await user.type(screen.getByLabelText("Display name"), "Alex");
    if (method === "password") {
      await user.type(screen.getByLabelText("Password"), "a-made-up-password");
    }
    await user.click(screen.getByRole("button", { name: /^Set up/ }));
    await act(async () => {
      const popped = new Promise((resolve) =>
        window.addEventListener("popstate", resolve, { once: true }),
      );
      window.history.back();
      await popped;
    });
    const password = await screen.findByLabelText("New password");
    await user.type(password, "half-filled");
    release();

    await waitFor(() => expect(calls.some(({ path }) => path === "/api/auth/me")).toBe(true));
    await act(() => new Promise<void>((resolve) => setTimeout(resolve, 10)));
    expect(load).not.toHaveBeenCalled();
    expect(localStorage.getItem(authChangeStorageKey)).not.toBeNull();
    expect(screen.getByLabelText("New password")).toBe(password);
    expect(password).toHaveProperty("value", "half-filled");
  },
);

test("uses a passkey by default and converts all registration input and output", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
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

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
  const publicKey = create.mock.calls[0]![0].publicKey as {
    challenge: BufferSource;
    user: { id: BufferSource };
    excludeCredentials: Array<{ id: BufferSource }>;
  };
  expect(Array.from(new Uint8Array(publicKey.challenge as ArrayBuffer))).toEqual([1, 2, 3]);
  expect(Array.from(new Uint8Array(publicKey.user.id as ArrayBuffer))).toEqual([4, 5, 6]);
  expect(Array.from(
    new Uint8Array(publicKey.excludeCredentials[0]!.id as ArrayBuffer),
  )).toEqual([7, 8, 9]);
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
  expect(screen.getByLabelText("Password").getAttribute("aria-invalid")).toBeNull();
  expect(screen.queryByText("<strong>printed secret-looking text</strong>")).toBeNull();
});

test.each([
  ["too_short", "Use at least 12 characters."],
  ["too_long", "Use no more than 1024 characters."],
  ["too_common", "Choose a less common password."],
])("a refused password (%s) says so under its field", async (code, message) => {
  const user = userEvent.setup();
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { create: vi.fn() } });
  installSetupFetch({
    setup: () => Response.json({ error: { code, message: "server text" } }, { status: 422 }),
  });
  window.history.replaceState({}, "", "/setup");

  render(<App />);
  await user.type(await screen.findByLabelText("Setup code"), "ABCDEFGH1234");
  await user.type(screen.getByLabelText("Email"), "alex@example.test");
  await user.type(screen.getByLabelText("Display name"), "Alex");
  await user.click(screen.getByRole("button", { name: "Use a password instead" }));
  await user.type(screen.getByLabelText("Password"), "made-up{Enter}");

  expect((await screen.findByRole("alert")).textContent).toBe(message);
  const password = screen.getByLabelText<HTMLInputElement>("Password");
  expect(password.getAttribute("aria-invalid")).toBe("true");
  expect(password.getAttribute("aria-describedby")).toBe(screen.getByRole("alert").id);
  expect(password.value).toBe("made-up");

  // The field goes, the message doesn't.
  await user.click(screen.getByRole("button", { name: "Use a passkey instead" }));
  expect(screen.queryByLabelText("Password")).toBeNull();
  expect(screen.getByRole("alert").textContent).toBe(message);

  // Typing in the field takes it away, for good.
  await user.click(screen.getByRole("button", { name: "Use a password instead" }));
  await user.type(screen.getByLabelText("Password"), "2");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByLabelText("Password").getAttribute("aria-invalid")).toBeNull();
  expect(screen.getByLabelText("Password")).toHaveProperty("value", "made-up2");
  await user.click(screen.getByRole("button", { name: "Use a passkey instead" }));
  expect(screen.queryByRole("alert")).toBeNull();
});

test("the fields can't be changed while set-up checks them", async () => {
  const user = userEvent.setup();
  let answer!: (response: Response) => void;
  const calls = installSetupFetch({
    setup: () =>
      new Promise<Response>((resolve) => {
        answer = resolve;
      }),
  });
  window.history.replaceState({}, "", "/setup");
  render(<App />);
  const typed = [
    ["Setup code", "ABCDEFGH1234"],
    ["Email", "alex@example.test"],
    ["Display name", "Alex"],
    ["Password", "made-up"],
  ];
  await screen.findByLabelText("Setup code");
  for (const [label, value] of typed) await user.type(screen.getByLabelText(label), value);
  await user.keyboard("{Enter}");
  await waitFor(() => expect(calls.some(({ path }) => path === "/api/auth/setup")).toBe(true));

  for (const [label, value] of typed) {
    const field = screen.getByLabelText<HTMLInputElement>(label);
    await user.type(field, "x");
    expect(field).toMatchObject({ readOnly: true, value });
  }

  await act(async () =>
    answer(Response.json({ error: { code: "too_short", message: "ignored" } }, { status: 422 })),
  );
  expect(screen.getByLabelText("Password")).toHaveProperty("readOnly", false);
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

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { authChangeStorageKey, pageNavigation } from "../api/client";
import { AuthGate } from "./AuthGate";
import { ResetSignIn } from "./ResetSignIn";

type Call = {
  path: string;
  method: string;
  body: Record<string, unknown> | undefined;
};

function call(input: RequestInfo | URL, init?: RequestInit): Call {
  return {
    path: String(input),
    method: init?.method ?? "GET",
    body: init?.body
      ? (JSON.parse(String(init.body)) as Record<string, unknown>)
      : undefined,
  };
}

// The gate starts from this sign-in state, so it asks the server only when it's told to.
function renderReset(shownUserId?: string) {
  window.history.replaceState({}, "", "/reset/reset-token");
  const queryClient = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity } },
  });
  queryClient.setQueryData(["auth", "snapshot"], {
    state: { setup_needed: false, signed_in: shownUserId !== undefined },
    user: shownUserId === undefined ? undefined : account(shownUserId),
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/reset/reset-token"]}>
        <AuthGate>
          <ResetHarness />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function account(id: string) {
  return {
    id,
    email: `${id}@example.test`,
    display_name: id,
    is_admin: false,
    has_password: true,
    totp_on: false,
  };
}

function ResetHarness() {
  const navigate = useNavigate();
  return (
    <>
      <button type="button" onClick={() => void navigate("/reset/next-reset-token")}>
        Open another reset
      </button>
      <Routes>
        <Route path="/reset/:token" element={<ResetSignIn />} />
      </Routes>
    </>
  );
}

function validReset() {
  return Response.json({ expires_at: "2026-12-22T17:00:00+00:00" });
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
  sessionStorage.clear();
});

test("resets a password with an empty 2xx and makes one full page load", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const calls: Call[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = call(input, init);
    calls.push(request);
    if (request.path === "/api/auth/reset/reset-token" && request.method === "GET") {
      return validReset();
    }
    if (request.path === "/api/auth/reset/reset-token" && request.method === "POST") {
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected fetch: ${request.method} ${request.path}`);
  }));
  renderReset();

  await user.type(await screen.findByLabelText("New password"), "a-made-up-reset-password");
  await user.click(screen.getByRole("button", { name: "Reset with password" }));

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
  expect(
    calls.filter(
      ({ path, method }) => path === "/api/auth/reset/reset-token" && method === "POST",
    ),
  ).toEqual([
    {
      path: "/api/auth/reset/reset-token",
      method: "POST",
      body: { password: "a-made-up-reset-password" },
    },
  ]);
});

test.each([
  ["too_short", "Use at least 12 characters.", true],
  ["too_long", "Use no more than 1024 characters.", true],
  ["too_common", "Choose a less common password.", true],
  ["reset_invalid", "That reset link is no longer valid.", false],
])("a refused reset (%s) marks the new password only when it's about it", async (code, message, marked) => {
  const user = userEvent.setup();
  vi.stubGlobal("fetch", vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) =>
    init?.method === "POST"
      ? Response.json({ error: { code, message: "server text" } }, { status: 422 })
      : validReset(),
  ));
  renderReset();

  await user.type(await screen.findByLabelText("New password"), "made-up{Enter}");

  expect((await screen.findByRole("alert")).textContent).toBe(message);
  const password = screen.getByLabelText<HTMLInputElement>("New password");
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

test("the new password keeps the cursor and can't be changed while it's sent", async () => {
  const user = userEvent.setup();
  let answer!: (response: Response) => void;
  const write = new Promise<Response>((resolve) => {
    answer = resolve;
  });
  vi.stubGlobal("fetch", vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) =>
    init?.method === "POST" ? write : validReset(),
  ));
  renderReset();
  const password = await screen.findByLabelText<HTMLInputElement>("New password");
  await user.type(password, "made-up{Enter}");
  await screen.findByRole("button", { name: "Resetting…" });

  expect(document.activeElement).toBe(password);
  await user.keyboard("x");
  expect(password).toMatchObject({ readOnly: true, disabled: false, value: "made-up" });

  await act(async () =>
    answer(Response.json({ error: { code: "too_short", message: "ignored" } }, { status: 422 })),
  );
  expect(password.readOnly).toBe(false);
});

test("a link that can't be opened still says why after a refused password", async () => {
  const user = userEvent.setup();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const { path } = call(input, init);
    if (init?.method === "POST" || path.endsWith("next-reset-token")) {
      const code = path.endsWith("next-reset-token") ? "reset_invalid" : "too_short";
      return Response.json({ error: { code, message: "server text" } }, { status: 422 });
    }
    return validReset();
  }));
  renderReset();
  await user.type(await screen.findByLabelText("New password"), "made-up{Enter}");
  await screen.findByText("Use at least 12 characters.");

  await user.click(screen.getByRole("button", { name: "Open another reset" }));

  expect(await screen.findByText("That reset link is no longer valid.")).not.toBeNull();
  expect(screen.queryByLabelText("New password")).toBeNull();
});

test("resets with a passkey separately from the password path", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const credential = {
    id: "reset-credential",
    rawId: Uint8Array.from([1, 2]).buffer,
    type: "public-key",
    response: {
      clientDataJSON: Uint8Array.from([3, 4]).buffer,
      attestationObject: Uint8Array.from([5, 6]).buffer,
    },
    getClientExtensionResults: () => ({}),
  };
  const create = vi.fn(async () => credential as unknown as Credential);
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { create } });
  const calls: Call[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = call(input, init);
    calls.push(request);
    if (request.path === "/api/auth/reset/reset-token" && request.method === "GET") {
      return validReset();
    }
    if (request.path === "/api/auth/reset/reset-token/passkey-options") {
      return Response.json({
        challenge_id: "reset-challenge",
        challenge: "AQID",
        rp: { id: "duckets.test", name: "Duckets" },
        user: { id: "BAUG", name: "Duckets account", displayName: "Duckets account" },
        pubKeyCredParams: [{ type: "public-key", alg: -7 }],
      });
    }
    if (request.path === "/api/auth/reset/reset-token" && request.method === "POST") {
      return new Response(null, { status: 200 });
    }
    throw new Error(`Unexpected fetch: ${request.method} ${request.path}`);
  }));
  renderReset();

  await user.click(await screen.findByRole("button", { name: "Reset with a passkey" }));

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
  const reset = calls.find(
    ({ path, method }) => path === "/api/auth/reset/reset-token" && method === "POST",
  );
  expect(reset?.body).toMatchObject({
    challenge_id: "reset-challenge",
    passkey: { id: "reset-credential" },
  });
  expect(reset?.body).not.toHaveProperty("password");
  expect(create).toHaveBeenCalledTimes(1);
});

test("keeps password reset available when the passkey origin is refused", async () => {
  const user = userEvent.setup();
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { create: vi.fn() } });
  const calls: Call[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = call(input, init);
    calls.push(request);
    if (request.path === "/api/auth/reset/reset-token" && request.method === "GET") {
      return validReset();
    }
    if (request.path === "/api/auth/reset/reset-token/passkey-options") {
      return Response.json(
        { error: { code: "passkeys_need_a_name", message: "ignored server text" } },
        { status: 409 },
      );
    }
    throw new Error(`Unexpected fetch: ${request.method} ${request.path}`);
  }));
  renderReset();

  await user.click(await screen.findByRole("button", { name: "Reset with a passkey" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Passkeys need a supported name and port. You can still use a password.",
  );
  expect(screen.getByLabelText("New password")).not.toBeNull();
  expect(
    calls.filter(({ path }) => path === "/api/auth/reset/reset-token/passkey-options"),
  ).toHaveLength(1);
});

test("a late reset response after unmount navigates once for its committed identity", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  let resolveWrite!: (response: Response) => void;
  const write = new Promise<Response>((resolve) => {
    resolveWrite = resolve;
  });
  let writes = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = call(input, init);
    if (request.path === "/api/auth/reset/reset-token" && request.method === "GET") {
      return validReset();
    }
    if (request.path === "/api/auth/reset/reset-token" && request.method === "POST") {
      writes += 1;
      return write;
    }
    throw new Error(`Unexpected fetch: ${request.method} ${request.path}`);
  }));
  const view = renderReset();

  await user.type(await screen.findByLabelText("New password"), "a-made-up-reset-password");
  await user.click(screen.getByRole("button", { name: "Reset with password" }));
  view.unmount();
  resolveWrite(new Response(null, { status: 204 }));
  await new Promise((resolve) => setTimeout(resolve, 0));

  expect(writes).toBe(1);
  expect(assign).toHaveBeenCalledTimes(1);
  expect(assign).toHaveBeenCalledWith("/");
});

// Sends a reset, opens the next link, types there, and only then lets the answer arrive.
async function answerAfterNextLink(answer: Response, shownUserId?: string) {
  const user = userEvent.setup();
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  let resolveWrite!: (response: Response) => void;
  const write = new Promise<Response>((resolve) => {
    resolveWrite = resolve;
  });
  const calls: Call[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = call(input, init);
    calls.push(request);
    if (request.path === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (request.path === "/api/auth/me") return Response.json(account("user-1"));
    return request.method === "POST" ? write : validReset();
  }));
  renderReset(shownUserId);

  await user.type(await screen.findByLabelText("New password"), "a-made-up-reset-password");
  await user.click(screen.getByRole("button", { name: "Reset with password" }));
  await user.click(screen.getByRole("button", { name: "Open another reset" }));
  await waitFor(() =>
    expect(calls.some(({ path }) => path === "/api/auth/reset/next-reset-token")).toBe(true),
  );
  const password = await screen.findByLabelText("New password");
  await user.type(password, "half-filled");
  await act(async () => {
    resolveWrite(answer);
    await new Promise((resolve) => setTimeout(resolve, 10));
  });

  expect(localStorage.getItem(authChangeStorageKey)).not.toBeNull();
  expect(screen.getByLabelText("New password")).toBe(password);
  expect(password).toHaveProperty("value", "half-filled");
  return {
    checks: calls.filter(({ path }) => path === "/api/auth/state").length,
    loads: load.mock.calls,
  };
}

test("a late reset answer doesn't clear the next link's password", async () => {
  const { checks, loads } = await answerAfterNextLink(Response.json({ id: "user-1" }));

  expect(checks).toBe(1);
  expect(loads).toEqual([]);
});

test.each([
  ["the same person is left alone", { id: "user-1" }, []],
  ["someone else loads the current page", { id: "user-2" }, [[]]],
  ["an answer with no id loads the current page", {}, [[]]],
])("a late reset answer while signed in: %s", async (_name, answer, expected) => {
  const { checks, loads } = await answerAfterNextLink(Response.json(answer), "user-1");

  expect(checks).toBe(0);
  expect(loads).toEqual(expected);
});

test("changing reset links clears the password draft and allows the new grant", async () => {
  const user = userEvent.setup();
  const calls: Call[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = call(input, init);
    calls.push(request);
    if (request.method === "GET" && request.path.startsWith("/api/auth/reset/")) {
      return validReset();
    }
    throw new Error(`Unexpected fetch: ${request.method} ${request.path}`);
  }));
  renderReset();

  const password = await screen.findByLabelText("New password") as HTMLInputElement;
  await user.type(password, "a-made-up-reset-password");
  await user.click(screen.getByRole("button", { name: "Open another reset" }));

  await waitFor(() =>
    expect(
      calls.some(
        ({ path, method }) =>
          path === "/api/auth/reset/next-reset-token" && method === "GET",
      ),
    ).toBe(true),
  );
  expect((screen.getByLabelText("New password") as HTMLInputElement).value).toBe("");
  expect(screen.getByRole("button", { name: "Reset with password" })).toHaveProperty(
    "disabled",
    false,
  );
});

test("credential work from an old reset never submits after the route changes", async () => {
  const user = userEvent.setup();
  let resolveCredential!: (credential: Credential) => void;
  const credential = new Promise<Credential>((resolve) => {
    resolveCredential = resolve;
  });
  const create = vi.fn(() => credential);
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { create } });
  const calls: Call[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = call(input, init);
    calls.push(request);
    if (request.method === "GET" && request.path.startsWith("/api/auth/reset/")) {
      return validReset();
    }
    if (
      request.path === "/api/auth/reset/reset-token/passkey-options" &&
      request.method === "POST"
    ) {
      return Response.json({
        challenge_id: "old-reset-challenge",
        challenge: "AQID",
        rp: { id: "duckets.test", name: "Duckets" },
        user: { id: "BAUG", name: "Duckets account", displayName: "Duckets account" },
        pubKeyCredParams: [{ type: "public-key", alg: -7 }],
      });
    }
    throw new Error(`Unexpected fetch: ${request.method} ${request.path}`);
  }));
  renderReset();

  await user.click(
    await screen.findByRole("button", { name: "Reset with a passkey" }),
  );
  await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
  await user.click(screen.getByRole("button", { name: "Open another reset" }));
  await act(async () => {
    resolveCredential({
      id: "old-reset-credential",
      rawId: Uint8Array.from([1]).buffer,
      type: "public-key",
      response: {
        clientDataJSON: Uint8Array.from([2]).buffer,
        attestationObject: Uint8Array.from([3]).buffer,
      },
      getClientExtensionResults: () => ({}),
    } as unknown as Credential);
    await Promise.resolve();
  });

  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/auth/reset/reset-token" && method === "POST",
    ),
  ).toHaveLength(0);
  expect(screen.getByRole("button", { name: "Reset with a passkey" })).toHaveProperty(
    "disabled",
    false,
  );
});

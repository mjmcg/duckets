import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { pageNavigation } from "../api/client";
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

function renderReset() {
  window.history.replaceState({}, "", "/reset/reset-token");
  return render(
    <MemoryRouter initialEntries={["/reset/reset-token"]}>
      <ResetHarness />
    </MemoryRouter>,
  );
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

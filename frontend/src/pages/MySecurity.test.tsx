import { onlineManager, QueryClient } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { pageNavigation } from "../api/client";

type Call = {
  path: string;
  method: string;
  body: Record<string, unknown> | undefined;
};

const user = {
  id: "user-1",
  email: "alex@example.test",
  display_name: "Alex",
  is_admin: true,
  has_password: true,
  totp_on: false,
};

function readCall(input: RequestInfo | URL, init?: RequestInit): Call {
  return {
    path: String(input),
    method: init?.method ?? "GET",
    body: init?.body
      ? (JSON.parse(String(init.body)) as Record<string, unknown>)
      : undefined,
  };
}

function installFetch(
  handle?: (call: Call) => Response | Promise<Response> | undefined,
) {
  const calls: Call[] = [];
  let sessions = [
    {
      id: "session-current",
      kind: "browser",
      device: "This Mac",
      started_at: "2026-12-21T12:00:00+00:00",
      last_used_at: "2026-12-21T17:00:00+00:00",
      confirmed_at: null,
      current: true,
    },
    {
      id: "session-phone",
      kind: "browser",
      device: "Phone",
      started_at: "2026-12-20T12:00:00+00:00",
      last_used_at: "2026-12-21T10:00:00+00:00",
      confirmed_at: null,
      current: false,
    },
  ];
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = readCall(input, init);
    calls.push(request);
    const handled = handle?.(request);
    if (handled !== undefined) return await handled;
    if (request.path === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (request.path === "/api/auth/me") return Response.json(user);
    if (request.path === "/api/auth/passkeys") {
      return Response.json({
        passkeys: [
          {
            id: "key-1",
            name: "Desk key",
            created_at: "2026-12-19T12:00:00+00:00",
            last_used_at: "2026-12-21T12:00:00+00:00",
          },
        ],
      });
    }
    if (request.path === "/api/auth/sessions") return Response.json({ sessions });
    if (request.path === "/api/admin/users") {
      return Response.json({
        users: [
          {
            id: "user-1",
            email: user.email,
            display_name: user.display_name,
            is_admin: true,
            households: [],
          },
        ],
      });
    }
    if (request.path === "/api/auth/confirm") {
      return new Response(null, { status: 204 });
    }
    if (
      request.path === "/api/auth/sessions/session-phone" &&
      request.method === "DELETE"
    ) {
      sessions = sessions.filter(({ id }) => id !== "session-phone");
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected fetch: ${request.method} ${request.path}`);
  });
  vi.stubGlobal("fetch", fetch);
  return calls;
}

function mountSecurity(retry: false | number = false) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry, retryDelay: 0 } },
  });
  window.history.replaceState({}, "", "/me/security");
  const view = render(<App queryClient={queryClient} />);
  return { queryClient, view };
}

function renderSecurity() {
  return mountSecurity().queryClient;
}

beforeEach(() => localStorage.clear());

afterEach(() => {
  onlineManager.setOnline(true);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  localStorage.clear();
  sessionStorage.clear();
});

test("shows the password warning, passkeys, sessions and lone-Admin guidance", async () => {
  installFetch();
  renderSecurity();

  expect(await screen.findByRole("heading", { name: "My security" })).not.toBeNull();
  expect(
    screen.getByText(
      "With only a password, anyone who learns it can get in. Add an authenticator code on your security page to stop that.",
    ),
  ).not.toBeNull();
  expect(await screen.findByText("Desk key")).not.toBeNull();
  expect(await screen.findByText("This Mac")).not.toBeNull();
  expect(screen.getByText("This device")).not.toBeNull();
  expect(screen.getByText("Phone")).not.toBeNull();
  expect(
    await screen.findByText(
      "You're the only Duckets Admin. If you lose your way in, no one can reset it.",
    ),
  ).not.toBeNull();
  expect(screen.getByRole("link", { name: "Add a second Admin." })).not.toBeNull();
});

test("a non-Admin never loads the lone-Admin account list", async () => {
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me") {
      return Response.json({ ...user, is_admin: false });
    }
    return undefined;
  });
  renderSecurity();

  await screen.findByText("Desk key");
  expect(calls.filter(({ path }) => path === "/api/admin/users")).toHaveLength(0);
  expect(screen.queryByText("You're the only Duckets Admin.")).toBeNull();
});

test("a refused directory read on My security reloads", async () => {
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  const calls = installFetch((request) => {
    if (request.path === "/api/admin/users") {
      return Response.json(
        { error: { code: "not_allowed", message: "ignored" } },
        { status: 403 },
      );
    }
    return undefined;
  });
  renderSecurity();

  await waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
  expect(calls.filter(({ path }) => path === "/api/admin/users")).toHaveLength(1);
});

test("after demotion the lone-Admin line and shared cache are gone", async () => {
  let isAdmin = true;
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  installFetch((request) => {
    if (request.path === "/api/auth/me") {
      return Response.json({ ...user, is_admin: isAdmin });
    }
    return undefined;
  });
  const queryClient = renderSecurity();
  expect(
    await screen.findByText(
      "You're the only Duckets Admin. If you lose your way in, no one can reset it.",
    ),
  ).not.toBeNull();

  isAdmin = false;
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] });
  });

  await waitFor(() =>
    expect(
      screen.queryByText(
        "You're the only Duckets Admin. If you lose your way in, no one can reset it.",
      ),
    ).toBeNull(),
  );
  expect(queryClient.getQueryData(["admin", "users"])).toBeUndefined();
  expect(load).toHaveBeenCalledExactlyOnceWith("/me/security");
});

test("signs out another session and refreshes the list once", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch();
  renderSecurity();

  await browserUser.click(
    await screen.findByRole("button", { name: /^Sign out Phone, started / }),
  );

  await waitFor(() => expect(screen.queryByText("Phone")).toBeNull());
  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/auth/sessions/session-phone" && method === "DELETE",
    ),
  ).toHaveLength(1);
  expect(calls.filter(({ path }) => path === "/api/auth/sessions")).toHaveLength(2);
});

test("two sessions on the same device can be told apart", async () => {
  vi.stubEnv("TZ", "America/New_York");
  const browserUser = userEvent.setup();
  const session = (id: string, device: string, startedAt: string) => ({
    id,
    kind: "browser",
    device,
    started_at: startedAt,
    last_used_at: "2026-12-22T14:02:00+00:00",
    confirmed_at: null,
    current: device === "This Mac",
  });
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/sessions") {
      return Response.json({
        sessions: [
          session("session-current", "This Mac", "2026-12-21T12:00:00+00:00"),
          session("session-first", "Phone", "2026-12-20T12:00:00+00:00"),
          session("session-second", "Phone", "2026-12-22T12:38:00+00:00"),
        ],
      });
    }
    if (request.path === "/api/auth/sessions/session-second" && request.method === "DELETE") {
      return new Response(null, { status: 204 });
    }
    return undefined;
  });
  renderSecurity();

  const second = await screen.findByRole("button", {
    name: "Sign out Phone, started Dec 22, 2026, 7:38 AM",
  });
  expect(
    screen.getByRole("button", { name: "Sign out Phone, started Dec 20, 2026, 7:00 AM" }),
  ).not.toBe(second);
  // Every row shows its times, the current one included.
  expect(
    screen.getByText("Started Dec 21, 2026, 7:00 AM · Last used Dec 22, 2026, 9:02 AM"),
  ).not.toBeNull();

  await browserUser.click(second);

  await waitFor(() =>
    expect(calls.filter(({ method }) => method === "DELETE").map(({ path }) => path)).toEqual([
      "/api/auth/sessions/session-second",
    ]),
  );
});

test("an ended device leaves the list when the list had not loaded yet", async () => {
  const browserUser = userEvent.setup();
  let resolveDelete!: (response: Response) => void;
  const deleteWrite = new Promise<Response>((resolve) => {
    resolveDelete = resolve;
  });
  let resolveBackground!: (response: Response) => void;
  const backgroundRead = new Promise<Response>((resolve) => {
    resolveBackground = resolve;
  });
  let sessionReads = 0;
  const phone = {
    id: "session-phone",
    kind: "browser",
    device: "Phone",
    started_at: "2026-12-20T12:00:00+00:00",
    last_used_at: "2026-12-21T10:00:00+00:00",
    confirmed_at: null,
    current: false,
  };
  installFetch((request) => {
    if (request.path === "/api/auth/sessions") {
      sessionReads += 1;
      if (sessionReads === 2) return backgroundRead;
      return Response.json({ sessions: sessionReads === 1 ? [phone] : [] });
    }
    if (
      request.path === "/api/auth/sessions/session-phone" &&
      request.method === "DELETE"
    ) {
      return deleteWrite;
    }
    return undefined;
  });
  const queryClient = renderSecurity();
  await browserUser.click(
    await screen.findByRole("button", { name: /^Sign out Phone, started / }),
  );

  const resetRead = queryClient.resetQueries({
    queryKey: ["security", "sessions"],
    exact: true,
  });
  await waitFor(() => expect(sessionReads).toBe(2));
  resolveDelete(new Response(null, { status: 204 }));

  try {
    await waitFor(() => expect(sessionReads).toBe(3));
    expect(screen.queryByText("Phone")).toBeNull();
  } finally {
    resolveBackground(Response.json({ sessions: [phone] }));
    await resetRead;
  }
});

test("changes the password only after the existing confirmation step", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/password" && request.method === "POST") {
      return new Response(null, { status: 204 });
    }
    return undefined;
  });
  renderSecurity();

  await browserUser.type(
    await screen.findByLabelText("New password"),
    "a-made-up-new-password",
  );
  await browserUser.type(
    screen.getByLabelText("Current password for this change"),
    "a-made-up-current-password",
  );
  await browserUser.click(screen.getByRole("button", { name: "Change password" }));

  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(
    calls.filter(
      ({ path, method }) => path === "/api/auth/password" && method === "POST",
    ),
  ).toHaveLength(0);
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  await waitFor(() =>
    expect(
      calls.filter(
        ({ path, method }) => path === "/api/auth/password" && method === "POST",
      ),
    ).toHaveLength(1),
  );
  expect(
    calls.find(
      ({ path, method }) => path === "/api/auth/password" && method === "POST",
    )?.body,
  ).toEqual({
    current: "a-made-up-current-password",
    new: "a-made-up-new-password",
  });
  expect(calls.filter(({ path }) => path === "/api/auth/sessions")).toHaveLength(2);
});

const savedNotRefreshed = "Your change was saved, but Duckets couldn't refresh this page.";

test.each([
  ["succeeds", () => new Response(null, { status: 204 }), savedNotRefreshed],
  [
    "fails",
    () =>
      Response.json(
        { error: { code: "household_busy", message: "ignored" } },
        { status: 503 },
      ),
    "Duckets is busy. Try again later.",
  ],
])(
  "a saved password isn't reported as failed when only the refresh fails (the change %s)",
  async (_name, answer, expected) => {
    const browserUser = userEvent.setup();
    let sent = false;
    installFetch((request) => {
      if (request.path === "/api/auth/password" && request.method === "POST") {
        sent = true;
        return answer();
      }
      if (request.path === "/api/auth/state" && sent) {
        throw new TypeError("Failed to fetch");
      }
      return undefined;
    });
    renderSecurity();

    await browserUser.type(
      await screen.findByLabelText("New password"),
      "a-made-up-new-password",
    );
    await browserUser.type(
      screen.getByLabelText("Current password for this change"),
      "a-made-up-current-password",
    );
    await browserUser.click(screen.getByRole("button", { name: "Change password" }));
    const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
    await browserUser.type(
      within(dialog).getByLabelText("Current password"),
      "a-made-up-confirm-password",
    );
    await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

    expect((await screen.findByRole("alert")).textContent).toBe(expected);
  },
);

test.each([
  ["Remove password", "/api/auth/password", false],
  ["Turn off authenticator code", "/api/auth/totp", true],
])("%s isn't reported as failed when only the refresh fails", async (name, path, totpOn) => {
  const browserUser = userEvent.setup();
  let sent = false;
  installFetch((request) => {
    if (request.path === "/api/auth/me") return Response.json({ ...user, totp_on: totpOn });
    if (request.path === path && request.method === "DELETE") {
      sent = true;
      return new Response(null, { status: 204 });
    }
    if (request.path === "/api/auth/state" && sent) throw new TypeError("Failed to fetch");
    return undefined;
  });
  renderSecurity();

  await browserUser.click(await screen.findByRole("button", { name }));
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  expect((await screen.findByRole("alert")).textContent).toBe(savedNotRefreshed);
});

type BrowserUser = ReturnType<typeof userEvent.setup>;

async function confirmCurrent(browserUser: BrowserUser) {
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));
}

function stubPasskeyCreation() {
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", {
    credentials: {
      create: vi.fn(async () => ({
        id: "created-passkey",
        rawId: Uint8Array.from([1]).buffer,
        type: "public-key",
        response: {
          clientDataJSON: Uint8Array.from([2]).buffer,
          attestationObject: Uint8Array.from([3]).buffer,
        },
        getClientExtensionResults: () => ({}),
      })),
    },
  });
}

// Each change on the page, the write it sends and a list it reads again.
const securityChanges = [
  {
    change: "changing the password",
    write: "POST /api/auth/password",
    list: "/api/auth/sessions",
    act: async (browserUser: BrowserUser) => {
      await browserUser.type(
        await screen.findByLabelText("New password"),
        "a-made-up-new-password",
      );
      await browserUser.type(
        screen.getByLabelText("Current password for this change"),
        "a-made-up-current-password",
      );
      await browserUser.click(screen.getByRole("button", { name: "Change password" }));
      await confirmCurrent(browserUser);
    },
  },
  {
    change: "adding a passkey",
    write: "POST /api/auth/passkeys",
    list: "/api/auth/passkeys",
    act: async (browserUser: BrowserUser) => {
      await browserUser.click(await screen.findByRole("button", { name: "Add passkey" }));
      await browserUser.type(screen.getByLabelText("Passkey name"), "Laptop key");
      await browserUser.click(screen.getByRole("button", { name: "Save passkey" }));
      await confirmCurrent(browserUser);
    },
  },
  {
    change: "renaming a passkey",
    write: "PATCH /api/auth/passkeys/key-1",
    list: "/api/auth/passkeys",
    act: async (browserUser: BrowserUser) => {
      await browserUser.click(await screen.findByRole("button", { name: "Rename Desk key" }));
      await browserUser.type(screen.getByLabelText("New name for Desk key"), " two");
      await browserUser.click(screen.getByRole("button", { name: "Save name" }));
    },
  },
  {
    change: "removing a passkey (its own list)",
    write: "DELETE /api/auth/passkeys/key-1",
    list: "/api/auth/passkeys",
    act: async (browserUser: BrowserUser) => {
      await browserUser.click(await screen.findByRole("button", { name: "Remove Desk key" }));
      await confirmCurrent(browserUser);
    },
  },
  {
    change: "removing a passkey (the sessions)",
    write: "DELETE /api/auth/passkeys/key-1",
    list: "/api/auth/sessions",
    act: async (browserUser: BrowserUser) => {
      await browserUser.click(await screen.findByRole("button", { name: "Remove Desk key" }));
      await confirmCurrent(browserUser);
    },
  },
  {
    change: "ending a session",
    write: "DELETE /api/auth/sessions/session-phone",
    list: "/api/auth/sessions",
    act: async (browserUser: BrowserUser) => {
      await browserUser.click(
        await screen.findByRole("button", { name: /^Sign out Phone, started / }),
      );
    },
  },
];

test.each(
  securityChanges.flatMap((change) =>
    // The last one's list answers 503 too: the change's own message still wins.
    (["the list answers 503", "offline", "the change fails"] as const).map((when) => ({
      ...change,
      when,
    })),
  ),
)("$change says it was saved only when it was ($when)", async ({ write, list, act: change, when }) => {
  const browserUser = userEvent.setup();
  stubPasskeyCreation();
  let sent = false;
  installFetch((request) => {
    if (!onlineManager.isOnline()) throw new TypeError("Failed to fetch");
    if (request.path === "/api/auth/passkeys/options") {
      return Response.json({
        challenge_id: "add-challenge",
        challenge: "AQID",
        rp: { id: "duckets.test", name: "Duckets" },
        user: { id: "BAUG", name: user.email, displayName: user.display_name },
        pubKeyCredParams: [{ type: "public-key", alg: -7 }],
      });
    }
    if (`${request.method} ${request.path}` === write) {
      sent = true;
      if (when === "the change fails") {
        return Response.json(
          { error: { code: "household_busy", message: "ignored" } },
          { status: 503 },
        );
      }
      if (when === "offline") onlineManager.setOnline(false);
      return new Response(null, { status: 204 });
    }
    if (sent && when !== "offline" && request.path === list) {
      return Response.json(
        { error: { code: "household_unavailable", message: "ignored" } },
        { status: 503 },
      );
    }
    return undefined;
  });
  renderSecurity();
  await screen.findByText("Desk key");
  await screen.findByText("Phone");

  await change(browserUser);

  if (when === "the change fails") {
    await screen.findByText("This household can't be opened. Try again later.");
    await act(() => new Promise<void>((resolve) => setTimeout(resolve, 10)));
    expect(screen.getByText("Duckets is busy. Try again later.")).not.toBeNull();
    expect(screen.queryByText(savedNotRefreshed)).toBeNull();
  } else {
    expect(await screen.findByText(savedNotRefreshed)).not.toBeNull();
  }
});

const droppedReads = [
  { name: "ending a session", drops: "/api/auth/sessions" },
  { name: "renaming a passkey", drops: "/api/auth/passkeys" },
  { name: "changing the password", drops: "/api/auth/state" },
].map((row) => ({ ...row, ...securityChanges.find(({ change }) => change === row.name)! }));

test.each(
  droppedReads.flatMap((row) => [
    { ...row, outcome: "saved, and says so until it's read", saved: true },
    { ...row, outcome: "failed, and keeps its own message", saved: false },
  ]),
)("the connection drops while $drops is read: $outcome", async ({
  act: change,
  drops,
  saved,
  write,
}) => {
  const browserUser = userEvent.setup();
  let sent = false;
  let dropped = false;
  installFetch((request) => {
    if (sent && request.path === drops && !dropped) {
      dropped = true;
      onlineManager.setOnline(false);
    }
    if (!onlineManager.isOnline()) throw new TypeError("Failed to fetch");
    if (`${request.method} ${request.path}` !== write) return undefined;
    sent = true;
    if (!saved) {
      return Response.json(
        { error: { code: "household_busy", message: "ignored" } },
        { status: 503 },
      );
    }
    // The stand-in server ends the session itself.
    return drops === "/api/auth/sessions" ? undefined : new Response(null, { status: 204 });
  });
  const { queryClient } = mountSecurity(1);
  await screen.findByText("Desk key");
  await screen.findByText("Phone");

  await change(browserUser);

  const message = saved ? savedNotRefreshed : "Duckets is busy. Try again later.";
  expect(await screen.findByText(message)).not.toBeNull();
  const reads = [["auth", "snapshot"], ["security", "passkeys"], ["security", "sessions"]];
  await waitFor(() =>
    expect(
      reads.some((key) => {
        const state = queryClient.getQueryState(key);
        return state?.status === "error" || state?.fetchStatus === "paused";
      }),
    ).toBe(true),
  );

  act(() => onlineManager.setOnline(true));

  await waitFor(() => {
    for (const key of reads) {
      expect(queryClient.getQueryState(key)).toMatchObject({
        status: "success",
        fetchStatus: "idle",
      });
    }
  });
  if (saved) {
    await waitFor(() => expect(screen.queryByText(savedNotRefreshed)).toBeNull());
    if (drops === "/api/auth/sessions") expect(screen.queryByText("Phone")).toBeNull();
  } else {
    await act(() => new Promise<void>((resolve) => setTimeout(resolve, 10)));
    expect(screen.getByText(message)).not.toBeNull();
  }
});

test("the saved message stays while only the sign-in check fails, then goes", async () => {
  const browserUser = userEvent.setup();
  const { act: change, write } = securityChanges[0];
  let checkFails = false;
  installFetch((request) => {
    if (`${request.method} ${request.path}` === write) {
      checkFails = true;
      return new Response(null, { status: 204 });
    }
    return checkFails && request.path === "/api/auth/state"
      ? new Response(null, { status: 503 })
      : undefined;
  });
  mountSecurity();
  await screen.findByText("Phone");
  await change(browserUser);
  await screen.findByText(savedNotRefreshed);
  await act(() => new Promise<void>((resolve) => setTimeout(resolve, 10)));
  expect(screen.getByText(savedNotRefreshed)).not.toBeNull();

  checkFails = false;
  await browserUser.click(screen.getByRole("button", { name: "Try again" }));

  await waitFor(() => expect(screen.queryByText(savedNotRefreshed)).toBeNull());
});

test("a sign-in check that recovers before the list is read leaves no saved message", async () => {
  const browserUser = userEvent.setup();
  const { act: change, write } = securityChanges[0];
  let releaseSessions!: (response: Response) => void;
  let sent = false;
  let checksFailed = 0;
  installFetch((request) => {
    if (`${request.method} ${request.path}` === write) {
      sent = true;
      return new Response(null, { status: 204 });
    }
    if (sent && request.path === "/api/auth/state" && checksFailed === 0) {
      checksFailed += 1;
      return new Response(null, { status: 503 });
    }
    if (sent && request.path === "/api/auth/sessions") {
      return new Promise<Response>((resolve) => {
        releaseSessions = resolve;
      });
    }
    return undefined;
  });
  mountSecurity();
  await screen.findByText("Phone");
  await change(browserUser);
  await browserUser.click(await screen.findByRole("button", { name: "Try again" }));
  await waitFor(() => expect(screen.queryByText(/Can't check sign-in/)).toBeNull());

  await act(async () => releaseSessions(Response.json({ sessions: [] })));

  await waitFor(() => expect(screen.queryByText("Phone")).toBeNull());
  await act(() => new Promise<void>((resolve) => setTimeout(resolve, 10)));
  expect(screen.queryByText(savedNotRefreshed)).toBeNull();
});

test("credential reconciliation starts a session read after the write", async () => {
  const browserUser = userEvent.setup();
  let resolveBackground!: (response: Response) => void;
  const background = new Promise<Response>((resolve) => {
    resolveBackground = resolve;
  });
  let sessionReads = 0;
  installFetch((request) => {
    if (request.path === "/api/auth/sessions") {
      sessionReads += 1;
      return sessionReads === 2
        ? background
        : Response.json({ sessions: [] });
    }
    if (request.path === "/api/auth/password" && request.method === "POST") {
      return new Response(null, { status: 204 });
    }
    return undefined;
  });
  const queryClient = renderSecurity();
  await screen.findByRole("heading", { name: "My security" });
  await waitFor(() => expect(sessionReads).toBe(1));

  const backgroundRead = queryClient.refetchQueries({
    queryKey: ["security", "sessions"],
  });
  await waitFor(() => expect(sessionReads).toBe(2));
  await browserUser.type(
    screen.getByLabelText("New password"),
    "a-made-up-new-password",
  );
  await browserUser.type(
    screen.getByLabelText("Current password for this change"),
    "a-made-up-current-password",
  );
  await browserUser.click(screen.getByRole("button", { name: "Change password" }));
  const confirmation = await screen.findByRole("dialog", {
    name: "Confirm it's you",
  });
  await browserUser.type(
    within(confirmation).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(
    within(confirmation).getByRole("button", { name: "Confirm" }),
  );

  await waitFor(() => expect(sessionReads).toBe(3));
  resolveBackground(Response.json({ sessions: [] }));
  await backgroundRead;
});

test("a last passkey refusal is fixed and is not repeated", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/passkeys/key-1" && request.method === "DELETE") {
      return Response.json(
        { error: { code: "last_sign_in", message: "ignored server detail" } },
        { status: 409 },
      );
    }
    return undefined;
  });
  renderSecurity();

  await browserUser.click(
    await screen.findByRole("button", { name: "Remove Desk key" }),
  );
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Keep a password or a usable passkey so you can sign in.",
  );
  expect(screen.getByText("Desk key")).not.toBeNull();
  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/auth/passkeys/key-1" && method === "DELETE",
    ),
  ).toHaveLength(1);
});

test("removing a passkey refreshes the sessions it may revoke", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/passkeys/key-1" && request.method === "DELETE") {
      return new Response(null, { status: 204 });
    }
    return undefined;
  });
  renderSecurity();

  await browserUser.click(
    await screen.findByRole("button", { name: "Remove Desk key" }),
  );
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  await waitFor(() =>
    expect(calls.filter(({ path }) => path === "/api/auth/sessions")).toHaveLength(2),
  );
  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/auth/passkeys/key-1" && method === "DELETE",
    ),
  ).toHaveLength(1);
});

test("keeps an enrollment secret across a same-account recheck and clears it on close", async () => {
  const browserUser = userEvent.setup();
  const secret = "TOTP-SYNTHETIC-SECRET";
  installFetch((request) => {
    if (request.path === "/api/auth/totp/start" && request.method === "POST") {
      return Response.json({
        secret,
        otpauth_uri: `otpauth://totp/Duckets:${user.email}?secret=${secret}`,
      });
    }
    return undefined;
  });
  const queryClient = renderSecurity();

  await browserUser.click(
    await screen.findByRole("button", { name: "Turn on authenticator code" }),
  );
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  expect(await screen.findByText(secret)).not.toBeNull();
  expect(screen.getByRole("link", { name: "Open authenticator app" })).not.toBeNull();
  const cache = JSON.stringify(
    queryClient.getQueryCache().getAll().map(({ queryKey, state }) => ({
      queryKey,
      data: state.data,
    })),
  );
  expect(cache).not.toContain(secret);
  expect(JSON.stringify(localStorage)).not.toContain(secret);
  expect(JSON.stringify(sessionStorage)).not.toContain(secret);

  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] });
  });
  expect(screen.getByText(secret)).not.toBeNull();

  await browserUser.click(screen.getByRole("button", { name: "Close enrollment" }));
  expect(screen.queryByText(secret)).toBeNull();
});

test("an account change unmounts an enrollment secret", async () => {
  const browserUser = userEvent.setup();
  const secret = "ACCOUNT-CHANGE-SECRET";
  let accountId = "user-1";
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  installFetch((request) => {
    if (request.path === "/api/auth/me") {
      return Response.json({ ...user, id: accountId });
    }
    if (request.path === "/api/auth/totp/start" && request.method === "POST") {
      return Response.json({
        secret,
        otpauth_uri: `otpauth://totp/Duckets:${user.email}?secret=${secret}`,
      });
    }
    return undefined;
  });
  const queryClient = renderSecurity();

  await browserUser.click(
    await screen.findByRole("button", { name: "Turn on authenticator code" }),
  );
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));
  expect(await screen.findByText(secret)).not.toBeNull();

  accountId = "user-2";
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] });
  });

  await waitFor(() => expect(screen.queryByText(secret)).toBeNull());
  expect(reload).toHaveBeenCalled();
});

test("a same-account recheck clears enrollment canceled by password removal", async () => {
  const browserUser = userEvent.setup();
  const secret = "REMOTE-PASSWORD-REMOVAL-SECRET";
  let hasPassword = true;
  installFetch((request) => {
    if (request.path === "/api/auth/me") {
      return Response.json({ ...user, has_password: hasPassword, totp_on: false });
    }
    if (request.path === "/api/auth/totp/start" && request.method === "POST") {
      return Response.json({
        secret,
        otpauth_uri: `otpauth://totp/Duckets:${user.email}?secret=${secret}`,
      });
    }
    return undefined;
  });
  const queryClient = renderSecurity();

  await browserUser.click(
    await screen.findByRole("button", { name: "Turn on authenticator code" }),
  );
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));
  await browserUser.type(
    await screen.findByLabelText("Authenticator code"),
    "123456",
  );
  expect(screen.getByText(secret)).not.toBeNull();

  hasPassword = false;
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] });
  });

  await waitFor(() => expect(screen.queryByText(secret)).toBeNull());
  expect(screen.queryByLabelText("Authenticator code")).toBeNull();
});

test("adds a named passkey through direct state without caching the credential", async () => {
  const browserUser = userEvent.setup();
  const credential = {
    id: "created-passkey",
    rawId: Uint8Array.from([1, 2]).buffer,
    type: "public-key",
    response: {
      clientDataJSON: Uint8Array.from([3, 4]).buffer,
      attestationObject: Uint8Array.from([5, 6]).buffer,
    },
    getClientExtensionResults: () => ({}),
  };
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", {
    credentials: {
      create: vi.fn(async () => credential as unknown as Credential),
    },
  });
  const calls = installFetch((request) => {
    if (
      request.path === "/api/auth/passkeys/options" &&
      request.method === "POST"
    ) {
      return Response.json({
        challenge_id: "add-challenge",
        challenge: "AQID",
        rp: { id: "duckets.test", name: "Duckets" },
        user: { id: "BAUG", name: user.email, displayName: user.display_name },
        pubKeyCredParams: [{ type: "public-key", alg: -7 }],
      });
    }
    if (request.path === "/api/auth/passkeys" && request.method === "POST") {
      return Response.json({ id: "created-key", name: "Laptop key" }, { status: 201 });
    }
    return undefined;
  });
  const queryClient = renderSecurity();

  await browserUser.click(await screen.findByRole("button", { name: "Add passkey" }));
  await browserUser.type(screen.getByLabelText("Passkey name"), "Laptop key");
  await browserUser.click(screen.getByRole("button", { name: "Save passkey" }));
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  await waitFor(() =>
    expect(
      calls.find(
        ({ path, method }) => path === "/api/auth/passkeys" && method === "POST",
      )?.body,
    ).toMatchObject({
      name: "Laptop key",
      challenge_id: "add-challenge",
      passkey: { id: "created-passkey" },
    }),
  );
  const cache = JSON.stringify(
    queryClient.getQueryCache().getAll().map(({ queryKey, state }) => ({
      queryKey,
      data: state.data,
    })),
  );
  expect(cache).not.toContain("created-passkey");
  expect(JSON.stringify(localStorage)).not.toContain("created-passkey");
  expect(JSON.stringify(sessionStorage)).not.toContain("created-passkey");
});

test("renames a passkey without retrying the write", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (
      request.path === "/api/auth/passkeys/key-1" &&
      request.method === "PATCH"
    ) {
      return new Response(null, { status: 204 });
    }
    return undefined;
  });
  renderSecurity();

  await browserUser.click(
    await screen.findByRole("button", { name: "Rename Desk key" }),
  );
  await browserUser.clear(screen.getByLabelText("New name for Desk key"));
  await browserUser.type(screen.getByLabelText("New name for Desk key"), "Phone key");
  await browserUser.click(screen.getByRole("button", { name: "Save name" }));

  await waitFor(() =>
    expect(
      calls.filter(
        ({ path, method }) =>
          path === "/api/auth/passkeys/key-1" && method === "PATCH",
      ),
    ).toHaveLength(1),
  );
  expect(
    calls.find(
      ({ path, method }) =>
        path === "/api/auth/passkeys/key-1" && method === "PATCH",
    )?.body,
  ).toEqual({ name: "Phone key" });
});

test("keeps password security available when passkey registration is refused", async () => {
  const browserUser = userEvent.setup();
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { create: vi.fn() } });
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/passkeys/options") {
      return Response.json(
        { error: { code: "passkeys_need_a_name", message: "ignored server detail" } },
        { status: 409 },
      );
    }
    return undefined;
  });
  renderSecurity();

  await browserUser.click(await screen.findByRole("button", { name: "Add passkey" }));
  await browserUser.type(screen.getByLabelText("Passkey name"), "Laptop key");
  await browserUser.click(screen.getByRole("button", { name: "Save passkey" }));
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Passkeys need a supported name and port. You can still use a password.",
  );
  expect(screen.getByLabelText("New password")).not.toBeNull();
  expect(
    calls.filter(({ path }) => path === "/api/auth/passkeys/options"),
  ).toHaveLength(1);
  expect(
    calls.filter(
      ({ path, method }) => path === "/api/auth/passkeys" && method === "POST",
    ),
  ).toHaveLength(0);
});

test("keeps password_needed local while starting authenticator enrollment", async () => {
  const browserUser = userEvent.setup();
  installFetch((request) => {
    if (request.path === "/api/auth/totp/start") {
      return Response.json(
        { error: { code: "password_needed", message: "ignored server detail" } },
        { status: 409 },
      );
    }
    return undefined;
  });
  renderSecurity();

  await browserUser.click(
    await screen.findByRole("button", { name: "Turn on authenticator code" }),
  );
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Add a password before turning on authenticator codes.",
  );
  expect(screen.queryByLabelText("Authenticator code")).toBeNull();
});

test("keeps code_failed local and never retries authenticator verification", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/totp/start") {
      return Response.json({
        secret: "VERIFY-SYNTHETIC-SECRET",
        otpauth_uri: "otpauth://totp/Duckets:alex@example.test?secret=VERIFY",
      });
    }
    if (request.path === "/api/auth/totp/finish") {
      return Response.json(
        { error: { code: "code_failed", message: "ignored server detail" } },
        { status: 401 },
      );
    }
    return undefined;
  });
  renderSecurity();

  await browserUser.click(
    await screen.findByRole("button", { name: "Turn on authenticator code" }),
  );
  let dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));
  await browserUser.type(
    await screen.findByLabelText("Authenticator code"),
    "123456",
  );
  await browserUser.click(screen.getByRole("button", { name: "Verify code" }));
  dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "That authenticator code isn't correct.",
  );
  expect(
    calls.filter(({ path }) => path === "/api/auth/totp/finish"),
  ).toHaveLength(1);
  expect(screen.getByText("VERIFY-SYNTHETIC-SECRET")).not.toBeNull();
});

test("removing a password explains that authenticator codes turn off", async () => {
  const browserUser = userEvent.setup();
  let passwordRemoved = false;
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me" && passwordRemoved) {
      return Response.json({ ...user, has_password: false, totp_on: false });
    }
    if (request.path === "/api/auth/me") {
      return Response.json({ ...user, totp_on: true });
    }
    if (request.path === "/api/auth/password" && request.method === "DELETE") {
      passwordRemoved = true;
      return new Response(null, { status: 204 });
    }
    return undefined;
  });
  renderSecurity();

  expect(
    await screen.findByText(
      "Removing your password also turns off authenticator codes.",
    ),
  ).not.toBeNull();
  await browserUser.click(screen.getByRole("button", { name: "Remove password" }));
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  await waitFor(() =>
    expect(
      calls.filter(
        ({ path, method }) =>
          path === "/api/auth/password" && method === "DELETE",
      ),
    ).toHaveLength(1),
  );
  expect(await screen.findByText("No password is set for your account.")).not.toBeNull();
  expect(calls.filter(({ path }) => path === "/api/auth/sessions")).toHaveLength(2);
});

test("turns authenticator codes off with one confirmed write", async () => {
  const browserUser = userEvent.setup();
  let totpOn = true;
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me") {
      return Response.json({ ...user, totp_on: totpOn });
    }
    if (request.path === "/api/auth/totp" && request.method === "DELETE") {
      totpOn = false;
      return new Response(null, { status: 204 });
    }
    return undefined;
  });
  renderSecurity();

  await browserUser.click(
    await screen.findByRole("button", { name: "Turn off authenticator code" }),
  );
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  expect(
    await screen.findByRole("button", { name: "Turn on authenticator code" }),
  ).not.toBeNull();
  expect(
    calls.filter(
      ({ path, method }) => path === "/api/auth/totp" && method === "DELETE",
    ),
  ).toHaveLength(1);
  expect(calls.filter(({ path }) => path === "/api/auth/sessions")).toHaveLength(2);
});

test("finishing authenticator enrollment refreshes the sessions it revokes", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/totp/start") {
      return Response.json({
        secret: "FINISH-SYNTHETIC-SECRET",
        otpauth_uri: "otpauth://totp/Duckets:alex@example.test?secret=FINISH",
      });
    }
    if (request.path === "/api/auth/totp/finish") {
      return new Response(null, { status: 204 });
    }
    return undefined;
  });
  renderSecurity();

  await browserUser.click(
    await screen.findByRole("button", { name: "Turn on authenticator code" }),
  );
  let dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));
  await browserUser.type(
    await screen.findByLabelText("Authenticator code"),
    "123456",
  );
  await browserUser.click(screen.getByRole("button", { name: "Verify code" }));
  dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  await waitFor(() =>
    expect(calls.filter(({ path }) => path === "/api/auth/sessions")).toHaveLength(2),
  );
  expect(screen.queryByText("FINISH-SYNTHETIC-SECRET")).toBeNull();
});

test("a password removal with an uncertain outcome clears stale enrollment and reconciles", async () => {
  const browserUser = userEvent.setup();
  let removed = false;
  const secret = "CANCELED-PENDING-SECRET";
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me") {
      return Response.json({
        ...user,
        has_password: !removed,
        totp_on: false,
      });
    }
    if (request.path === "/api/auth/totp/start") {
      return Response.json({
        secret,
        otpauth_uri: `otpauth://totp/Duckets:${user.email}?secret=${secret}`,
      });
    }
    if (request.path === "/api/auth/password" && request.method === "DELETE") {
      removed = true;
      throw new TypeError("connection lost");
    }
    return undefined;
  });
  renderSecurity();

  await browserUser.click(
    await screen.findByRole("button", { name: "Turn on authenticator code" }),
  );
  let dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));
  expect(await screen.findByText(secret)).not.toBeNull();
  await browserUser.click(screen.getByRole("button", { name: "Remove password" }));
  dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Something went wrong. Try again.",
  );
  await waitFor(() =>
    expect(screen.getByText("No password is set for your account.")).not.toBeNull(),
  );
  expect(screen.queryByText(secret)).toBeNull();
  expect(screen.queryByLabelText("Authenticator code")).toBeNull();
  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/auth/password" && method === "DELETE",
    ),
  ).toHaveLength(1);
  expect(calls.filter(({ path }) => path === "/api/auth/sessions")).toHaveLength(2);
});

test("a failed Admin-list recheck hides stale lone-Admin guidance", async () => {
  let failed = false;
  installFetch((request) => {
    if (request.path === "/api/admin/users" && failed) {
      return Response.json(
        { error: { code: "server_error", message: "ignored" } },
        { status: 500 },
      );
    }
    return undefined;
  });
  const queryClient = renderSecurity();
  expect(
    await screen.findByText(
      "You're the only Duckets Admin. If you lose your way in, no one can reset it.",
    ),
  ).not.toBeNull();

  failed = true;
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["admin", "users"] });
  });

  await waitFor(() =>
    expect(
      screen.queryByText(
        "You're the only Duckets Admin. If you lose your way in, no one can reset it.",
      ),
    ).toBeNull(),
  );
});

test("a late passkey response after unmount does not refetch or repeat a write", async () => {
  const browserUser = userEvent.setup();
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", {
    credentials: {
      create: vi.fn(async () =>
        ({
          id: "late-passkey",
          rawId: Uint8Array.from([1]).buffer,
          type: "public-key",
          response: {
            clientDataJSON: Uint8Array.from([2]).buffer,
            attestationObject: Uint8Array.from([3]).buffer,
          },
          getClientExtensionResults: () => ({}),
        }) as unknown as Credential),
    },
  });
  let resolveWrite!: (response: Response) => void;
  const write = new Promise<Response>((resolve) => {
    resolveWrite = resolve;
  });
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/passkeys/options") {
      return Response.json({
        challenge_id: "late-challenge",
        challenge: "AQID",
        rp: { id: "duckets.test", name: "Duckets" },
        user: { id: "BAUG", name: user.email, displayName: user.display_name },
        pubKeyCredParams: [{ type: "public-key", alg: -7 }],
      });
    }
    if (request.path === "/api/auth/passkeys" && request.method === "POST") {
      return write;
    }
    return undefined;
  });
  const { view } = mountSecurity();

  await browserUser.click(await screen.findByRole("button", { name: "Add passkey" }));
  await browserUser.type(screen.getByLabelText("Passkey name"), "Late key");
  await browserUser.click(screen.getByRole("button", { name: "Save passkey" }));
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));
  await waitFor(() =>
    expect(
      calls.filter(
        ({ path, method }) => path === "/api/auth/passkeys" && method === "POST",
      ),
    ).toHaveLength(1),
  );
  const listReads = calls.filter(
    ({ path, method }) => path === "/api/auth/passkeys" && method === "GET",
  ).length;

  view.unmount();
  await act(async () => {
    resolveWrite(Response.json({ id: "late-key", name: "Late key" }, { status: 201 }));
    await Promise.resolve();
  });

  expect(
    calls.filter(
      ({ path, method }) => path === "/api/auth/passkeys" && method === "GET",
    ).length,
  ).toBe(listReads);
  expect(
    calls.filter(
      ({ path, method }) => path === "/api/auth/passkeys" && method === "POST",
    ),
  ).toHaveLength(1);
});

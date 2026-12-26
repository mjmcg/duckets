import { focusManager, onlineManager, QueryClient } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
  focusManager.setFocused(undefined);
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
      "With only a password, anyone who learns it can get in. Add an authenticator code below to stop that.",
    ),
  ).not.toBeNull();
  expect(await screen.findByText("Desk key")).not.toBeNull();
  expect(await screen.findByText("This Mac")).not.toBeNull();
  expect(screen.getByText("This device")).not.toBeNull();
  expect(screen.getByText("Phone")).not.toBeNull();
  expect(
    await screen.findByText(
      "You're the only Duckets Admin. If you lose your way in, you can only reset it on the computer that runs Duckets, with the command duckets reset-admin.",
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
  expect(screen.queryByText(/^You're the only Duckets Admin\./)).toBeNull();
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
      "You're the only Duckets Admin. If you lose your way in, you can only reset it on the computer that runs Duckets, with the command duckets reset-admin.",
    ),
  ).not.toBeNull();

  isAdmin = false;
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] });
  });

  await waitFor(() =>
    expect(
      screen.queryByText(
        "You're the only Duckets Admin. If you lose your way in, you can only reset it on the computer that runs Duckets, with the command duckets reset-admin.",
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

const saveSuccessful = "Save successful";
const listOutOfDate = "Duckets couldn't refresh this list. It may be out of date.";
const listUnavailable = "This household can't be opened. Try again later.";

type BrowserUser = ReturnType<typeof userEvent.setup>;

function refused(code: string) {
  return Response.json({ error: { code, message: "ignored" } }, { status: 503 });
}

// Long enough for anything that's going to be drawn to be drawn.
function settle() {
  return act(() => new Promise<void>((resolve) => setTimeout(resolve, 10)));
}

function isOff(button: HTMLButtonElement) {
  return button.disabled || button.getAttribute("aria-disabled") === "true";
}

function stuckButtons() {
  return screen.getAllByRole<HTMLButtonElement>("button").filter(isOff);
}

// Every button on the page itself, by name: the ones that are off, and the ones that aren't.
function pageButtons() {
  const buttons = within(screen.getByRole("main")).getAllByRole<HTMLButtonElement>("button");
  const names = (off: boolean) =>
    buttons
      .filter((button) => isOff(button) === off)
      .map((button) =>
        (button.getAttribute("aria-label") ?? button.textContent!).replace(/, started .*/, ""),
      );
  return { off: names(true), on: names(false) };
}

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

async function changePassword(browserUser: BrowserUser) {
  await browserUser.type(screen.getByLabelText("New password"), "a-made-up-new-password");
  await browserUser.type(
    screen.getByLabelText("Current password for this change"),
    "a-made-up-current-password",
  );
  await browserUser.click(screen.getByRole("button", { name: "Change password" }));
  await confirmCurrent(browserUser);
}

async function endPhone(browserUser: BrowserUser) {
  await browserUser.click(screen.getByRole("button", { name: /^Sign out Phone, started / }));
}

async function removeDeskKey(browserUser: BrowserUser) {
  await browserUser.click(screen.getByRole("button", { name: "Remove Desk key" }));
  await confirmCurrent(browserUser);
}

async function renameDeskKey(browserUser: BrowserUser) {
  await browserUser.click(screen.getByRole("button", { name: "Rename Desk key" }));
  await browserUser.type(screen.getByLabelText("New name for Desk key"), " two");
  await browserUser.click(screen.getByRole("button", { name: "Save name" }));
}

// Every button that starts a change, in the order they're shown.
const changeButtons = {
  password: ["Change password", "Remove password"],
  codes: ["Turn on authenticator code"],
  key: ["Rename Desk key", "Remove Desk key"],
  add: ["Add passkey"],
  session: ["Sign out Phone"],
};

// Every change on the page, and the write it sends. `buttons` differ while it's made, and
// `failedButtons` if it fails, when its form stays open. `lists` are read again after it.
type SecurityChange = {
  change: string;
  write: string;
  make: (browserUser: BrowserUser) => Promise<void>;
  totpOn?: boolean;
  buttons?: Partial<typeof changeButtons>;
  failedButtons?: Partial<typeof changeButtons>;
  lists?: number;
};

const securityChanges: SecurityChange[] = [
  { change: "changing the password", write: "POST /api/auth/password", make: changePassword },
  {
    change: "removing the password",
    write: "DELETE /api/auth/password",
    lists: 2,
    make: async (browserUser: BrowserUser) => {
      await browserUser.click(screen.getByRole("button", { name: "Remove password" }));
      await confirmCurrent(browserUser);
    },
  },
  {
    change: "turning authenticator codes on",
    write: "POST /api/auth/totp/finish",
    make: async (browserUser: BrowserUser) => {
      await browserUser.click(screen.getByRole("button", { name: "Turn on authenticator code" }));
      await confirmCurrent(browserUser);
      await browserUser.type(await screen.findByLabelText("Authenticator code"), "123456");
      // Starting isn't a change yet.
      expect(screen.queryByText(saveSuccessful)).toBeNull();
      await browserUser.click(screen.getByRole("button", { name: "Verify code" }));
      await confirmCurrent(browserUser);
    },
  },
  {
    change: "turning authenticator codes off",
    write: "DELETE /api/auth/totp",
    totpOn: true,
    buttons: { codes: ["Turn off authenticator code"] },
    make: async (browserUser: BrowserUser) => {
      await browserUser.click(screen.getByRole("button", { name: "Turn off authenticator code" }));
      await confirmCurrent(browserUser);
    },
  },
  {
    change: "adding a passkey",
    write: "POST /api/auth/passkeys",
    failedButtons: { add: ["Save passkey"] },
    make: async (browserUser: BrowserUser) => {
      await browserUser.click(screen.getByRole("button", { name: "Add passkey" }));
      await browserUser.type(screen.getByLabelText("Passkey name"), "Laptop key");
      await browserUser.click(screen.getByRole("button", { name: "Save passkey" }));
      await confirmCurrent(browserUser);
    },
  },
  {
    change: "renaming a passkey",
    write: "PATCH /api/auth/passkeys/key-1",
    failedButtons: { key: ["Save name"] },
    make: renameDeskKey,
  },
  {
    change: "removing a passkey",
    write: "DELETE /api/auth/passkeys/key-1",
    lists: 2,
    make: removeDeskKey,
  },
  {
    change: "ending a session",
    write: "DELETE /api/auth/sessions/session-phone",
    make: endPhone,
  },
];

test.each(
  securityChanges.flatMap((row) =>
    [true, false].flatMap((saved) =>
      [true, false].map((readable) => ({
        ...row,
        saved,
        readable,
        outcome: `${saved ? "saved" : "failed"}, then the reads ${readable ? "succeed" : "fail"}`,
      })),
    ),
  ),
)("$change says so as soon as the server answers, and the next waits ($outcome)", async ({
  buttons,
  failedButtons,
  lists = 1,
  make,
  readable,
  saved,
  totpOn = false,
  write,
}) => {
  const browserUser = userEvent.setup();
  stubPasskeyCreation();
  let sent = false;
  let releaseReads!: () => void;
  const readsReleased = new Promise<void>((resolve) => {
    releaseReads = resolve;
  });
  let readsHeld = 0;
  installFetch((request) => {
    if (`${request.method} ${request.path}` === write) {
      sent = true;
      return saved ? new Response(null, { status: 204 }) : refused("household_busy");
    }
    if (request.path === "/api/auth/me") return Response.json({ ...user, totp_on: totpOn });
    if (request.path === "/api/auth/totp/start") {
      return Response.json({ secret: "MADE-UP-SECRET", otpauth_uri: "otpauth://totp/made-up" });
    }
    if (request.path === "/api/auth/passkeys/options") {
      return Response.json({
        challenge_id: "add-challenge",
        challenge: "AQID",
        rp: { id: "duckets.test", name: "Duckets" },
        user: { id: "BAUG", name: user.email, displayName: user.display_name },
        pubKeyCredParams: [{ type: "public-key", alg: -7 }],
      });
    }
    return undefined;
  });
  // Every read after the change waits, then succeeds or fails.
  const answer = globalThis.fetch;
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    if (sent && readCall(input, init).method === "GET") {
      readsHeld += 1;
      await readsReleased;
      if (!readable) return refused("household_unavailable");
    }
    return answer(input, init);
  });
  renderSecurity();
  await screen.findByText("Desk key");
  await screen.findByText("Phone");
  const regions = screen.getAllByRole("status");
  const startsAChange = Object.values({
    ...changeButtons,
    ...buttons,
    ...(saved ? {} : failedButtons),
  }).flat();
  const cancel = !saved && failedButtons ? ["Cancel"] : [];

  await make(browserUser);

  await waitFor(() => expect(readsHeld).toBeGreaterThan(0));
  await settle();
  if (saved) {
    // Said in a region that was there before it, or a screen reader may miss it.
    const region = screen.getByText(saveSuccessful).closest<HTMLElement>('[role="status"]')!;
    expect(regions).toContain(region);
  } else {
    expect(screen.getByText("Duckets is busy. Try again later.")).not.toBeNull();
    expect(screen.queryByText(saveSuccessful)).toBeNull();
  }
  expect(pageButtons()).toEqual({ off: startsAChange, on: cancel });

  releaseReads();
  await waitFor(() => expect(pageButtons().off).toEqual([]));
  expect(pageButtons().on.filter((name) => name !== "Cancel")).toEqual(startsAChange);
  expect(screen.queryAllByText(listOutOfDate)).toHaveLength(readable ? 0 : lists);
  if (saved) {
    // What failed after the change isn't reported as the change failing.
    expect(screen.getByText(saveSuccessful)).not.toBeNull();
    expect(screen.queryByText("Something went wrong. Try again.")).toBeNull();
    expect(screen.queryByText(listUnavailable)).toBeNull();
  } else {
    expect(screen.getByText("Duckets is busy. Try again later.")).not.toBeNull();
    expect(screen.queryByText(saveSuccessful)).toBeNull();
  }
});

test("another change waits until the last one's list is read, and what's typed is kept", async () => {
  const browserUser = userEvent.setup();
  stubPasskeyCreation();
  let releaseList!: () => void;
  const listReleased = new Promise<void>((resolve) => {
    releaseList = resolve;
  });
  let renamed = false;
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/totp/start") {
      return Response.json({ secret: "MADE-UP-SECRET", otpauth_uri: "otpauth://totp/made-up" });
    }
    if (request.method === "PATCH") {
      renamed = true;
      return new Response(null, { status: 204 });
    }
    return renamed && request.path === "/api/auth/passkeys"
      ? listReleased.then(() => Response.json({ passkeys: [] }))
      : undefined;
  });
  renderSecurity();
  await screen.findByText("Desk key");
  await screen.findByText("Phone");
  await browserUser.click(screen.getByRole("button", { name: "Turn on authenticator code" }));
  await confirmCurrent(browserUser);
  await screen.findByLabelText("Authenticator code");
  await browserUser.click(screen.getByRole("button", { name: "Add passkey" }));
  await renameDeskKey(browserUser);
  await screen.findByText(saveSuccessful);

  expect(pageButtons()).toEqual({
    off: [
      "Change password",
      "Remove password",
      "Verify code",
      "Rename Desk key",
      "Remove Desk key",
      "Save passkey",
      "Sign out Phone",
    ],
    on: ["Close enrollment", "Cancel"],
  });
  const typed = {
    "New password": "a-made-up-new-password",
    "Authenticator code": "123456",
    "Passkey name": "Laptop key",
  };
  for (const [label, text] of Object.entries(typed)) {
    await browserUser.type(screen.getByLabelText(label), text);
  }
  await endPhone(browserUser);
  expect(calls.filter(({ method }) => method === "DELETE")).toHaveLength(0);

  releaseList();

  await waitFor(() => expect(pageButtons().off).toEqual([]));
  for (const [label, text] of Object.entries(typed)) {
    expect(screen.getByLabelText<HTMLInputElement>(label).value).toBe(text);
  }
  await endPhone(browserUser);
  await waitFor(() => expect(screen.queryByText("Phone")).toBeNull());
  expect(calls.filter(({ method }) => method === "DELETE")).toHaveLength(1);
});

test.each([
  { what: "session", list: "sessions", item: "Phone", remove: endPhone, again: /^Sign out Phone/ },
  {
    what: "passkey",
    list: "passkeys",
    item: "Desk key",
    remove: removeDeskKey,
    again: "Remove Desk key",
  },
])("a finished $what removal can't be sent again", async ({ again, item, list, remove }) => {
  const browserUser = userEvent.setup();
  let releaseList!: () => void;
  const listReleased = new Promise<void>((resolve) => {
    releaseList = resolve;
  });
  let removed = false;
  const calls = installFetch((request) => {
    if (request.method === "DELETE") {
      removed = true;
      return new Response(null, { status: 204 });
    }
    return removed && request.path === `/api/auth/${list}`
      ? listReleased.then(() => Response.json({ [list]: [] }))
      : undefined;
  });
  renderSecurity();
  await screen.findByText("Desk key");
  await screen.findByText("Phone");
  await remove(browserUser);
  await screen.findByText(saveSuccessful);

  await browserUser.click(screen.getByRole("button", { name: again }));
  await settle();

  expect(calls.filter(({ method }) => method === "DELETE")).toHaveLength(1);
  expect(screen.queryByRole("dialog")).toBeNull();

  releaseList();

  await waitFor(() => expect(screen.queryByText(item)).toBeNull());
  await waitFor(() => expect(pageButtons().off).toEqual([]));
});

test("a button can't send again while its own request is on its way", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) =>
    request.method === "DELETE" ? new Promise<Response>(() => undefined) : undefined,
  );
  renderSecurity();
  const signOut = await screen.findByRole("button", { name: /^Sign out Phone, started / });

  await browserUser.dblClick(signOut);
  await browserUser.click(signOut);

  expect(signOut.textContent).toBe("Signing out…");
  expect(calls.filter(({ method }) => method === "DELETE")).toHaveLength(1);
  // The other buttons are off already, not only once the server has answered.
  expect(pageButtons().off).toContain("Remove password");
});

// Starts adding a passkey and confirms it. Every read of the list after the first one is held.
async function addLaptopKey(answer: () => Response, confirm = confirmCurrent) {
  const browserUser = userEvent.setup();
  let listReads = 0;
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/passkeys/options") {
      return Response.json({
        challenge_id: "add-challenge",
        challenge: "AQID",
        rp: { id: "duckets.test", name: "Duckets" },
        user: { id: "BAUG", name: user.email, displayName: user.display_name },
        pubKeyCredParams: [{ type: "public-key", alg: -7 }],
      });
    }
    if (request.path !== "/api/auth/passkeys") return undefined;
    if (request.method === "POST") return answer();
    listReads += 1;
    return listReads > 1 ? new Promise<Response>(() => undefined) : undefined;
  });
  renderSecurity();
  await screen.findByText("Desk key");
  await screen.findByText("Phone");
  await browserUser.click(screen.getByRole("button", { name: "Add passkey" }));
  await browserUser.type(screen.getByLabelText("Passkey name"), "Laptop key");
  await browserUser.click(screen.getByRole("button", { name: "Save passkey" }));
  await confirm(browserUser);
  return (method: string) =>
    calls.filter((call) => call.path === "/api/auth/passkeys" && call.method === method).length;
}

test.each([
  {
    where: "Confirm it's you",
    confirm: async (browserUser: BrowserUser) => {
      const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
      await browserUser.click(within(dialog).getByRole("button", { name: "Cancel" }));
    },
  },
  {
    where: "the browser's passkey prompt",
    confirm: async (browserUser: BrowserUser) => {
      const create = vi.mocked(navigator.credentials.create);
      create.mockRejectedValue(new DOMException("cancelled", "NotAllowedError"));
      await confirmCurrent(browserUser);
      await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
    },
  },
])("cancelling a new passkey in $where reads nothing and keeps its name", async ({ confirm }) => {
  stubPasskeyCreation();
  const sent = await addLaptopKey(() => new Response(null, { status: 204 }), confirm);

  await screen.findByRole("button", { name: "Save passkey" });
  await settle();

  expect(sent("POST")).toBe(0);
  expect(sent("GET")).toBe(1);
  expect(pageButtons().off).toEqual([]);
  expect(screen.getByLabelText<HTMLInputElement>("Passkey name").value).toBe("Laptop key");
});

test.each([
  { outcome: "worked", answer: () => new Response(null, { status: 204 }) },
  { outcome: "failed", answer: () => refused("household_busy") },
  {
    outcome: "lost its answer",
    answer: () => {
      throw new TypeError("connection lost");
    },
  },
])("a new passkey that was sent and $outcome reads the list again", async ({ answer }) => {
  stubPasskeyCreation();
  const sent = await addLaptopKey(answer);

  await waitFor(() => expect(sent("GET")).toBe(2));
  expect(sent("POST")).toBe(1);
});

test("a new password typed while the old one is being removed is kept", async () => {
  const browserUser = userEvent.setup();
  let answerRemoval!: (response: Response) => void;
  const removal = new Promise<Response>((resolve) => {
    answerRemoval = resolve;
  });
  let releaseAccount!: () => void;
  const accountReleased = new Promise<void>((resolve) => {
    releaseAccount = resolve;
  });
  let sent = false;
  installFetch((request) => {
    if (request.method === "DELETE") {
      sent = true;
      return removal;
    }
    return sent && request.path === "/api/auth/me"
      ? accountReleased.then(() => Response.json({ ...user, has_password: false }))
      : undefined;
  });
  renderSecurity();
  await browserUser.type(
    await screen.findByLabelText("Current password for this change"),
    "a-made-up-current-password",
  );
  await browserUser.click(screen.getByRole("button", { name: "Remove password" }));
  await confirmCurrent(browserUser);
  await waitFor(() => expect(sent).toBe(true));
  await browserUser.type(screen.getByLabelText("New password"), "a-made-up-new-password");

  await act(async () => answerRemoval(new Response(null, { status: 204 })));

  await screen.findByText(saveSuccessful);
  const current = screen.getByLabelText<HTMLInputElement>("Current password for this change");
  expect(current.value).toBe("");

  releaseAccount();

  await screen.findByRole("button", { name: "Set password" });
  expect(screen.getByLabelText<HTMLInputElement>("New password").value).toBe(
    "a-made-up-new-password",
  );
});

test("out of view, both lists say at once that they couldn't be read again", async () => {
  const browserUser = userEvent.setup();
  let removed = false;
  installFetch((request) => {
    if (request.method === "DELETE") {
      removed = true;
      focusManager.setFocused(false);
      return new Response(null, { status: 204 });
    }
    if (!focusManager.isFocused()) throw new TypeError("Failed to fetch");
    return removed && request.path === "/api/auth/passkeys"
      ? Response.json({ passkeys: [] })
      : undefined;
  });
  mountSecurity(1);
  await screen.findByText("Desk key");
  await screen.findByText("Phone");

  await removeDeskKey(browserUser);

  await waitFor(() => expect(screen.getAllByText(listOutOfDate)).toHaveLength(2));
  expect(screen.getByText(saveSuccessful)).not.toBeNull();
  await waitFor(() => expect(stuckButtons()).toEqual([]));

  act(() => focusManager.setFocused(true));

  await waitFor(() => expect(screen.queryByText(listOutOfDate)).toBeNull());
  expect(screen.queryByText("Desk key")).toBeNull();
});

test("removing a passkey reads the passkey list again", async () => {
  const browserUser = userEvent.setup();
  let removed = false;
  let failing = true;
  installFetch((request) => {
    if (request.method === "DELETE") {
      removed = true;
      return new Response(null, { status: 204 });
    }
    if (!removed || request.path !== "/api/auth/passkeys") return undefined;
    return failing ? refused("household_unavailable") : Response.json({ passkeys: [] });
  });
  mountSecurity(1);
  await screen.findByText("Desk key");
  await screen.findByText("Phone");

  await removeDeskKey(browserUser);

  // Only the passkeys say so: the sessions were read.
  const line = await screen.findByText(listOutOfDate);
  expect(line.closest("section")).toBe(
    screen.getByRole("heading", { name: "Passkeys" }).closest("section"),
  );
  expect(screen.getByText("Desk key")).not.toBeNull();

  failing = false;
  act(() => focusManager.setFocused(false));
  act(() => focusManager.setFocused(true));

  await waitFor(() => expect(screen.queryByText("Desk key")).toBeNull());
  expect(screen.queryByText(listOutOfDate)).toBeNull();
});

test.each([
  { timing: "before", when: "DELETE /api/auth/sessions/session-phone" },
  { timing: "during", when: "GET /api/auth/sessions" },
])("out of view, a connection lost $timing the re-read leaves nothing stuck", async ({ when }) => {
  const browserUser = userEvent.setup();
  let sent = false;
  let dropped = false;
  installFetch((request) => {
    const call = `${request.method} ${request.path}`;
    if (call === "DELETE /api/auth/sessions/session-phone") sent = true;
    const drops = sent && !dropped && call === when;
    if (drops) {
      dropped = true;
      focusManager.setFocused(false);
      onlineManager.setOnline(false);
    }
    // The answer to the change itself still arrives.
    if (!onlineManager.isOnline() && !(drops && request.method === "DELETE")) {
      throw new TypeError("Failed to fetch");
    }
    return undefined;
  });
  const { queryClient } = mountSecurity(1);
  await screen.findByText("Phone");

  await endPhone(browserUser);

  expect(await screen.findByText(saveSuccessful)).not.toBeNull();
  await waitFor(() =>
    expect(queryClient.getQueryState(["security", "sessions"])?.status).toBe("error"),
  );
  expect(screen.getByText(saveSuccessful)).not.toBeNull();

  act(() => {
    onlineManager.setOnline(true);
    focusManager.setFocused(true);
  });

  await waitFor(() => expect(screen.queryByText("Phone")).toBeNull());
  await waitFor(() => expect(stuckButtons()).toEqual([]));
  expect(screen.queryByText(listOutOfDate)).toBeNull();
});

test.each([
  { list: "sessions", make: endPhone, write: "DELETE /api/auth/sessions/session-phone" },
  { list: "passkeys", make: renameDeskKey, write: "PATCH /api/auth/passkeys/key-1" },
])("the $list list says it may be out of date until it's read", async ({ list, make, write }) => {
  const browserUser = userEvent.setup();
  installFetch((request) => {
    if (!onlineManager.isOnline()) throw new TypeError("Failed to fetch");
    if (`${request.method} ${request.path}` !== write) return undefined;
    // Offline before the list is read again, not during it.
    onlineManager.setOnline(false);
    return new Response(null, { status: 204 });
  });
  mountSecurity(1);
  await screen.findByText("Desk key");
  await screen.findByText("Phone");
  expect(screen.queryByText(listOutOfDate)).toBeNull();

  await make(browserUser);

  // One list says so, above what it last held.
  const section = screen
    .getByRole("heading", { name: list === "sessions" ? "Signed-in sessions" : "Passkeys" })
    .closest("section")!;
  expect(await within(section).findByText(listOutOfDate)).not.toBeNull();
  expect(screen.getAllByText(listOutOfDate)).toHaveLength(1);
  expect(within(section).getByText(list === "sessions" ? "Phone" : "Desk key")).not.toBeNull();

  await browserUser.click(screen.getByRole("button", { name: "Remove password" }));
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(screen.getByText(listOutOfDate)).not.toBeNull();

  act(() => onlineManager.setOnline(true));

  await waitFor(() => expect(screen.queryByText(listOutOfDate)).toBeNull());
});

test.each(["sessions", "passkeys"])(
  "a %s list never read keeps its own error, and the saved message while it loads",
  async (list) => {
    const browserUser = userEvent.setup();
    let releaseList!: (response: Response) => void;
    let back = false;
    installFetch((request) => {
      if (request.path === `/api/auth/${list}`) {
        return back
          ? new Promise<Response>((resolve) => {
              releaseList = resolve;
            })
          : refused("household_unavailable");
      }
      if (!onlineManager.isOnline()) throw new TypeError("Failed to fetch");
      if (request.path !== "/api/auth/password") return undefined;
      onlineManager.setOnline(false);
      return new Response(null, { status: 204 });
    });
    renderSecurity();
    await screen.findByText(listUnavailable);

    await changePassword(browserUser);

    await screen.findByText(/Can't check sign-in/);
    await screen.findByRole("button", { name: "Change password" });
    expect(screen.getByText(saveSuccessful)).not.toBeNull();
    expect(screen.getByText(listUnavailable)).not.toBeNull();

    back = true;
    act(() => onlineManager.setOnline(true));

    expect(await screen.findByText(`Loading ${list}…`)).not.toBeNull();
    await settle();
    expect(screen.getByText(saveSuccessful)).not.toBeNull();
    await act(async () => releaseList(Response.json({ [list]: [] })));
    await waitFor(() => expect(screen.queryByText(`Loading ${list}…`)).toBeNull());
  },
);

test("the saved message goes on a click outside it or the next action, not on a scroll", async () => {
  const browserUser = userEvent.setup();
  installFetch((request) =>
    request.path === "/api/auth/passkeys/key-1" ? new Response(null, { status: 204 }) : undefined,
  );
  renderSecurity();
  await screen.findByText("Desk key");
  await screen.findByText("Phone");
  const heading = screen.getByRole("heading", { name: "My security" });

  await endPhone(browserUser);
  await browserUser.click(await screen.findByText(saveSuccessful));
  expect(screen.getByText(saveSuccessful)).not.toBeNull();

  // What a browser sends when a touch turns into a scroll.
  fireEvent.pointerDown(heading, { pointerType: "touch" });
  fireEvent.pointerCancel(heading, { pointerType: "touch" });
  expect(screen.getByText(saveSuccessful)).not.toBeNull();

  await browserUser.click(heading);
  expect(screen.queryByText(saveSuccessful)).toBeNull();

  await waitFor(() => expect(stuckButtons()).toEqual([]));
  await renameDeskKey(browserUser);
  await screen.findByText(saveSuccessful);
  await waitFor(() => expect(stuckButtons()).toEqual([]));
  screen.getByRole("button", { name: "Remove password" }).focus();
  await browserUser.keyboard("{Enter}");
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(screen.queryByText(saveSuccessful)).toBeNull();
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
  expect(document.activeElement).toBe(screen.getByLabelText("Authenticator code"));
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

// jsdom draws nothing: the width itself is checked in a browser.
test("a passkey's rename field can shrink with its row", async () => {
  const browserUser = userEvent.setup();
  installFetch();
  renderSecurity();
  await browserUser.click(await screen.findByRole("button", { name: "Rename Desk key" }));

  const form = screen.getByLabelText("New name for Desk key").closest("form")!;
  const place = [...form.firstElementChild!.classList];
  expect(place).toContain("min-w-0");
  expect(place.filter((name) => /^min-w-(?!0$)/.test(name))).toEqual([]);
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
  const code = screen.getByLabelText<HTMLInputElement>("Authenticator code");
  expect(code.getAttribute("aria-invalid")).toBe("true");
  expect(code.getAttribute("aria-describedby")).toBe(screen.getByRole("alert").id);
  expect(code.value).toBe("123456");
  expect(
    calls.filter(({ path }) => path === "/api/auth/totp/finish"),
  ).toHaveLength(1);
  expect(screen.getByText("VERIFY-SYNTHETIC-SECRET")).not.toBeNull();

  await browserUser.type(code, "7");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(code.getAttribute("aria-invalid")).toBeNull();
  expect(code.value).toBe("1234567");
  // Nor does it come back once the field is gone.
  await browserUser.click(screen.getByRole("button", { name: "Close enrollment" }));
  expect(screen.queryByRole("alert")).toBeNull();
});

test("typing another new password takes the last one's message away", async () => {
  const browserUser = userEvent.setup();
  installFetch((request) =>
    request.path === "/api/auth/password"
      ? Response.json({ error: { code: "too_short", message: "ignored" } }, { status: 422 })
      : undefined,
  );
  renderSecurity();
  await browserUser.type(
    await screen.findByLabelText("Current password for this change"),
    "a-made-up-current-password",
  );
  const password = screen.getByLabelText<HTMLInputElement>("New password");
  await browserUser.type(password, "made-up{Enter}");
  await confirmCurrent(browserUser);
  await screen.findByText("Use at least 12 characters.");

  await browserUser.type(password, "2");

  expect(screen.queryByRole("alert")).toBeNull();
  expect(password.getAttribute("aria-invalid")).toBeNull();
  expect(password.value).toBe("made-up2");
});

test.each([
  ["too_short", "Use at least 12 characters.", true],
  ["too_long", "Use no more than 1024 characters.", true],
  ["too_common", "Choose a less common password.", true],
  ["password_wrong", null, false],
])("a refused password change (%s) marks the new password only when it's about it", async (code, message, marked) => {
  const browserUser = userEvent.setup();
  installFetch((request) => {
    if (request.path === "/api/auth/password") {
      return Response.json({ error: { code, message: "ignored" } }, { status: 422 });
    }
    if (request.path === "/api/auth/sessions/session-phone") return refused("busy_try_again");
    return undefined;
  });
  renderSecurity();
  await browserUser.type(
    await screen.findByLabelText("Current password for this change"),
    "a-made-up-current-password",
  );
  const password = screen.getByLabelText<HTMLInputElement>("New password");
  await browserUser.type(password, "made-up{Enter}");
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password{Enter}",
  );

  const alert = await screen.findByRole("alert");
  if (message) expect(alert.textContent).toBe(message);
  expect(password.getAttribute("aria-invalid")).toBe(marked ? "true" : null);
  expect(password.getAttribute("aria-describedby")).toBe(marked ? alert.id : null);
  expect(password.value).toBe("made-up");

  // Another change's failure isn't about the password.
  const signOut = await screen.findByRole("button", { name: /^Sign out Phone/ });
  await waitFor(() => expect(signOut.getAttribute("aria-disabled")).toBe("false"));
  await browserUser.click(signOut);
  expect(await screen.findByText("Duckets is busy. Try again later.")).not.toBeNull();
  expect(password.getAttribute("aria-invalid")).toBeNull();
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
      "You're the only Duckets Admin. If you lose your way in, you can only reset it on the computer that runs Duckets, with the command duckets reset-admin.",
    ),
  ).not.toBeNull();

  failed = true;
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["admin", "users"] });
  });

  await waitFor(() =>
    expect(
      screen.queryByText(
        "You're the only Duckets Admin. If you lose your way in, you can only reset it on the computer that runs Duckets, with the command duckets reset-admin.",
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

function writes(calls: Call[]) {
  return calls.filter(({ path, method }) => method !== "GET" && path !== "/api/auth/confirm");
}

function button(name: string | RegExp) {
  return screen.getByRole<HTMLButtonElement>("button", { name });
}

function totpStarted() {
  return Response.json({ secret: "MADE-UP-SECRET", otpauth_uri: "otpauth://totp/made-up" });
}

function passkeyOptions() {
  return Response.json({
    challenge_id: "add-challenge",
    challenge: "AQID",
    rp: { id: "duckets.test", name: "Duckets" },
    user: { id: "BAUG", name: user.email, displayName: user.display_name },
    pubKeyCredParams: [{ type: "public-key", alg: -7 }],
  });
}

async function fillPasswords(browserUser: BrowserUser) {
  await browserUser.type(
    screen.getByLabelText("Current password for this change"),
    "a-made-up-current-password",
  );
  await browserUser.type(screen.getByLabelText("New password"), "a-made-up-new-password");
}

async function click(browserUser: BrowserUser, target: HTMLElement) {
  await browserUser.click(target);
  return target;
}

async function enterIn(browserUser: BrowserUser, field: HTMLElement) {
  await browserUser.type(field, "{Enter}");
  return field;
}

// Every click or Enter that asks "Confirm it's you". Each returns where the cursor should come back to.
type Asking = {
  asked: string;
  needed: string;
  totpOn?: boolean;
  ask: (browserUser: BrowserUser) => Promise<HTMLElement>;
};

async function enrollment(browserUser: BrowserUser) {
  await browserUser.click(button("Turn on authenticator code"));
  await confirmCurrent(browserUser);
  const code = await screen.findByLabelText("Authenticator code");
  await browserUser.type(code, "123456");
  return code;
}

async function newPasskeyForm(browserUser: BrowserUser) {
  await browserUser.click(button("Add passkey"));
  const name = screen.getByLabelText("Passkey name");
  await browserUser.type(name, "Laptop key");
  return name;
}

const askings: Asking[] = [
  {
    asked: "Change password",
    needed: "change your password",
    ask: async (browserUser) => {
      await fillPasswords(browserUser);
      return click(browserUser, button("Change password"));
    },
  },
  {
    asked: "Enter in New password",
    needed: "change your password",
    ask: async (browserUser) => {
      await fillPasswords(browserUser);
      return enterIn(browserUser, screen.getByLabelText("New password"));
    },
  },
  {
    asked: "Enter in Current password",
    needed: "change your password",
    ask: async (browserUser) => {
      await fillPasswords(browserUser);
      return enterIn(browserUser, screen.getByLabelText("Current password for this change"));
    },
  },
  {
    asked: "Remove password",
    needed: "remove your password",
    ask: (browserUser) => click(browserUser, button("Remove password")),
  },
  {
    asked: "Turn on authenticator code",
    needed: "turn on authenticator codes",
    ask: (browserUser) => click(browserUser, button("Turn on authenticator code")),
  },
  {
    asked: "Verify code",
    needed: "turn on authenticator codes",
    ask: async (browserUser) => {
      await enrollment(browserUser);
      return click(browserUser, button("Verify code"));
    },
  },
  {
    asked: "Enter in Authenticator code",
    needed: "turn on authenticator codes",
    ask: async (browserUser) => enterIn(browserUser, await enrollment(browserUser)),
  },
  {
    asked: "Turn off authenticator code",
    needed: "turn off authenticator codes",
    totpOn: true,
    ask: (browserUser) => click(browserUser, button("Turn off authenticator code")),
  },
  {
    asked: "Save passkey",
    needed: "add a passkey",
    ask: async (browserUser) => {
      await newPasskeyForm(browserUser);
      return click(browserUser, button("Save passkey"));
    },
  },
  {
    asked: "Enter in Passkey name",
    needed: "add a passkey",
    ask: async (browserUser) => enterIn(browserUser, await newPasskeyForm(browserUser)),
  },
  {
    asked: "Remove Desk key",
    needed: 'remove the passkey "Desk key"',
    ask: (browserUser) => click(browserUser, button("Remove Desk key")),
  },
];

// Asks, then leaves "Confirm it's you" without confirming.
async function askAndCancel({ totpOn = false, ask }: Asking, way: string) {
  stubPasskeyCreation();
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me") return Response.json({ ...user, totp_on: totpOn });
    if (request.path === "/api/auth/totp/start") return totpStarted();
    return undefined;
  });
  renderSecurity();
  await screen.findByText("Desk key");
  await screen.findByText("Phone");

  const back = await ask(browserUser);
  const sent = writes(calls).length;
  const confirmation = await screen.findByRole("dialog", { name: "Confirm it's you" });
  const line = within(confirmation)
    .getByText(/^This is needed to/)
    .textContent?.replace(/[\u2068\u2069]/g, ""); // the invisible marks around each name
  if (way === "Escape") await browserUser.keyboard("{Escape}");
  else await browserUser.click(within(confirmation).getByRole("button", { name: "Cancel" }));
  await settle();

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(writes(calls)).toHaveLength(sent);
  return { back, line };
}

test.each(askings)("the confirmation says what it's for ($asked)", async (asking) => {
  const { line } = await askAndCancel(asking, "Cancel");

  expect(line).toBe(`This is needed to ${asking.needed}.`);
});

test("the confirmation says when it sets a first password", async () => {
  const browserUser = userEvent.setup();
  installFetch((request) =>
    request.path === "/api/auth/me"
      ? Response.json({ ...user, has_password: false })
      : undefined,
  );
  renderSecurity();
  await browserUser.type(await screen.findByLabelText("New password"), "a-made-up-new-password");
  await browserUser.click(button("Set password"));

  await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(screen.getByText(/^This is needed to/).textContent).toBe(
    "This is needed to set a password.",
  );
});

test.each(
  askings.flatMap((asking) => ["Cancel", "Escape"].map((way) => ({ ...asking, way }))),
)(
  "cancelling the confirmation returns the cursor to the button that asked ($asked, $way)",
  async (asking) => {
    const { back } = await askAndCancel(asking, asking.way);

    expect(document.activeElement).toBe(back);
  },
);

test.each(askings)("cancelling the confirmation shows no error ($asked)", async (asking) => {
  await askAndCancel(asking, "Cancel");

  expect(screen.queryByRole("alert")).toBeNull();
});

test.each([
  { name: "NotAllowedError", message: "No passkey was added." },
  { name: "InvalidStateError", message: "Something went wrong. Try again." },
])(
  "a passkey prompt that's cancelled or refused says no passkey was added ($name)",
  async ({ name, message }) => {
    stubPasskeyCreation();
    const sent = await addLaptopKey(
      () => new Response(null, { status: 204 }),
      async (browserUser) => {
        vi.mocked(navigator.credentials.create).mockRejectedValue(
          new DOMException("refused", name),
        );
        await confirmCurrent(browserUser);
      },
    );

    expect((await screen.findByRole("alert")).textContent).toBe(message);
    await settle();
    expect(sent("POST")).toBe(0);
    expect(screen.getByLabelText<HTMLInputElement>("Passkey name").value).toBe("Laptop key");
    expect(document.activeElement).toBe(button("Save passkey"));
  },
);

test("a second click while busy sends nothing (the page's buttons)", async () => {
  stubPasskeyCreation();
  const browserUser = userEvent.setup();
  const calls = installFetch((request) =>
    request.method === "DELETE" ? new Promise<Response>(() => undefined) : undefined,
  );
  renderSecurity();
  await screen.findByText("Desk key");
  const phone = await screen.findByRole<HTMLButtonElement>("button", {
    name: /^Sign out Phone, started /,
  });
  await fillPasswords(browserUser);
  const others = [
    "Change password",
    "Remove password",
    "Turn on authenticator code",
    "Rename Desk key",
    "Remove Desk key",
    "Add passkey",
  ].map((name) => button(name));

  await browserUser.click(phone);
  expect(document.activeElement).toBe(phone);
  for (const busy of [phone, ...others]) {
    expect(busy.getAttribute("aria-disabled")).toBe("true");
    await browserUser.click(busy);
  }
  await settle();

  expect(writes(calls)).toHaveLength(1);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByLabelText("New name for Desk key")).toBeNull();
  expect(screen.queryByLabelText("Passkey name")).toBeNull();
});

test("a second click while busy sends nothing (the open forms' buttons)", async () => {
  stubPasskeyCreation();
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/totp/start") return totpStarted();
    if (request.method === "DELETE") return new Promise<Response>(() => undefined);
    return undefined;
  });
  renderSecurity();
  await screen.findByText("Desk key");
  await screen.findByText("Phone");
  await enrollment(browserUser);
  await browserUser.click(button("Rename Desk key"));
  await newPasskeyForm(browserUser);
  await endPhone(browserUser);
  const sent = writes(calls).length;

  for (const name of ["Verify code", "Save name", "Save passkey"]) {
    expect(button(name).getAttribute("aria-disabled")).toBe("true");
    await browserUser.click(button(name));
  }
  for (const label of ["Authenticator code", "New name for Desk key", "Passkey name"]) {
    await browserUser.type(screen.getByLabelText(label), "{Enter}");
  }
  await settle();

  expect(writes(calls)).toHaveLength(sent);
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("a second click while busy sends nothing (turning codes off)", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me") return Response.json({ ...user, totp_on: true });
    if (request.method === "DELETE") return new Promise<Response>(() => undefined);
    return undefined;
  });
  renderSecurity();
  const turnOff = await screen.findByRole<HTMLButtonElement>("button", {
    name: "Turn off authenticator code",
  });
  await browserUser.click(turnOff);
  await confirmCurrent(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(document.activeElement).toBe(turnOff);
  expect(turnOff.getAttribute("aria-disabled")).toBe("true");

  await browserUser.click(turnOff);
  await settle();

  expect(writes(calls)).toHaveLength(1);
  expect(screen.queryByRole("dialog")).toBeNull();
});

test.each([
  {
    form: "password",
    write: "POST /api/auth/password",
    labels: ["New password", "Current password for this change"],
    send: async (browserUser: BrowserUser) => {
      await fillPasswords(browserUser);
      await enterIn(browserUser, screen.getByLabelText("New password"));
      await confirmCurrent(browserUser);
    },
  },
  {
    form: "authenticator code",
    write: "POST /api/auth/totp/finish",
    labels: ["Authenticator code"],
    send: async (browserUser: BrowserUser) => {
      await enterIn(browserUser, await enrollment(browserUser));
      await confirmCurrent(browserUser);
    },
  },
  {
    form: "passkey rename",
    write: "PATCH /api/auth/passkeys/key-1",
    labels: ["New name for Desk key"],
    send: async (browserUser: BrowserUser) => {
      await browserUser.click(button("Rename Desk key"));
      await enterIn(browserUser, screen.getByLabelText("New name for Desk key"));
    },
  },
  {
    form: "new passkey",
    write: "POST /api/auth/passkeys",
    labels: ["Passkey name"],
    send: async (browserUser: BrowserUser) => {
      await enterIn(browserUser, await newPasskeyForm(browserUser));
      await confirmCurrent(browserUser);
    },
  },
])(
  "a form's fields keep the cursor and can't be changed while it's sent ($form)",
  async ({ write, labels, send }) => {
    stubPasskeyCreation();
    const browserUser = userEvent.setup();
    const calls = installFetch((request) => {
      if (request.path === "/api/auth/totp/start") return totpStarted();
      if (request.path === "/api/auth/passkeys/options") return passkeyOptions();
      return `${request.method} ${request.path}` === write
        ? new Promise<Response>(() => undefined)
        : undefined;
    });
    const writeCalls = () =>
      calls.filter(({ path, method }) => `${method} ${path}` === write);
    renderSecurity();
    await screen.findByText("Desk key");

    await send(browserUser);
    await waitFor(() => expect(writeCalls()).toHaveLength(1));
    expect(document.activeElement).toBe(screen.getByLabelText(labels[0]));

    for (const label of labels) {
      const field = screen.getByLabelText<HTMLInputElement>(label);
      const typed = field.value;
      expect(field.readOnly).toBe(true);
      await browserUser.type(field, "x{Enter}");
      expect(field.value).toBe(typed);
    }
    await settle();

    expect(writeCalls()).toHaveLength(1);
    expect(screen.queryByRole("dialog")).toBeNull();
  },
);

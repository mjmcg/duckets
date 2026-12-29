import { focusManager, onlineManager, QueryClient } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../../App";
import { pageNavigation } from "../../api/client";

type Call = {
  path: string;
  method: string;
  body: Record<string, unknown> | undefined;
};
type BrowserUser = ReturnType<typeof userEvent.setup>;

const user = {
  id: "user-1",
  email: "alex@example.test",
  display_name: "Alex",
  is_admin: true,
  has_password: true,
  totp_on: false,
};

const deskKey = {
  id: "key-1",
  name: "Desk key",
  created_at: "2026-12-19T12:00:00+00:00",
  last_used_at: "2026-12-21T12:00:00+00:00" as string | null,
};

const phone = {
  id: "session-phone",
  kind: "browser",
  device: "Phone",
  started_at: "2026-12-20T12:00:00+00:00",
  last_used_at: "2026-12-21T10:00:00+00:00",
  confirmed_at: null,
  current: false,
};

const thisMac = {
  ...phone,
  id: "session-current",
  device: "This Mac",
  started_at: "2026-12-21T12:00:00+00:00",
  last_used_at: "2026-12-21T17:00:00+00:00",
  current: true,
};

const loneAdmin =
  "You're the only Admin. If you lose your way in, you can only reset it on the computer that runs Duckets, with the command duckets reset-admin.";
const listOutOfDate = "Duckets couldn't refresh this list. It may be out of date.";
const listUnavailable = "This household can't be opened. Try again later.";
const busyServer = "Duckets is busy. Try again later.";
const wentWrong = "Something went wrong. Try again.";
const noAnswer =
  "Duckets didn't get an answer, so this may have been done. Check what's shown here before you try again.";
const SECRET = "MADE-UP-SECRET";

const noContent = () => new Response(null, { status: 204 });
const refusal = (status: number, code: string) =>
  Response.json({ error: { code, message: "ignored" } }, { status });
const totpStarted = () =>
  Response.json({ secret: SECRET, otpauth_uri: `otpauth://totp/made-up?secret=${SECRET}` });
const passkeyOptions = () =>
  Response.json({
    challenge_id: "add-challenge",
    challenge: "AQID",
    rp: { id: "duckets.test", name: "Duckets" },
    user: { id: "BAUG", name: user.email, displayName: user.display_name },
    pubKeyCredParams: [{ type: "public-key", alg: -7 }],
  });

function readCall(input: RequestInfo | URL, init?: RequestInit): Call {
  return {
    path: String(input),
    method: init?.method ?? "GET",
    body: init?.body
      ? (JSON.parse(String(init.body)) as Record<string, unknown>)
      : undefined,
  };
}

// It asks who they are as Duckets does, until "Confirm it's you" is answered. A test sets `confirmed`
// where they've just signed in, and `runsOutAt` to the request that finds the half hour over. What it
// refused is in `refused`, not in the calls.
const server = {
  confirmed: false,
  runsOutAt: null as string | null,
  hasPassword: true,
  refused: [] as Call[],
};
const named = ({ method, path }: Call) => `${method} ${path}`;

const alwaysAsked = [
  "DELETE /api/auth/password",
  "POST /api/auth/passkeys/options",
  "POST /api/auth/passkeys",
  "DELETE /api/auth/passkeys/",
  "POST /api/auth/totp/start",
  "POST /api/auth/totp/finish",
  "DELETE /api/auth/totp",
];

function asksFirst(request: Call): boolean {
  const write = named(request);
  if (write === server.runsOutAt) {
    server.confirmed = false;
    server.runsOutAt = null;
  }
  if (server.confirmed) return false;
  if (write === "POST /api/auth/password") return !server.hasPassword;
  return alwaysAsked.some((each) => (each.endsWith("/") ? write.startsWith(each) : write === each));
}

function installFetch(handle?: (call: Call) => Response | Promise<Response> | undefined) {
  const calls: Call[] = [];
  let sessions = [thisMac, phone];
  Object.assign(server, { confirmed: false, runsOutAt: null, hasPassword: true, refused: [] });
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = readCall(input, init);
    if (asksFirst(request)) {
      server.refused.push(request);
      return refusal(403, "confirm_required");
    }
    calls.push(request);
    const answer = await respond(request);
    if (request.path === "/api/auth/confirm") server.confirmed ||= answer.ok;
    if (request.path === "/api/auth/me" && answer.ok) {
      server.hasPassword = ((await answer.clone().json()) as typeof user).has_password;
    }
    return answer;
  });
  async function respond(request: Call): Promise<Response> {
    const handled = handle?.(request);
    if (handled !== undefined) return await handled;
    switch (`${request.method} ${request.path}`) {
      case "GET /api/auth/state":
        return Response.json({ setup_needed: false, signed_in: true });
      case "GET /api/auth/me":
        return Response.json(user);
      case "GET /api/households":
        return Response.json({ households: [{ id: "maple", name: "Maple Street", role: "admin" }] });
      case "GET /api/auth/passkeys":
        return Response.json({ passkeys: [deskKey] });
      case "GET /api/auth/sessions":
        return Response.json({ sessions });
      case "GET /api/admin/users":
        return Response.json({ users: [{ ...user, households: [] }] });
      case "POST /api/auth/confirm":
        return noContent();
      case "DELETE /api/auth/sessions/session-phone":
        sessions = [thisMac];
        return noContent();
      default:
        throw new Error(`Unexpected fetch: ${request.method} ${request.path}`);
    }
  }
  vi.stubGlobal("fetch", fetch);
  return calls;
}

function mountSecurity(retry: false | number = false, address = "/me/security") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry, retryDelay: 0 } },
  });
  window.history.replaceState({}, "", address);
  const view = render(<App queryClient={queryClient} />);
  return { queryClient, view };
}

const renderSecurity = () => mountSecurity().queryClient;

function stubPasskeyCreation() {
  const create = vi.fn(
    async (_options?: CredentialCreationOptions): Promise<Credential> =>
      ({
        id: "created-passkey",
        rawId: Uint8Array.from([1]).buffer,
        type: "public-key",
        response: {
          clientDataJSON: Uint8Array.from([2]).buffer,
          attestationObject: Uint8Array.from([3]).buffer,
        },
        getClientExtensionResults: () => ({}),
      }) as unknown as Credential,
  );
  vi.stubGlobal("PublicKeyCredential", class {});
  vi.stubGlobal("navigator", { credentials: { create } });
  return create;
}

beforeEach(() => {
  localStorage.clear();
  vi.stubEnv("TZ", "America/New_York");
});

afterEach(() => {
  onlineManager.setOnline(true);
  focusManager.setFocused(undefined);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  localStorage.clear();
  sessionStorage.clear();
});

// Long enough for anything that's going to be drawn to be drawn.
const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 10)));

const main = () => within(screen.getByRole("main"));
const button = (name: string | RegExp) => screen.getByRole<HTMLButtonElement>("button", { name });
const card = (name: string) => screen.getByRole("region", { name });
const box = (name: string) => screen.queryByRole("dialog", { name });
const inBox = (name: string) => within(screen.getByRole("dialog", { name }));
const field = (window: string, label: string) =>
  inBox(window).getByLabelText<HTMLInputElement>(label);
const signOutPhone = /^Sign out Phone, signed in /;
const editDeskKey = "Edit Desk key, added Dec 19, 2026, 7:00 AM";
const isOff = (target: HTMLButtonElement) =>
  target.disabled || target.getAttribute("aria-disabled") === "true";

const loginButtons = ["Change password", "Turn on authenticator codes", "Add a passkey", editDeskKey];

// The buttons of the open tab, by name: the ones that are off, and the ones that aren't.
function tabButtons() {
  const buttons = within(screen.getByRole("tabpanel")).getAllByRole<HTMLButtonElement>("button");
  const names = (off: boolean) =>
    buttons
      .filter((each) => isOff(each) === off)
      .map((each) =>
        (each.getAttribute("aria-label") ?? each.textContent!).replace(/, signed in .*/, ""),
      );
  return { off: names(true), on: names(false) };
}

async function goTo(browserUser: BrowserUser, tab: "Login" | "Active sessions") {
  await browserUser.click(screen.getByRole("tab", { name: tab }));
}

async function ready() {
  await screen.findByText("Desk key");
}

async function confirmCurrent(browserUser: BrowserUser) {
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    field("Confirm it's you", "Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(inBox("Confirm it's you").getByRole("button", { name: "Confirm" }));
}

// The three questions of the page that take a way in away, and the button that answers each.
const passwordQuestion = ["Remove your password?", "Remove"] as const;
const deskKeyQuestion = ['Remove the passkey "Desk key"?', "Remove"] as const;
const codesQuestion = ["Turn off authenticator codes?", "Turn off"] as const;

async function answerQuestion(browserUser: BrowserUser, [title, answer]: readonly [string, string]) {
  await browserUser.click(inBox(title).getByRole("button", { name: answer }));
}

async function typePasswords(browserUser: BrowserUser) {
  await browserUser.click(button("Change password"));
  await browserUser.type(
    field("Change password", "Current password"),
    "a-made-up-current-password",
  );
  await browserUser.type(field("Change password", "New password"), "a-made-up-new-password");
  return field("Change password", "New password");
}

async function changePassword(browserUser: BrowserUser) {
  await typePasswords(browserUser);
  await browserUser.click(inBox("Change password").getByRole("button", { name: "Save" }));
}

async function removePassword(browserUser: BrowserUser) {
  await browserUser.click(button("Change password"));
  await browserUser.click(button("Remove password"));
  await answerQuestion(browserUser, passwordQuestion);
  await confirmCurrent(browserUser);
}

async function turnCodesOff(browserUser: BrowserUser) {
  await browserUser.click(button("Turn off authenticator codes"));
  await answerQuestion(browserUser, codesQuestion);
  await confirmCurrent(browserUser);
}

const codesWindow = "Turn on authenticator codes";

async function startCodes(browserUser: BrowserUser) {
  await browserUser.click(button("Turn on authenticator codes"));
  if (!server.confirmed) await confirmCurrent(browserUser);
  await screen.findByRole("dialog", { name: codesWindow });
  return field(codesWindow, "Authenticator code");
}

async function verifyCode(browserUser: BrowserUser) {
  await browserUser.type(await startCodes(browserUser), "123456");
  await browserUser.click(button("Verify code"));
}

async function namePasskey(browserUser: BrowserUser, name = "Laptop key") {
  await browserUser.click(button("Add a passkey"));
  const typed = field("Add a passkey", "Name");
  await browserUser.type(typed, name);
  return typed;
}

async function addPasskey(browserUser: BrowserUser) {
  await namePasskey(browserUser);
  await browserUser.click(button("Add passkey"));
  await confirmCurrent(browserUser);
}

async function renameDeskKey(browserUser: BrowserUser) {
  await browserUser.click(button(editDeskKey));
  await browserUser.type(field("Edit passkey", "Name"), " two");
  await browserUser.click(button("Save"));
}

async function removeDeskKey(browserUser: BrowserUser) {
  await browserUser.click(button(editDeskKey));
  await browserUser.click(button("Remove"));
  await answerQuestion(browserUser, deskKeyQuestion);
  await confirmCurrent(browserUser);
}

async function endPhone(browserUser: BrowserUser) {
  await goTo(browserUser, "Active sessions");
  await browserUser.click(await screen.findByRole("button", { name: signOutPhone }));
  await browserUser.click(inBox("Sign out Phone?").getByRole("button", { name: "Sign out" }));
}

// Everything the browser could keep: both of TanStack's caches, its storage and the address.
function kept(queryClient: QueryClient) {
  return JSON.stringify([
    queryClient.getQueryCache().getAll().map(({ queryKey, state }) => [queryKey, state]),
    queryClient.getMutationCache().getAll().map(({ options, state }) => [options, state]),
    { ...localStorage },
    { ...sessionStorage },
    window.location.href,
    window.history.state,
  ]);
}

const writes = (calls: Call[]) =>
  calls.filter(({ path, method }) => method !== "GET" && path !== "/api/auth/confirm");
const asksFor = (calls: Call[], method: string, path: string) =>
  calls.filter((call) => call.method === method && call.path === path);

test("Security has two tabs: how they sign in, and where", async () => {
  installFetch();
  renderSecurity();
  const browserUser = userEvent.setup();

  expect(await screen.findByRole("heading", { level: 2, name: "Security" })).not.toBeNull();
  expect(screen.getByRole("tablist", { name: "Security" })).not.toBeNull();
  expect(screen.getByRole("tab", { selected: true }).textContent).toBe("Login");
  expect(
    within(card("Password")).getByText("With only a password, anyone who learns it can get in."),
  ).not.toBeNull();
  await ready();
  expect(
    screen.getByText("Added Dec 19, 2026, 7:00 AM · Last used Dec 21, 2026, 7:00 AM"),
  ).not.toBeNull();
  expect(await screen.findByText(loneAdmin)).not.toBeNull();
  expect(screen.queryByText("Phone")).toBeNull();

  await goTo(browserUser, "Active sessions");

  expect(screen.queryByText("Desk key")).toBeNull();
  const [mac, other] = within(card("Active sessions")).getAllByRole("listitem");
  expect(within(mac).getByText("This Mac")).not.toBeNull();
  expect(within(mac).getByText("This device")).not.toBeNull();
  expect(within(mac).queryByRole("button")).toBeNull();
  expect(within(other).getByText("Phone")).not.toBeNull();
  expect(within(other).queryByText("This device")).toBeNull();
  expect(screen.getByText(loneAdmin)).not.toBeNull();
});

test.each([
  ["/me/security", "/admin/users"],
  ["/h/maple/settings/security", "/h/maple/settings/people?tab=server"],
])("at %s the lone Admin's link leads to %s, on both tabs", async (address, destination) => {
  installFetch();
  mountSecurity(false, address);
  const browserUser = userEvent.setup();

  for (const tab of ["Login", "Active sessions"] as const) {
    await screen.findByText(loneAdmin);
    await goTo(browserUser, tab);
    expect(screen.getByRole("link", { name: "Add a second Admin." }).getAttribute("href")).toBe(
      destination,
    );
  }
});

test("a link to the page while it's open on the other tab goes to Login", async () => {
  installFetch();
  mountSecurity(false, "/h/maple/settings/security");
  const browserUser = userEvent.setup();
  await ready();

  for (const _time of [1, 2]) {
    await goTo(browserUser, "Active sessions");
    expect(screen.queryByText("Desk key")).toBeNull();
    await browserUser.click(main().getByRole("link", { name: "Security" }));
    expect(screen.getByText("Desk key")).not.toBeNull();
  }
});

test("a non-Admin never loads the lone-Admin account list", async () => {
  const calls = installFetch((request) =>
    request.path === "/api/auth/me" ? Response.json({ ...user, is_admin: false }) : undefined,
  );
  renderSecurity();

  await ready();
  expect(asksFor(calls, "GET", "/api/admin/users")).toHaveLength(0);
  expect(screen.queryByText(/^You're the only Admin\./)).toBeNull();
});

test("a refused directory read on Security reloads", async () => {
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  const calls = installFetch((request) =>
    request.path === "/api/admin/users" ? refusal(403, "not_allowed") : undefined,
  );
  renderSecurity();

  await waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
  expect(asksFor(calls, "GET", "/api/admin/users")).toHaveLength(1);
});

test("after demotion the lone-Admin line and shared cache are gone", async () => {
  let isAdmin = true;
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  installFetch((request) =>
    request.path === "/api/auth/me" ? Response.json({ ...user, is_admin: isAdmin }) : undefined,
  );
  const queryClient = renderSecurity();
  expect(await screen.findByText(loneAdmin)).not.toBeNull();

  isAdmin = false;
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] });
  });

  await waitFor(() => expect(screen.queryByText(loneAdmin)).toBeNull());
  expect(queryClient.getQueryData(["admin", "users"])).toBeUndefined();
  expect(load).toHaveBeenCalledExactlyOnceWith("/me/security");
});

test("a failed Admin-list recheck hides stale lone-Admin guidance", async () => {
  let failed = false;
  installFetch((request) =>
    request.path === "/api/admin/users" && failed ? refusal(500, "server_error") : undefined,
  );
  const queryClient = renderSecurity();
  expect(await screen.findByText(loneAdmin)).not.toBeNull();

  failed = true;
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["admin", "users"] });
  });

  await waitFor(() => expect(screen.queryByText(loneAdmin)).toBeNull());
});

test("signs out another session after asking, and refreshes the list once", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch();
  renderSecurity();
  await ready();
  await goTo(browserUser, "Active sessions");

  await browserUser.click(button(signOutPhone));
  const question = inBox("Sign out Phone?");
  expect(question.getByText(/That device has to sign in again to use Duckets\./)).not.toBeNull();
  await browserUser.click(question.getByRole("button", { name: "Cancel" }));
  expect(document.activeElement).toBe(button(signOutPhone));
  expect(writes(calls)).toHaveLength(0);

  await endPhone(browserUser);

  await waitFor(() => expect(screen.queryByText("Phone")).toBeNull());
  expect(screen.getByText("Signed out Phone.")).not.toBeNull();
  expect(asksFor(calls, "DELETE", "/api/auth/sessions/session-phone")).toHaveLength(1);
  expect(asksFor(calls, "GET", "/api/auth/sessions")).toHaveLength(2);
  expect(box("Confirm it's you")).toBeNull();
});

test("two sessions on the same device can be told apart", async () => {
  const browserUser = userEvent.setup();
  const session = (id: string, device: string, startedAt: string) => ({
    ...phone,
    id,
    device,
    started_at: startedAt,
    last_used_at: "2026-12-22T14:02:00+00:00",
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
    return request.method === "DELETE" ? noContent() : undefined;
  });
  renderSecurity();
  await ready();
  await goTo(browserUser, "Active sessions");

  const second = button("Sign out Phone, signed in Dec 22, 2026, 7:38 AM");
  expect(button("Sign out Phone, signed in Dec 20, 2026, 7:00 AM")).not.toBe(second);
  // Every row shows its times, the current one included.
  expect(
    screen.getByText("Signed in Dec 21, 2026, 7:00 AM · Last used Dec 22, 2026, 9:02 AM"),
  ).not.toBeNull();

  await browserUser.click(second);
  const question = inBox("Sign out Phone?");
  expect(question.getByText(/^It signed in Dec 22, 2026, 7:38 AM\./)).not.toBeNull();
  await browserUser.click(question.getByRole("button", { name: "Sign out" }));

  await waitFor(() =>
    expect(writes(calls).map(({ path }) => path)).toEqual(["/api/auth/sessions/session-second"]),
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
  installFetch((request) => {
    if (request.path === "/api/auth/sessions") {
      sessionReads += 1;
      if (sessionReads === 2) return backgroundRead;
      return Response.json({ sessions: sessionReads === 1 ? [phone] : [] });
    }
    return request.method === "DELETE" ? deleteWrite : undefined;
  });
  const queryClient = renderSecurity();
  await ready();
  await endPhone(browserUser);

  const resetRead = queryClient.resetQueries({
    queryKey: ["security", "sessions"],
    exact: true,
  });
  await waitFor(() => expect(sessionReads).toBe(2));
  resolveDelete(noContent());

  try {
    await waitFor(() => expect(sessionReads).toBe(3));
    expect(screen.queryByText("Phone")).toBeNull();
  } finally {
    resolveBackground(Response.json({ sessions: [phone] }));
    await resetRead;
  }
});

test("changes the password once, with no confirmation: its form asks for the current one", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) =>
    request.path === "/api/auth/password" ? noContent() : undefined,
  );
  renderSecurity();
  await ready();

  await typePasswords(browserUser);
  await browserUser.click(button("Save"));

  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(box("Confirm it's you")).toBeNull();
  expect(asksFor(calls, "POST", "/api/auth/password")[0].body).toEqual({
    current: "a-made-up-current-password",
    new: "a-made-up-new-password",
  });
  await waitFor(() => expect(asksFor(calls, "GET", "/api/auth/sessions")).toHaveLength(2));
  expect(box("Change password")).toBeNull();
});

// Every change on the page, the write it sends and what's said once it's made. `stays` is the
// window that's still open if it fails; without one the card says so. Both lists are read again
// after those with `both`.
type SecurityChange = {
  change: string;
  write: string;
  said: string;
  make: (browserUser: BrowserUser) => Promise<void>;
  tab?: "Active sessions";
  totpOn?: boolean;
  stays?: string;
  at?: string;
  both?: true;
};

const securityChanges: SecurityChange[] = [
  {
    change: "changing the password",
    write: "POST /api/auth/password",
    said: "Password changed.",
    stays: "Change password",
    make: changePassword,
  },
  {
    change: "removing the password",
    write: "DELETE /api/auth/password",
    said: "Password removed.",
    stays: "Change password",
    both: true,
    make: removePassword,
  },
  {
    change: "turning authenticator codes on",
    write: "POST /api/auth/totp/finish",
    said: "Authenticator codes are on.",
    at: "Password",
    make: async (browserUser) => {
      const code = await startCodes(browserUser);
      // Starting isn't a change yet.
      expect(screen.queryByText("Authenticator codes are on.")).toBeNull();
      await browserUser.type(code, "123456{Enter}");
    },
  },
  {
    change: "turning authenticator codes off",
    write: "DELETE /api/auth/totp",
    said: "Authenticator codes are off.",
    totpOn: true,
    at: "Password",
    make: turnCodesOff,
  },
  {
    change: "adding a passkey",
    write: "POST /api/auth/passkeys",
    said: "Added Laptop key.",
    stays: "Add a passkey",
    make: addPasskey,
  },
  {
    change: "renaming a passkey",
    write: "PATCH /api/auth/passkeys/key-1",
    said: "Name saved.",
    stays: "Edit passkey",
    make: renameDeskKey,
  },
  {
    change: "removing a passkey",
    write: "DELETE /api/auth/passkeys/key-1",
    said: "Removed Desk key.",
    stays: "Edit passkey",
    both: true,
    make: removeDeskKey,
  },
  {
    change: "ending a session",
    write: "DELETE /api/auth/sessions/session-phone",
    said: "Signed out Phone.",
    tab: "Active sessions",
    at: "Active sessions",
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
  at,
  both,
  make,
  readable,
  said,
  saved,
  stays,
  tab,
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
  const calls = installFetch((request) => {
    if (`${request.method} ${request.path}` === write) {
      sent = true;
      return saved ? noContent() : refusal(503, "household_busy");
    }
    if (request.path === "/api/auth/me") return Response.json({ ...user, totp_on: totpOn });
    if (request.path === "/api/auth/totp/start") return totpStarted();
    if (request.path === "/api/auth/passkeys/options") return passkeyOptions();
    return undefined;
  });
  // Every read after the change waits, then succeeds or fails.
  const answer = globalThis.fetch;
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    if (sent && readCall(input, init).method === "GET") {
      readsHeld += 1;
      await readsReleased;
      if (!readable) return refusal(503, "household_unavailable");
    }
    return answer(input, init);
  });
  renderSecurity();
  await ready();
  const regions = screen.getAllByRole("status");
  const startsAChange =
    tab === "Active sessions"
      ? ["Sign out Phone"]
      : loginButtons.map((name) => (totpOn ? name.replace("Turn on", "Turn off") : name));

  await make(browserUser);

  await waitFor(() => expect(readsHeld).toBeGreaterThan(0));
  await settle();
  const failureShown = () =>
    (stays ? inBox(stays) : within(card(at!))).queryByText(busyServer) !== null;
  if (saved) {
    // Said in a region that was there before it, or a screen reader may miss it.
    expect(regions).toContain(screen.getByText(said));
    expect(screen.queryByRole("dialog")).toBeNull();
  } else {
    expect(failureShown()).toBe(true);
    expect(screen.queryByText(said)).toBeNull();
  }
  expect(tabButtons()).toEqual({ off: startsAChange, on: [] });
  const sentSoFar = writes(calls).length;
  if (!saved && stays) {
    // Its window can be closed by now, but nothing in it can be sent.
    const [close, ...others] = inBox(stays).getAllByRole<HTMLButtonElement>("button");
    expect(isOff(close)).toBe(false);
    for (const each of others.filter(({ textContent }) => textContent !== "Discard")) {
      expect(isOff(each)).toBe(true);
      await browserUser.click(each);
    }
    expect(screen.getAllByRole("dialog")).toEqual([box(stays)]); // nor asks its question
  } else {
    for (const name of startsAChange) await browserUser.click(button(new RegExp(`^${name}`)));
    expect(screen.queryByRole("dialog")).toBeNull();
  }
  expect(writes(calls)).toHaveLength(sentSoFar);
  expect(box("Confirm it's you")).toBeNull();

  releaseReads();
  await waitFor(() => expect(tabButtons()).toEqual({ off: [], on: startsAChange }));
  if (saved) {
    // What failed after the change isn't reported as the change failing.
    expect(screen.getByText(said)).not.toBeNull();
    expect(screen.queryByText(wentWrong)).toBeNull();
    expect(screen.queryByText(noAnswer)).toBeNull();
    expect(screen.queryByText(listUnavailable)).toBeNull();
  } else {
    // Nor does reading again take away why it failed.
    expect(failureShown()).toBe(true);
    expect(screen.queryByText(said)).toBeNull();
    if (stays) await browserUser.type(inBox(stays).getAllByRole("button")[0], "{Escape}");
    const question = box("Save your changes?");
    if (question) await browserUser.click(within(question).getByText("Cancel"));
  }
  const listed = tab ?? "Login";
  const staleHere = !readable && (tab || both || write.includes("/passkeys"));
  expect(screen.queryAllByText(listOutOfDate)).toHaveLength(staleHere ? 1 : 0);
  if (listed === "Login") {
    await goTo(browserUser, "Active sessions");
    const readSessions = both || !write.includes("/passkeys");
    expect(screen.queryAllByText(listOutOfDate)).toHaveLength(!readable && readSessions ? 1 : 0);
    expect(screen.queryByText(said)).toBeNull();
  }
});

test("another change waits until the last one's list is read, on both tabs", async () => {
  const browserUser = userEvent.setup();
  stubPasskeyCreation();
  let releaseList!: () => void;
  const listReleased = new Promise<void>((resolve) => {
    releaseList = resolve;
  });
  let renamed = false;
  const calls = installFetch((request) => {
    if (request.method === "PATCH") {
      renamed = true;
      return noContent();
    }
    return renamed && request.path === "/api/auth/passkeys"
      ? listReleased.then(() => Response.json({ passkeys: [deskKey] }))
      : undefined;
  });
  renderSecurity();
  await ready();
  await renameDeskKey(browserUser);
  await screen.findByText("Name saved.");

  for (const name of loginButtons) {
    expect(isOff(button(name))).toBe(true);
    await browserUser.click(button(name));
    expect(screen.queryByRole("dialog")).toBeNull();
  }
  await goTo(browserUser, "Active sessions");
  await browserUser.click(button(signOutPhone));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(writes(calls)).toHaveLength(1);

  releaseList();

  await waitFor(() => expect(tabButtons().off).toEqual([]));
  await endPhone(browserUser);
  await waitFor(() => expect(screen.queryByText("Phone")).toBeNull());
  expect(writes(calls)).toHaveLength(2);
});

test.each([
  { what: "session", list: "sessions", item: "Phone", remove: endPhone, again: signOutPhone },
  {
    what: "passkey",
    list: "passkeys",
    item: "Desk key",
    remove: removeDeskKey,
    again: editDeskKey,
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
      return noContent();
    }
    return removed && request.path === `/api/auth/${list}`
      ? listReleased.then(() => Response.json({ [list]: [] }))
      : undefined;
  });
  renderSecurity();
  await ready();
  await remove(browserUser);
  await screen.findByText(/^(Signed out Phone|Removed Desk key)\.$/);

  await browserUser.click(button(again));
  await settle();

  expect(asksFor(calls, "DELETE", writes(calls)[0].path)).toHaveLength(1);
  expect(screen.queryByRole("dialog")).toBeNull();

  releaseList();

  await waitFor(() => expect(screen.queryByText(item)).toBeNull());
});

test("a button can't send again while its own request is on its way", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) =>
    request.method === "DELETE" ? new Promise<Response>(() => undefined) : undefined,
  );
  renderSecurity();
  await ready();
  await endPhone(browserUser);

  const signOut = button("Signing out…");
  expect(document.activeElement).toBe(signOut);
  await browserUser.dblClick(signOut);

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(writes(calls)).toHaveLength(1);
  // The other buttons are off already, not only once the server has answered.
  await goTo(browserUser, "Login");
  expect(tabButtons()).toEqual({ off: loginButtons.filter((name) => name !== "Add a passkey"), on: [] });
});

// Starts adding a passkey and confirms it. Every read of the list after the first one is held.
async function addLaptopKey(answer: () => Response, confirm = confirmCurrent) {
  const browserUser = userEvent.setup();
  let listReads = 0;
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/passkeys/options") return passkeyOptions();
    if (request.path !== "/api/auth/passkeys") return undefined;
    if (request.method === "POST") return answer();
    listReads += 1;
    return listReads > 1 ? new Promise<Response>(() => undefined) : undefined;
  });
  renderSecurity();
  await ready();
  await namePasskey(browserUser);
  await browserUser.click(button("Add passkey"));
  await confirm(browserUser);
  return (method: string) => asksFor(calls, method, "/api/auth/passkeys").length;
}

test.each([
  {
    where: "Confirm it's you",
    confirm: async (browserUser: BrowserUser) => {
      await screen.findByRole("dialog", { name: "Confirm it's you" });
      await browserUser.click(inBox("Confirm it's you").getByRole("button", { name: "Cancel" }));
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
  const sent = await addLaptopKey(noContent, confirm);

  await screen.findByRole("button", { name: "Add passkey" });
  await settle();

  expect(sent("POST")).toBe(0);
  expect(sent("GET")).toBe(1);
  expect(isOff(button("Add passkey"))).toBe(false);
  expect(tabButtons().off).toEqual([]);
  expect(field("Add a passkey", "Name").value).toBe("Laptop key");
});

test.each([
  { outcome: "worked", answer: noContent },
  { outcome: "failed", answer: () => refusal(503, "household_busy") },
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

test("while the password is being removed nothing can be typed over it", async () => {
  const browserUser = userEvent.setup();
  let answerRemoval!: (response: Response) => void;
  const removal = new Promise<Response>((resolve) => {
    answerRemoval = resolve;
  });
  let removed = false;
  const calls = installFetch((request) => {
    if (request.method === "DELETE") return removal;
    return removed && request.path === "/api/auth/me"
      ? Response.json({ ...user, has_password: false })
      : undefined;
  });
  renderSecurity();
  await ready();
  await removePassword(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));

  const typed = field("Change password", "New password");
  await browserUser.type(typed, "a-made-up-new-password{Enter}{Escape}");
  expect(typed.value).toBe("");
  expect(button("Removing…")).not.toBeNull();
  removed = true;
  await act(async () => answerRemoval(noContent()));

  expect(await screen.findByText("Password removed.")).not.toBeNull();
  expect(box("Change password")).toBeNull();
  expect(await screen.findByRole("button", { name: "Set a password" })).toBe(document.activeElement);
  expect(screen.getByText("Not set. You sign in with a passkey.")).not.toBeNull();
  // Codes go with it, and so does their row.
  expect(screen.queryByText("Authenticator codes")).toBeNull();
});

test("out of view, both lists say at once that they couldn't be read again", async () => {
  const browserUser = userEvent.setup();
  let removed = false;
  installFetch((request) => {
    if (request.method === "DELETE") {
      removed = true;
      focusManager.setFocused(false);
      return noContent();
    }
    if (!focusManager.isFocused()) throw new TypeError("Failed to fetch");
    return removed && request.path === "/api/auth/passkeys"
      ? Response.json({ passkeys: [] })
      : undefined;
  });
  mountSecurity(1);
  await ready();

  await removeDeskKey(browserUser);

  expect(await within(card("Passkeys")).findByText(listOutOfDate)).not.toBeNull();
  expect(screen.getByText("Removed Desk key.")).not.toBeNull();
  await waitFor(() => expect(tabButtons().off).toEqual([]));
  await goTo(browserUser, "Active sessions");
  expect(within(card("Active sessions")).getByText(listOutOfDate)).not.toBeNull();

  act(() => focusManager.setFocused(true));

  await waitFor(() => expect(screen.queryByText(listOutOfDate)).toBeNull());
  await goTo(browserUser, "Login");
  await waitFor(() => expect(screen.queryByText("Desk key")).toBeNull());
  expect(screen.queryByText(listOutOfDate)).toBeNull();
});

test("removing a passkey reads the passkey list again", async () => {
  const browserUser = userEvent.setup();
  let removed = false;
  let failing = true;
  installFetch((request) => {
    if (request.method === "DELETE") {
      removed = true;
      return noContent();
    }
    if (!removed || request.path !== "/api/auth/passkeys") return undefined;
    return failing ? refusal(503, "household_unavailable") : Response.json({ passkeys: [] });
  });
  mountSecurity(1);
  await ready();

  await removeDeskKey(browserUser);

  // Only the passkeys say so: the sessions were read.
  expect(await within(card("Passkeys")).findByText(listOutOfDate)).not.toBeNull();
  expect(screen.getByText("Desk key")).not.toBeNull();
  await goTo(browserUser, "Active sessions");
  expect(screen.queryByText(listOutOfDate)).toBeNull();
  await goTo(browserUser, "Login");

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
  await ready();

  await endPhone(browserUser);

  expect(await screen.findByText("Signed out Phone.")).not.toBeNull();
  await waitFor(() =>
    expect(queryClient.getQueryState(["security", "sessions"])?.status).toBe("error"),
  );
  expect(screen.getByText("Signed out Phone.")).not.toBeNull();

  act(() => {
    onlineManager.setOnline(true);
    focusManager.setFocused(true);
  });

  await waitFor(() => expect(screen.queryByText("Phone")).toBeNull());
  await goTo(browserUser, "Login");
  await waitFor(() => expect(tabButtons().off).toEqual([]));
  expect(screen.queryByText(listOutOfDate)).toBeNull();
});

test.each([
  {
    list: "Active sessions",
    item: "Phone",
    make: endPhone,
    write: "DELETE /api/auth/sessions/session-phone",
  },
  {
    list: "Passkeys",
    item: "Desk key",
    make: renameDeskKey,
    write: "PATCH /api/auth/passkeys/key-1",
  },
])("$list says it may be out of date until it's read", async ({ list, item, make, write }) => {
  const browserUser = userEvent.setup();
  installFetch((request) => {
    if (!onlineManager.isOnline()) throw new TypeError("Failed to fetch");
    if (`${request.method} ${request.path}` !== write) return undefined;
    // Offline before the list is read again, not during it.
    onlineManager.setOnline(false);
    return noContent();
  });
  mountSecurity(1);
  await ready();
  expect(screen.queryByText(listOutOfDate)).toBeNull();

  await make(browserUser);

  // One list says so, above what it last held.
  expect(await within(card(list)).findByText(listOutOfDate)).not.toBeNull();
  expect(screen.getAllByText(listOutOfDate)).toHaveLength(1);
  expect(within(card(list)).getByText(item)).not.toBeNull();

  // Another change, cancelled where it's confirmed, leaves that alone.
  await goTo(browserUser, "Login");
  await waitFor(() => expect(tabButtons().off).toEqual([]));
  await browserUser.click(button("Change password"));
  await browserUser.click(button("Remove password"));
  await answerQuestion(browserUser, passwordQuestion);
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.click(inBox("Confirm it's you").getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(box("Confirm it's you")).toBeNull());
  await browserUser.click(button("Close"));
  if (list === "Active sessions") await goTo(browserUser, list);
  expect(within(card(list)).getByText(listOutOfDate)).not.toBeNull();

  act(() => onlineManager.setOnline(true));

  await waitFor(() => expect(screen.queryByText(listOutOfDate)).toBeNull());
});

test.each([
  ["sessions", "Active sessions"],
  ["passkeys", "Login"],
] as const)(
  "a %s list never read keeps its own error, and what was said while it loads",
  async (list, tab) => {
    const browserUser = userEvent.setup();
    let releaseList!: (response: Response) => void;
    let back = false;
    installFetch((request) => {
      if (request.path === `/api/auth/${list}`) {
        return back
          ? new Promise<Response>((resolve) => {
              releaseList = resolve;
            })
          : refusal(503, "household_unavailable");
      }
      if (!onlineManager.isOnline()) throw new TypeError("Failed to fetch");
      if (request.method === "GET") return undefined;
      onlineManager.setOnline(false);
      return noContent();
    });
    renderSecurity();
    if (list === "sessions") await ready();
    await screen.findByRole("button", { name: "Change password" });

    await changePassword(browserUser);

    await screen.findByText(/Can't check sign-in/);
    expect(screen.getByText("Password changed.")).not.toBeNull();
    await goTo(browserUser, tab);
    expect(screen.getByText(listUnavailable)).not.toBeNull();

    back = true;
    act(() => onlineManager.setOnline(true));

    expect(await screen.findByText(`Loading ${list}…`)).not.toBeNull();
    await settle();
    if (tab === "Login") expect(screen.getByText("Password changed.")).not.toBeNull();
    await act(async () => releaseList(Response.json({ [list]: [] })));
    await waitFor(() => expect(screen.queryByText(`Loading ${list}…`)).toBeNull());
  },
);

test("what was said goes with the next action, and on the way to the other tab", async () => {
  const browserUser = userEvent.setup();
  installFetch((request) => (request.method === "PATCH" ? noContent() : undefined));
  renderSecurity();
  await ready();

  await renameDeskKey(browserUser);
  await screen.findByText("Name saved.");
  await waitFor(() => expect(tabButtons().off).toEqual([]));
  await browserUser.click(button(editDeskKey));
  expect(screen.queryByText("Name saved.")).toBeNull();

  await browserUser.type(field("Edit passkey", "Name"), " two{Enter}");
  await screen.findByText("Name saved.");
  await goTo(browserUser, "Active sessions");
  expect(screen.queryByText("Name saved.")).toBeNull();
  await goTo(browserUser, "Login");
  expect(screen.queryByText("Name saved.")).toBeNull();
});

test("an answer that comes after going to the other tab isn't said there", async () => {
  const browserUser = userEvent.setup();
  let answer!: (response: Response) => void;
  installFetch((request) => {
    if (request.path === "/api/auth/me") return Response.json({ ...user, totp_on: true });
    if (request.method !== "DELETE") return undefined;
    return new Promise<Response>((resolve) => {
      answer = resolve;
    });
  });
  renderSecurity();
  await ready();
  await turnCodesOff(browserUser);
  await screen.findByText("Turning off…");
  await goTo(browserUser, "Active sessions");

  await act(async () => answer(refusal(503, "household_busy")));

  await waitFor(() => expect(tabButtons().off).toEqual([]));
  expect(screen.queryByText(busyServer)).toBeNull();
  await goTo(browserUser, "Login");
  expect(within(card("Password")).getByText(busyServer)).not.toBeNull();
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
      return sessionReads === 2 ? background : Response.json({ sessions: [] });
    }
    return request.path === "/api/auth/password" ? noContent() : undefined;
  });
  const queryClient = renderSecurity();
  await ready();
  await waitFor(() => expect(sessionReads).toBe(1));

  const backgroundRead = queryClient.refetchQueries({ queryKey: ["security", "sessions"] });
  await waitFor(() => expect(sessionReads).toBe(2));
  await changePassword(browserUser);

  await waitFor(() => expect(sessionReads).toBe(3));
  resolveBackground(Response.json({ sessions: [] }));
  await backgroundRead;
});

test.each([
  {
    way: "passkey",
    hasPassword: false,
    passkeys: [deskKey],
    write: "DELETE /api/auth/passkeys/key-1",
    window: "Edit passkey",
    left: "Desk key",
    remove: async (browserUser: BrowserUser) => {
      await browserUser.click(button(editDeskKey));
      await browserUser.click(button("Remove"));
      await answerQuestion(browserUser, deskKeyQuestion);
      await browserUser.click(await screen.findByRole("button", { name: "Use a passkey" }));
    },
  },
  {
    way: "password",
    hasPassword: true,
    passkeys: [],
    write: "DELETE /api/auth/password",
    window: "Change password",
    left: "Set.",
    remove: removePassword,
  },
])("the last way to sign in can't be removed, and that isn't sent twice ($way)", async (row) => {
  const browserUser = userEvent.setup();
  const create = stubPasskeyCreation();
  vi.stubGlobal("navigator", { credentials: { create, get: () => create() } });
  const calls = installFetch((request) => {
    switch (`${request.method} ${request.path}`) {
      case "GET /api/auth/me":
        return Response.json({ ...user, has_password: row.hasPassword });
      case "GET /api/auth/passkeys":
        return Response.json({ passkeys: row.passkeys });
      case "POST /api/auth/confirm/options":
        return Response.json({ challenge_id: "confirm-challenge", challenge: "AQID" });
      case row.write:
        return refusal(409, "last_sign_in");
    }
    return undefined;
  });
  renderSecurity();
  await screen.findByText(row.left);

  await row.remove(browserUser);

  expect((await inBox(row.window).findByRole("alert")).textContent).toBe(
    "Keep a password or a usable passkey so you can sign in.",
  );
  await waitFor(() => expect(tabButtons().off).toEqual([]));
  expect(screen.getByText(row.left)).not.toBeNull();
  const sent = writes(calls).filter(({ path }) => path !== "/api/auth/confirm/options");
  expect(sent.map(({ method, path }) => `${method} ${path}`)).toEqual([row.write]);

  // Closed, the window takes its message along.
  await browserUser.click(button("Close"));
  expect(screen.queryByRole("alert")).toBeNull();
});

test("removing a passkey refreshes the sessions it may revoke", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) =>
    request.method === "DELETE" ? noContent() : undefined,
  );
  renderSecurity();
  await ready();

  await removeDeskKey(browserUser);

  await waitFor(() => expect(asksFor(calls, "GET", "/api/auth/sessions")).toHaveLength(2));
  expect(asksFor(calls, "DELETE", "/api/auth/passkeys/key-1")).toHaveLength(1);
});

test("two passkeys with the same name are told apart by when they were added", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.method === "DELETE") return noContent();
    if (request.path !== "/api/auth/passkeys") return undefined;
    return Response.json({
      passkeys: [
        deskKey,
        { ...deskKey, id: "key-2", created_at: "2026-12-20T12:00:00+00:00", last_used_at: null },
      ],
    });
  });
  renderSecurity();
  await screen.findByText("Added Dec 20, 2026, 7:00 AM · Not used yet");

  await browserUser.click(button("Edit Desk key, added Dec 20, 2026, 7:00 AM"));
  expect(inBox("Edit passkey").getByText("Added Dec 20, 2026, 7:00 AM.")).not.toBeNull();
  await browserUser.click(button("Remove"));
  expect(inBox(deskKeyQuestion[0]).getByText(/^Added Dec 20, 2026, 7:00 AM\./)).not.toBeNull();
  await answerQuestion(browserUser, deskKeyQuestion);

  await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(confirmationLine()).toBe(
    'This is needed to remove the passkey "Desk key", added Dec 20, 2026, 7:00 AM.',
  );
  await confirmCurrent(browserUser);
  await waitFor(() => expect(writes(calls)[0].path).toBe("/api/auth/passkeys/key-2"));
});

test("the setup of codes keeps its key across a same-account recheck, and drops it on close", async () => {
  const browserUser = userEvent.setup();
  let started = 0;
  installFetch((request) => {
    if (request.path !== "/api/auth/totp/start") return undefined;
    started += 1;
    return Response.json({ secret: `${SECRET}-${started}`, otpauth_uri: "otpauth://totp/made-up" });
  });
  const queryClient = renderSecurity();
  await ready();

  const code = await startCodes(browserUser);

  expect(screen.getByText(`${SECRET}-1`)).not.toBeNull();
  expect(document.activeElement).toBe(code);
  expect(screen.getByRole("link", { name: "Open authenticator app" })).not.toBeNull();
  expect(
    screen.getByText(
      "If you close this before you enter a code, delete Duckets from your app and start again.",
    ),
  ).not.toBeNull();
  expect(kept(queryClient)).not.toContain(SECRET);

  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] });
  });
  expect(screen.getByText(`${SECRET}-1`)).not.toBeNull();

  await browserUser.type(code, "12");
  await browserUser.keyboard("{Escape}"); // it only closes: a code isn't something to save
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByText(`${SECRET}-1`)).toBeNull();
  expect(document.activeElement).toBe(button("Turn on authenticator codes"));
  expect(kept(queryClient)).not.toContain(SECRET);

  // Starting again makes a new key.
  expect((await startCodes(browserUser)).value).toBe("");
  expect(screen.getByText(`${SECRET}-2`)).not.toBeNull();
});

test("an account change unmounts an enrollment secret", async () => {
  const browserUser = userEvent.setup();
  let accountId = "user-1";
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  installFetch((request) => {
    if (request.path === "/api/auth/me") return Response.json({ ...user, id: accountId });
    return request.path === "/api/auth/totp/start" ? totpStarted() : undefined;
  });
  const queryClient = renderSecurity();
  await ready();
  await startCodes(browserUser);
  expect(screen.getByText(SECRET)).not.toBeNull();

  accountId = "user-2";
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] });
  });

  await waitFor(() => expect(screen.queryByText(SECRET)).toBeNull());
  expect(reload).toHaveBeenCalled();
});

test.each([{ has_password: false }, { totp_on: true }])(
  "a same-account recheck ends a setup that's no longer possible (%o)",
  async (now) => {
    const browserUser = userEvent.setup();
    let account = user;
    installFetch((request) => {
      if (request.path === "/api/auth/me") return Response.json(account);
      return request.path === "/api/auth/totp/start" ? totpStarted() : undefined;
    });
    const queryClient = renderSecurity();
    await ready();
    await browserUser.type(await startCodes(browserUser), "123456");

    account = { ...user, ...now };
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] });
    });

    await waitFor(() => expect(screen.queryByText(SECRET)).toBeNull());
    expect(screen.queryByLabelText("Authenticator code")).toBeNull();
    expect(document.activeElement).toBe(
      button(account.has_password ? "Turn off authenticator codes" : "Set a password"),
    );
  },
);

test("adds a named passkey through direct state without caching the credential", async () => {
  const browserUser = userEvent.setup();
  stubPasskeyCreation();
  let added = false;
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/passkeys/options") return passkeyOptions();
    if (request.path !== "/api/auth/passkeys") return undefined;
    if (request.method === "GET") {
      return Response.json({
        passkeys: added ? [deskKey, { ...deskKey, id: "key-2", name: "Laptop key" }] : [deskKey],
      });
    }
    added = true;
    return Response.json({ id: "key-2", name: "Laptop key" }, { status: 201 });
  });
  const queryClient = renderSecurity();
  await ready();

  await addPasskey(browserUser);

  await waitFor(() =>
    expect(asksFor(calls, "POST", "/api/auth/passkeys")[0]?.body).toMatchObject({
      name: "Laptop key",
      challenge_id: "add-challenge",
      passkey: { id: "created-passkey" },
    }),
  );
  // The cursor goes to the new one, once it's there.
  const pencil = await screen.findByRole("button", { name: /^Edit Laptop key, added / });
  expect(document.activeElement).toBe(pencil);
  expect(kept(queryClient)).not.toContain("created-passkey");
});

test("renames a passkey without a confirmation or a second write", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) =>
    request.method === "PATCH" ? noContent() : undefined,
  );
  renderSecurity();
  await ready();

  await browserUser.click(button(editDeskKey));
  const name = field("Edit passkey", "Name");
  expect(name.value).toBe("Desk key");
  await browserUser.clear(name);
  await browserUser.type(name, "Phone key{Enter}");

  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(writes(calls)[0]).toEqual({
    path: "/api/auth/passkeys/key-1",
    method: "PATCH",
    body: { name: "Phone key" },
  });
  await screen.findByText("Name saved.");
  expect(document.activeElement).toBe(button(editDeskKey));
  expect(box("Confirm it's you")).toBeNull();
});

test("keeps password security available when passkey registration is refused", async () => {
  const browserUser = userEvent.setup();
  stubPasskeyCreation();
  const calls = installFetch((request) =>
    request.path === "/api/auth/passkeys/options"
      ? refusal(409, "passkeys_need_a_name")
      : undefined,
  );
  renderSecurity();
  await ready();

  await addPasskey(browserUser);

  expect((await inBox("Add a passkey").findByRole("alert")).textContent).toBe(
    "Passkeys need a supported name and port. You can still use a password.",
  );
  expect(isOff(button("Change password"))).toBe(false);
  expect(writes(calls).map(({ path }) => path)).toEqual(["/api/auth/passkeys/options"]);
});

test("a browser that can't create passkeys says so, and has no Add", async () => {
  installFetch();
  renderSecurity();
  await ready();

  expect(screen.getByText("This browser can't create passkeys on this page.")).not.toBeNull();
  expect(screen.queryByRole("button", { name: "Add a passkey" })).toBeNull();
});

test("with no passkeys, the card says what one is for", async () => {
  installFetch((request) =>
    request.path === "/api/auth/passkeys" ? Response.json({ passkeys: [] }) : undefined,
  );
  renderSecurity();

  expect(await within(await screen.findByRole("region", { name: "Passkeys" })).findByText(/^None yet\. A passkey signs you in/)).not.toBeNull();
});

test("keeps password_needed local while starting authenticator enrollment", async () => {
  const browserUser = userEvent.setup();
  installFetch((request) =>
    request.path === "/api/auth/totp/start" ? refusal(409, "password_needed") : undefined,
  );
  renderSecurity();
  await ready();

  await browserUser.click(button("Turn on authenticator codes"));
  await confirmCurrent(browserUser);

  expect((await within(card("Password")).findByRole("alert")).textContent).toBe(
    "Add a password before turning on authenticator codes.",
  );
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("keeps code_failed local and never retries authenticator verification", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/totp/start") return totpStarted();
    return request.path === "/api/auth/totp/finish" ? refusal(401, "code_failed") : undefined;
  });
  renderSecurity();
  await ready();
  await verifyCode(browserUser);

  const alert = await inBox(codesWindow).findByRole("alert");
  expect(alert.textContent).toBe("That authenticator code isn't correct.");
  const code = field(codesWindow, "Authenticator code");
  expect(code.getAttribute("aria-invalid")).toBe("true");
  expect(code.getAttribute("aria-describedby")).toBe(alert.id);
  expect(code.value).toBe("123456");
  expect(asksFor(calls, "POST", "/api/auth/totp/finish")).toHaveLength(1);
  expect(screen.getByText(SECRET)).not.toBeNull();

  await browserUser.type(code, "7");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(code.getAttribute("aria-invalid")).toBeNull();
  expect(code.value).toBe("1234567");
  // Nor does it come back once the field is gone.
  await browserUser.click(button("Close"));
  expect(screen.queryByRole("alert")).toBeNull();
});

test("typing another new password takes the last one's message away", async () => {
  const browserUser = userEvent.setup();
  installFetch((request) =>
    request.path === "/api/auth/password" ? refusal(422, "too_short") : undefined,
  );
  renderSecurity();
  await ready();
  const password = await typePasswords(browserUser);
  await browserUser.type(password, "{Enter}");
  await screen.findByText("Use at least 12 characters.");

  await browserUser.type(password, "2");

  expect(screen.queryByRole("alert")).toBeNull();
  expect(password.getAttribute("aria-invalid")).toBeNull();
  expect(password.value).toBe("a-made-up-new-password2");
});

test.each([
  ["too_short", "Use at least 12 characters.", true],
  ["too_long", "Use no more than 1024 characters.", true],
  ["too_common", "Choose a less common password.", true],
  ["password_wrong", null, false],
])(
  "a refused password change (%s) marks the new password only when it's about it",
  async (code, message, marked) => {
    const browserUser = userEvent.setup();
    installFetch((request) => {
      if (request.path === "/api/auth/password") return refusal(422, code);
      if (request.method === "DELETE") return refusal(503, "busy_try_again");
      return undefined;
    });
    renderSecurity();
    await ready();
    const password = await typePasswords(browserUser);
    await browserUser.type(password, "{Enter}");

    const alert = await inBox("Change password").findByRole("alert");
    if (message) expect(alert.textContent).toBe(message);
    expect(password.getAttribute("aria-invalid")).toBe(marked ? "true" : null);
    expect(password.getAttribute("aria-describedby")).toBe(
      `security-new-password-help${marked ? ` ${alert.id}` : ""}`,
    );
    expect(password.value).toBe("a-made-up-new-password");

    // Another change's failure isn't about the password.
    await waitFor(() => expect(tabButtons().off).toEqual([]));
    await browserUser.click(button("Close"));
    await browserUser.click(inBox("Save your changes?").getByRole("button", { name: "Discard" }));
    await endPhone(browserUser);
    expect(await within(card("Active sessions")).findByText(busyServer)).not.toBeNull();
    await goTo(browserUser, "Login");
    await browserUser.click(button("Change password"));
    expect(field("Change password", "New password").getAttribute("aria-invalid")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  },
);

test("a wrong current password is said at its field", async () => {
  const browserUser = userEvent.setup();
  const answers = [
    refusal(401, "sign_in_failed"),
    refusal(429, "too_many_attempts"),
    refusal(401, "sign_in_failed"),
  ];
  installFetch((request) =>
    request.path === "/api/auth/password" ? answers.shift() : undefined,
  );
  renderSecurity();
  await ready();
  const fresh = await typePasswords(browserUser);
  const current = field("Change password", "Current password");
  const alerts = () => inBox("Change password").queryAllByRole("alert");
  const save = async (says: string) => {
    await waitFor(() => expect(tabButtons().off).toEqual([]));
    await browserUser.type(fresh, "{Enter}");
    await waitFor(() => expect(alerts().map((each) => each.textContent)).toEqual([says]));
  };

  await save("That isn't your current password.");
  expect(current.getAttribute("aria-invalid")).toBe("true");
  expect(current.getAttribute("aria-describedby")).toBe(alerts()[0].id);
  expect(fresh.getAttribute("aria-invalid")).toBeNull();
  expect(fresh.getAttribute("aria-describedby")).toBe("security-new-password-help");
  expect(current.value).toBe("a-made-up-current-password");
  expect(fresh.value).toBe("a-made-up-new-password");

  // Another failure says its own words, and isn't about the field.
  await save("Too many attempts. Try again later.");
  expect(current.getAttribute("aria-invalid")).toBeNull();

  await save("That isn't your current password.");
  await browserUser.type(current, "2");
  expect(alerts()).toEqual([]);
  expect(current.getAttribute("aria-invalid")).toBeNull();
});

test("a first password refused as a wrong sign-in says so under the form", async () => {
  const browserUser = userEvent.setup();
  const create = stubPasskeyCreation();
  vi.stubGlobal("navigator", { credentials: { create, get: () => create() } });
  installFetch((request) => {
    switch (request.path) {
      case "/api/auth/me":
        return Response.json({ ...user, has_password: false });
      case "/api/auth/confirm/options":
        return Response.json({ challenge_id: "confirm-challenge", challenge: "AQID" });
      case "/api/auth/password":
        return refusal(401, "sign_in_failed");
    }
    return undefined;
  });
  renderSecurity();
  await ready();
  await browserUser.click(button("Set a password"));
  const fresh = field("Set a password", "New password");
  await browserUser.type(fresh, "a-made-up-new-password{Enter}");
  await browserUser.click(await screen.findByRole("button", { name: "Use a passkey" }));
  await waitFor(() => expect(box("Confirm it's you")).toBeNull());
  await waitFor(() => expect(tabButtons().off).toEqual([]));

  const alerts = inBox("Set a password").queryAllByRole("alert");
  expect(alerts.map((each) => each.textContent)).toEqual(["That email and password don't match."]);
  expect(fresh.getAttribute("aria-invalid")).toBeNull();
  expect(fresh.value).toBe("a-made-up-new-password");
});

test("removing a password explains that authenticator codes turn off", async () => {
  const browserUser = userEvent.setup();
  let passwordRemoved = false;
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me") {
      return Response.json({ ...user, has_password: !passwordRemoved, totp_on: !passwordRemoved });
    }
    if (request.method !== "DELETE") return undefined;
    passwordRemoved = true;
    return noContent();
  });
  renderSecurity();
  await ready();
  await browserUser.click(button("Change password"));

  expect(
    screen.getByText("Removing your password also turns off authenticator codes."),
  ).not.toBeNull();
  await browserUser.click(button("Remove password"));
  await answerQuestion(browserUser, passwordQuestion);
  await confirmCurrent(browserUser);

  expect(await screen.findByText("Not set. You sign in with a passkey.")).not.toBeNull();
  expect(asksFor(calls, "DELETE", "/api/auth/password")).toHaveLength(1);
  await waitFor(() => expect(asksFor(calls, "GET", "/api/auth/sessions")).toHaveLength(2));
});

test("turns authenticator codes off with one confirmed write", async () => {
  const browserUser = userEvent.setup();
  let totpOn = true;
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me") return Response.json({ ...user, totp_on: totpOn });
    if (request.method !== "DELETE") return undefined;
    totpOn = false;
    return noContent();
  });
  renderSecurity();
  await ready();
  expect(screen.getByText("On. Duckets asks for a code after your password.")).not.toBeNull();
  expect(screen.queryByText(/^With only a password/)).toBeNull();

  await turnCodesOff(browserUser);

  expect(
    await screen.findByRole("button", { name: "Turn on authenticator codes" }),
  ).toBe(document.activeElement);
  expect(asksFor(calls, "DELETE", "/api/auth/totp")).toHaveLength(1);
  await waitFor(() => expect(asksFor(calls, "GET", "/api/auth/sessions")).toHaveLength(2));
});

test("finishing authenticator enrollment refreshes the sessions it revokes", async () => {
  const browserUser = userEvent.setup();
  let totpOn = false;
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me") return Response.json({ ...user, totp_on: totpOn });
    if (request.path === "/api/auth/totp/start") return totpStarted();
    if (request.path !== "/api/auth/totp/finish") return undefined;
    totpOn = true;
    return noContent();
  });
  const queryClient = renderSecurity();
  await ready();
  await verifyCode(browserUser);

  await waitFor(() => expect(asksFor(calls, "GET", "/api/auth/sessions")).toHaveLength(2));
  expect(asksFor(calls, "POST", "/api/auth/totp/finish")[0].body).toEqual({ code: "123456" });
  expect(screen.queryByText(SECRET)).toBeNull();
  expect(await screen.findByRole("button", { name: "Turn off authenticator codes" })).toBe(
    document.activeElement,
  );
  expect(kept(queryClient)).not.toContain(SECRET);
  expect(kept(queryClient)).not.toContain("123456");
});

test("a password removal with an uncertain outcome says so and reads the account again", async () => {
  const browserUser = userEvent.setup();
  let removed = false;
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me") return Response.json({ ...user, has_password: !removed });
    if (request.method !== "DELETE") return undefined;
    removed = true;
    throw new TypeError("connection lost");
  });
  renderSecurity();
  await ready();
  await removePassword(browserUser);

  // It did go: the window is now the one to set a password, and still says what happened.
  await screen.findByRole("dialog", { name: "Set a password" });
  expect(inBox("Set a password").getByRole("alert").textContent).toBe(noAnswer);
  expect(inBox("Set a password").queryByLabelText("Current password")).toBeNull();
  expect(asksFor(calls, "DELETE", "/api/auth/password")).toHaveLength(1);
  await waitFor(() => expect(asksFor(calls, "GET", "/api/auth/sessions")).toHaveLength(2));
});

const lost = () => {
  throw new TypeError("connection lost");
};
const silent = () => new Response("Internal Server Error", { status: 500 });

// Where a change may have been made, no answer says so. Before that, or with the server's own
// words, it's as it was.
test.each([
  { write: "POST /api/auth/password", make: changePassword, answer: lost, says: noAnswer },
  { write: "DELETE /api/auth/totp", make: turnCodesOff, answer: silent, says: noAnswer },
  { write: "POST /api/auth/totp/finish", make: verifyCode, answer: lost, says: noAnswer },
  { write: "POST /api/auth/passkeys", make: addPasskey, answer: silent, says: noAnswer },
  { write: "PATCH /api/auth/passkeys/key-1", make: renameDeskKey, answer: lost, says: noAnswer },
  { write: "DELETE /api/auth/passkeys/key-1", make: removeDeskKey, answer: lost, says: noAnswer },
  {
    write: "DELETE /api/auth/sessions/session-phone",
    make: endPhone,
    answer: silent,
    says: noAnswer,
  },
  {
    write: "DELETE /api/auth/sessions/session-phone",
    make: endPhone,
    answer: () => refusal(503, "busy_try_again"),
    says: busyServer,
  },
  {
    write: "PATCH /api/auth/passkeys/key-1",
    make: renameDeskKey,
    answer: () => refusal(422, "made_up_refusal"),
    says: wentWrong,
  },
  { write: "POST /api/auth/passkeys/options", make: addPasskey, answer: lost, says: wentWrong },
  {
    write: "POST /api/auth/totp/start",
    make: async (browserUser: BrowserUser) => {
      await browserUser.click(button("Turn on authenticator codes"));
      await confirmCurrent(browserUser);
    },
    answer: silent,
    says: wentWrong,
  },
])("$write, not answered or refused, says: $says", async ({ write, make, answer, says }) => {
  stubPasskeyCreation();
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (`${request.method} ${request.path}` === write) return answer();
    if (request.path === "/api/auth/me") {
      return Response.json({ ...user, totp_on: make === turnCodesOff });
    }
    if (request.path === "/api/auth/totp/start") return totpStarted();
    return request.path === "/api/auth/passkeys/options" ? passkeyOptions() : undefined;
  });
  renderSecurity();
  await ready();

  await make(browserUser);

  expect((await screen.findByRole("alert")).textContent).toBe(says);
  await waitFor(() => expect(tabButtons().off).toEqual([]));
  expect(screen.getByRole("alert").textContent).toBe(says);
  const [method, path] = write.split(" ");
  expect(asksFor(calls, method, path)).toHaveLength(1);
});

test("a late passkey response after unmount does not refetch or repeat a write", async () => {
  const browserUser = userEvent.setup();
  stubPasskeyCreation();
  let resolveWrite!: (response: Response) => void;
  const write = new Promise<Response>((resolve) => {
    resolveWrite = resolve;
  });
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/passkeys/options") return passkeyOptions();
    return request.path === "/api/auth/passkeys" && request.method === "POST" ? write : undefined;
  });
  const { view } = mountSecurity();
  await ready();
  await addPasskey(browserUser);
  await waitFor(() => expect(asksFor(calls, "POST", "/api/auth/passkeys")).toHaveLength(1));
  const before = calls.length;

  view.unmount();
  await act(async () => {
    resolveWrite(Response.json({ id: "late-key", name: "Laptop key" }, { status: 201 }));
    await Promise.resolve();
  });

  expect(calls).toHaveLength(before);
});

// The invisible marks around each name are left out.
function confirmationLine() {
  return inBox("Confirm it's you")
    .getByText(/^This is needed to/)
    .textContent?.replace(/[\u2068\u2069]/g, "");
}

// Every click or Enter that can ask "Confirm it's you", and every request that can ask for it. `ask`
// gives back what should have the cursor again; `stays` is the window it was asked from.
type Asking = {
  asked: string;
  needed: string;
  sends: string[];
  ask: (browserUser: BrowserUser) => Promise<HTMLElement>;
  totpOn?: boolean;
  hasPassword?: boolean;
  stays?: { window: string; typed: Record<string, string> };
};

async function typeFirstPassword(browserUser: BrowserUser) {
  await browserUser.click(button("Set a password"));
  const typed = field("Set a password", "New password");
  await browserUser.type(typed, "a-made-up-new-password");
  return typed;
}

const firstPasswordTyped = {
  window: "Set a password",
  typed: { "New password": "a-made-up-new-password" },
};
const codeTyped = { window: codesWindow, typed: { "Authenticator code": "123456" } };
const nameTyped = { window: "Add a passkey", typed: { Name: "Laptop key" } };
const passkeySends = ["POST /api/auth/passkeys/options", "POST /api/auth/passkeys"];

async function click(browserUser: BrowserUser, target: HTMLElement) {
  await browserUser.click(target);
  return target;
}

// Every way to save what's typed in the password window.
const savings = [
  { how: "Save", save: (browserUser: BrowserUser) => browserUser.click(button("Save")) },
  {
    how: "Enter in New password",
    save: (browserUser: BrowserUser) =>
      browserUser.type(screen.getByLabelText("New password"), "{Enter}"),
  },
  {
    how: "Save in the question about closing",
    save: async (browserUser: BrowserUser) => {
      await browserUser.keyboard("{Escape}");
      await browserUser.click(inBox("Save your changes?").getByRole("button", { name: "Save" }));
    },
  },
];

test.each([
  ...savings,
  {
    how: "Enter in Current password",
    save: (browserUser: BrowserUser) =>
      browserUser.type(field("Change password", "Current password"), "{Enter}"),
  },
])("a changed password is sent at once, with nothing to confirm ($how)", async ({ save }) => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) =>
    request.path === "/api/auth/password" ? noContent() : undefined,
  );
  renderSecurity();
  await ready();
  await typePasswords(browserUser);

  await save(browserUser);

  await screen.findByText("Password changed.");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(calls.filter(({ method }) => method !== "GET")).toEqual([
    {
      method: "POST",
      path: "/api/auth/password",
      body: { current: "a-made-up-current-password", new: "a-made-up-new-password" },
    },
  ]);
});

const askings: Asking[] = [
  ...savings.map(({ how, save }) => ({
    asked: `${how} in Set a password`,
    needed: "set a password",
    sends: ["POST /api/auth/password"],
    hasPassword: false,
    stays: firstPasswordTyped,
    ask: async (browserUser: BrowserUser) => {
      const typed = await typeFirstPassword(browserUser);
      await save(browserUser);
      return typed; // a press leaves the cursor in its field
    },
  })),
  {
    asked: "Remove password",
    needed: "remove your password",
    sends: ["DELETE /api/auth/password"],
    stays: { window: "Change password", typed: { "Current password": "" } },
    ask: async (browserUser) => {
      await browserUser.click(button("Change password"));
      const first = field("Change password", "Current password");
      await browserUser.click(button("Remove password"));
      await answerQuestion(browserUser, passwordQuestion);
      return first;
    },
  },
  {
    asked: "Turn on",
    needed: "turn on authenticator codes",
    sends: ["POST /api/auth/totp/start"],
    ask: (browserUser) => click(browserUser, button("Turn on authenticator codes")),
  },
  {
    asked: "Verify code",
    needed: "turn on authenticator codes",
    sends: ["POST /api/auth/totp/finish"],
    stays: codeTyped,
    ask: async (browserUser) => {
      const code = await startCodes(browserUser);
      await browserUser.type(code, "123456");
      await browserUser.click(button("Verify code"));
      return code;
    },
  },
  {
    asked: "Enter in Authenticator code",
    needed: "turn on authenticator codes",
    sends: ["POST /api/auth/totp/finish"],
    stays: codeTyped,
    ask: async (browserUser) => {
      const code = await startCodes(browserUser);
      await browserUser.type(code, "123456{Enter}");
      return code;
    },
  },
  {
    asked: "Turn off",
    needed: "turn off authenticator codes",
    sends: ["DELETE /api/auth/totp"],
    totpOn: true,
    ask: async (browserUser) => {
      const pressed = await click(browserUser, button("Turn off authenticator codes"));
      await answerQuestion(browserUser, codesQuestion);
      return pressed;
    },
  },
  {
    asked: "Add passkey",
    needed: "add a passkey",
    sends: passkeySends,
    stays: nameTyped,
    ask: async (browserUser) => {
      const name = await namePasskey(browserUser);
      await browserUser.click(button("Add passkey"));
      return name;
    },
  },
  {
    asked: "Enter in a new passkey's Name",
    needed: "add a passkey",
    sends: passkeySends,
    stays: nameTyped,
    ask: async (browserUser) => {
      const name = await namePasskey(browserUser);
      await browserUser.type(name, "{Enter}");
      return name;
    },
  },
  {
    asked: "Remove in Edit passkey",
    needed: 'remove the passkey "Desk key", added Dec 19, 2026, 7:00 AM',
    sends: ["DELETE /api/auth/passkeys/key-1"],
    stays: { window: "Edit passkey", typed: { Name: "Desk key" } },
    ask: async (browserUser) => {
      await browserUser.click(button(editDeskKey));
      const name = field("Edit passkey", "Name");
      await browserUser.click(button("Remove"));
      await answerQuestion(browserUser, deskKeyQuestion);
      return name;
    },
  },
];

// The page with a server that makes every change of `askings`.
async function openForAsking({ hasPassword = true, totpOn = false }: Partial<Asking>) {
  const create = stubPasskeyCreation();
  vi.stubGlobal("navigator", { credentials: { create, get: () => create() } });
  const calls = installFetch((request) => {
    switch (request.path) {
      case "/api/auth/me":
        return Response.json({ ...user, has_password: hasPassword, totp_on: totpOn });
      case "/api/auth/totp/start":
        return totpStarted();
      case "/api/auth/passkeys/options":
        return passkeyOptions();
      case "/api/auth/confirm/options":
        return Response.json({ challenge_id: "confirm-challenge", challenge: "AQID" });
    }
    return request.method === "GET" ? undefined : noContent();
  });
  renderSecurity();
  await ready();
  return calls;
}

test.each(askings.flatMap((asking) => ["Cancel", "Escape"].map((way) => ({ ...asking, way }))))(
  "the confirmation says what it's for, and cancelled it leaves everything as it was ($asked, $way)",
  async ({ way, ...asking }) => {
    const { ask, needed, sends, stays } = asking;
    const browserUser = userEvent.setup();
    const calls = await openForAsking(asking);
    // Codes are confirmed when they're started: here that has run out before the last step.
    server.runsOutAt = sends[0];

    const back = await ask(browserUser);
    await screen.findByRole("dialog", { name: "Confirm it's you" });
    const sent = calls.length;
    expect(confirmationLine()).toBe(`This is needed to ${needed}.`);
    // Above the window: it's the last box in the page. A question has closed.
    expect(screen.getAllByRole("dialog").at(-1)).toBe(box("Confirm it's you"));
    expect(screen.getAllByRole("dialog")).toHaveLength(stays ? 2 : 1);

    if (way === "Escape") await browserUser.keyboard("{Escape}");
    else {
      await browserUser.click(inBox("Confirm it's you").getByRole("button", { name: "Cancel" }));
    }
    await settle();

    // Only the top one closed.
    expect(box("Confirm it's you")).toBeNull();
    expect(screen.queryAllByRole("dialog")).toHaveLength(stays ? 1 : 0);
    for (const [label, text] of Object.entries(stays?.typed ?? {})) {
      expect(field(stays!.window, label).value).toBe(text);
    }
    expect(document.activeElement).toBe(back);
    expect(screen.queryByRole("alert")).toBeNull();
    // Nothing was made, so nothing is read again either.
    expect(calls).toHaveLength(sent);
    expect(tabButtons().off).toEqual([]);
  },
);

test.each(askings.flatMap((asking) => asking.sends.map((again) => ({ ...asking, again }))))(
  "whichever request the server asks at, the confirmation says what it's for, and that request goes again once ($asked: $again)",
  async ({ again, ...asking }) => {
    const { ask, needed, stays } = asking;
    const browserUser = userEvent.setup();
    const calls = await openForAsking(asking);
    server.confirmed = true;
    server.runsOutAt = again;
    await ask(browserUser);

    await screen.findByRole("dialog", { name: "Confirm it's you" });
    expect(server.refused.map(named)).toEqual([again]);
    expect(confirmationLine()).toBe(`This is needed to ${needed}.`);
    if (stays) expect(box(stays.window)).not.toBeNull();

    // Confirmed, the same request goes again.
    if (server.hasPassword) await confirmCurrent(browserUser);
    else await browserUser.click(button("Use a passkey"));
    await waitFor(() => expect(box("Confirm it's you")).toBeNull());
    await waitFor(() => expect(tabButtons().off).toEqual([]));
    expect(calls.filter((call) => named(call) === again)).toEqual(server.refused);
    expect(server.refused).toHaveLength(1);
  },
);

test.each(askings)(
  "with nothing to confirm it's sent once, and no box opens ($asked)",
  async (asking) => {
    const browserUser = userEvent.setup();
    const calls = await openForAsking(asking);
    server.confirmed = true;

    await asking.ask(browserUser);

    await waitFor(() => expect(tabButtons().off).toEqual([]));
    const sent = writes(calls).map(named);
    expect(sent.filter((write) => asking.sends.includes(write))).toEqual(asking.sends);
    expect(box("Confirm it's you")).toBeNull();
    expect(server.refused).toEqual([]);
    expect(calls.some(({ path }) => path === "/api/auth/confirm")).toBe(false);
  },
);

test.each([
  {
    question: passwordQuestion,
    presses: ["Change password", "Remove password"],
    says: "You'd sign in with a passkey. Your other devices are signed out.",
    write: "DELETE /api/auth/password",
  },
  {
    question: passwordQuestion,
    presses: ["Change password", "Remove password"],
    totpOn: true,
    says: "You'd sign in with a passkey. Your other devices are signed out. Authenticator codes turn off.",
    write: "DELETE /api/auth/password",
  },
  {
    question: deskKeyQuestion,
    presses: [editDeskKey, "Remove"],
    says: "Added Dec 19, 2026, 7:00 AM. Your other devices are signed out.",
    write: "DELETE /api/auth/passkeys/key-1",
  },
  {
    question: codesQuestion,
    presses: ["Turn off authenticator codes"],
    totpOn: true,
    says: "Your other devices are signed out.",
    write: "DELETE /api/auth/totp",
  },
])(
  "$question.0 says what goes, and sends only once it's answered (codes on: $totpOn)",
  async ({ question, presses, says, write, ...row }) => {
    const browserUser = userEvent.setup();
    const calls = await openForAsking(row);
    server.confirmed = true;
    const [last] = presses.slice(-1);
    for (const name of presses) await browserUser.click(button(name));
    const windows = presses.length - 1;

    for (const way of ["Cancel", "Escape"]) {
      const asking = inBox(question[0]);
      expect(asking.getAllByText(/./, { selector: "p" }).map((each) => each.textContent)).toEqual([
        says,
      ]);
      expect(screen.getByRole("dialog", { name: question[0], description: says })).not.toBeNull();
      // Enter pressed twice removes nothing.
      expect(document.activeElement).toBe(asking.getByRole("button", { name: "Cancel" }));
      if (way === "Cancel") await browserUser.click(asking.getByRole("button", { name: way }));
      else await browserUser.keyboard("{Escape}");
      await settle();
      expect(screen.queryAllByRole("dialog")).toHaveLength(windows); // the window under it stays
      expect(writes(calls)).toEqual([]);
      await browserUser.click(button(last));
    }

    await answerQuestion(browserUser, question);
    await waitFor(() => expect(tabButtons().off).toEqual([]));
    expect(writes(calls).map(named)).toEqual([write]);
    expect(screen.queryByRole("dialog")).toBeNull();
  },
);

test("a confirmation that ran out while the browser made a passkey says none was added", async () => {
  const browserUser = userEvent.setup();
  const calls = await openForAsking({});
  server.runsOutAt = "POST /api/auth/passkeys";
  await namePasskey(browserUser);
  server.confirmed = true;
  await browserUser.click(button("Add passkey"));
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  const sent = calls.length;

  await browserUser.click(inBox("Confirm it's you").getByRole("button", { name: "Cancel" }));

  expect((await inBox("Add a passkey").findByRole("alert")).textContent).toBe(
    "No passkey was added.",
  );
  await waitFor(() => expect(tabButtons().off).toEqual([]));
  expect(calls).toHaveLength(sent);
  expect(field("Add a passkey", "Name").value).toBe("Laptop key");
});

test("the confirmation says when it sets a first password", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me") return Response.json({ ...user, has_password: false });
    return request.path === "/api/auth/password" ? noContent() : undefined;
  });
  renderSecurity();
  await ready();
  await browserUser.click(button("Set a password"));
  expect(inBox("Set a password").queryByLabelText("Current password")).toBeNull();
  expect(screen.queryByRole("button", { name: "Remove password" })).toBeNull();
  await browserUser.type(field("Set a password", "New password"), "a-made-up-new-password{Enter}");

  await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(confirmationLine()).toBe("This is needed to set a password.");
  expect(writes(calls)).toHaveLength(0);
});

test.each([
  { error: new DOMException("refused", "NotAllowedError"), message: "No passkey was added." },
  { error: new DOMException("refused", "InvalidStateError"), message: wentWrong },
  { error: new TypeError("refused"), message: wentWrong },
])(
  "a passkey prompt that's cancelled or refused says no passkey was added ($error.name)",
  async ({ error, message }) => {
    stubPasskeyCreation();
    const sent = await addLaptopKey(noContent, async (browserUser) => {
      vi.mocked(navigator.credentials.create).mockRejectedValue(error);
      await confirmCurrent(browserUser);
    });

    expect((await inBox("Add a passkey").findByRole("alert")).textContent).toBe(message);
    await settle();
    expect(sent("POST")).toBe(0);
    expect(field("Add a passkey", "Name").value).toBe("Laptop key");
    expect(document.activeElement).toBe(field("Add a passkey", "Name"));
  },
);

test("a second click while busy sends nothing (turning codes off)", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me") return Response.json({ ...user, totp_on: true });
    return request.method === "DELETE" ? new Promise<Response>(() => undefined) : undefined;
  });
  renderSecurity();
  await ready();
  await turnCodesOff(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  const turnOff = button("Turning off…");
  expect(document.activeElement).toBe(turnOff);
  expect(isOff(turnOff)).toBe(true);

  await browserUser.click(turnOff);
  await settle();

  expect(writes(calls)).toHaveLength(1);
  expect(screen.queryByRole("dialog")).toBeNull();
});

test.each([
  {
    form: "password",
    write: "POST /api/auth/password",
    window: "Change password",
    labels: ["New password", "Current password"],
    send: async (browserUser: BrowserUser) => {
      await browserUser.type(await typePasswords(browserUser), "{Enter}");
    },
  },
  {
    form: "authenticator code",
    write: "POST /api/auth/totp/finish",
    window: codesWindow,
    labels: ["Authenticator code"],
    send: async (browserUser: BrowserUser) => {
      await browserUser.type(await startCodes(browserUser), "123456{Enter}");
    },
  },
  {
    form: "passkey rename",
    write: "PATCH /api/auth/passkeys/key-1",
    window: "Edit passkey",
    labels: ["Name"],
    send: async (browserUser: BrowserUser) => {
      await browserUser.click(button(editDeskKey));
      await browserUser.type(field("Edit passkey", "Name"), " two{Enter}");
    },
  },
  {
    form: "new passkey",
    write: "POST /api/auth/passkeys",
    window: "Add a passkey",
    labels: ["Name"],
    send: async (browserUser: BrowserUser) => {
      await browserUser.type(await namePasskey(browserUser), "{Enter}");
      await confirmCurrent(browserUser);
    },
  },
])(
  "while it's sent a window can't be closed, and its fields keep the cursor and what's typed ($form)",
  async ({ write, window, labels, send }) => {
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
    await ready();

    await send(browserUser);
    await waitFor(() => expect(writeCalls()).toHaveLength(1));
    expect(document.activeElement).toBe(field(window, labels[0]));

    for (const label of labels) {
      const typedIn = field(window, label);
      const typed = typedIn.value;
      expect(typedIn.readOnly).toBe(true);
      await browserUser.type(typedIn, "x{Enter}{Escape}");
      expect(typedIn.value).toBe(typed);
    }
    // Close, and the one that's working.
    for (const each of inBox(window).getAllByRole<HTMLButtonElement>("button")) {
      expect(isOff(each)).toBe(true);
      await browserUser.click(each);
    }
    await settle();

    expect(writeCalls()).toHaveLength(1);
    expect(screen.getAllByRole("dialog")).toEqual([box(window)]);
  },
);

test("while the browser asks for the passkey its window can't be closed, and the passkey is kept", async () => {
  const create = stubPasskeyCreation();
  const passkey = await create();
  create.mockClear();
  let answerPrompt!: (passkey: Credential) => void;
  create.mockReturnValue(
    new Promise<Credential>((resolve) => {
      answerPrompt = resolve;
    }),
  );
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/passkeys/options") return passkeyOptions();
    return request.method === "POST" && request.path === "/api/auth/passkeys"
      ? noContent()
      : undefined;
  });
  renderSecurity();
  await ready();
  await addPasskey(browserUser);
  await waitFor(() => expect(create).toHaveBeenCalledTimes(1));

  await browserUser.keyboard("{Escape}");
  await browserUser.click(button("Close"));
  await settle();
  expect(screen.getAllByRole("dialog")).toEqual([box("Add a passkey")]);

  await act(async () => answerPrompt(passkey));
  await waitFor(() => expect(asksFor(calls, "POST", "/api/auth/passkeys")).toHaveLength(1));
  expect(await screen.findByText("Added Laptop key.")).not.toBeNull();
});

const goBack = () =>
  act(async () => {
    const popped = new Promise((resolve) =>
      window.addEventListener("popstate", resolve, { once: true }),
    );
    window.history.back();
    await popped;
  });

// With `late`, a browser that doesn't listen makes the passkey anyway.
test.each(
  [
    {
      how: "by a link",
      leave: (browserUser: BrowserUser) =>
        browserUser.click(main().getByRole("link", { name: "Appearance" })),
    },
    { how: "by Back to another page", leave: goBack },
    { how: "when the page is taken down", leave: null },
  ].flatMap((row) => [false, true].map((late) => ({ ...row, late }))),
)("leaving $how ends the browser's passkey prompt (late: $late)", async ({ leave, late }) => {
  const create = stubPasskeyCreation();
  const passkey = await create();
  create.mockClear();
  let answerPrompt!: (passkey: Credential) => void;
  create.mockImplementation(
    (options) =>
      new Promise<Credential>((resolve, reject) => {
        answerPrompt = resolve;
        if (late) return;
        options?.signal?.addEventListener("abort", () => reject(options.signal?.reason));
      }),
  );
  const browserUser = userEvent.setup();
  const calls = installFetch((request) =>
    request.path === "/api/auth/passkeys/options" ? passkeyOptions() : undefined,
  );
  const { view } = mountSecurity(false, "/h/maple/settings/appearance");
  await browserUser.click(await screen.findByRole("link", { name: "Security" }));
  await ready();
  await addPasskey(browserUser);
  await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
  const signal = create.mock.calls[0][0]?.signal;

  if (leave) {
    await leave(browserUser);
    await screen.findByRole("heading", { name: "Appearance" });
  } else view.unmount();
  if (late) await act(async () => answerPrompt(passkey));
  await settle();

  expect(signal?.aborted).toBe(true);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  if (leave) {
    await browserUser.click(main().getByRole("link", { name: "Security" }));
    await ready();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText(/^Added Laptop key/)).toBeNull();
  }
  expect(asksFor(calls, "POST", "/api/auth/passkeys")).toHaveLength(0);
});

test("a passkey's name is sent without spaces at its ends, new or changed", async () => {
  stubPasskeyCreation();
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/passkeys/options") return passkeyOptions();
    return request.method === "PATCH" ||
      (request.method === "POST" && request.path === "/api/auth/passkeys")
      ? noContent()
      : undefined;
  });
  renderSecurity();
  await ready();

  const typed = await namePasskey(browserUser, "  Laptop key ");
  expect(typed.value).toBe("  Laptop key "); // not while it's typed
  await browserUser.click(button("Add passkey"));
  await confirmCurrent(browserUser);
  expect((await screen.findByText(/^Added Laptop key/)).textContent).toBe("Added Laptop key.");
  expect(asksFor(calls, "POST", "/api/auth/passkeys")[0].body?.name).toBe("Laptop key");
  await waitFor(() => expect(tabButtons().off).toEqual([]));

  await browserUser.click(button(editDeskKey));
  await browserUser.type(field("Edit passkey", "Name"), " two {Enter}");
  await screen.findByText("Name saved.");
  expect(asksFor(calls, "PATCH", "/api/auth/passkeys/key-1")[0].body).toEqual({
    name: "Desk key two",
  });
});

test("spaces at the ends of a passkey's name are nothing to save, or to ask about", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch();
  renderSecurity();
  await ready();

  await browserUser.click(button(editDeskKey));
  await browserUser.type(field("Edit passkey", "Name"), "  {Enter}");
  expect(isOff(button("Save"))).toBe(true);
  expect(button("Remove")).not.toBeNull();
  await browserUser.keyboard("{Escape}");

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(writes(calls)).toHaveLength(0);
});

test("going back while a window waits doesn't close it", async () => {
  const browserUser = userEvent.setup();
  installFetch((request) =>
    request.method === "PATCH" ? new Promise<Response>(() => undefined) : undefined,
  );
  mountSecurity(false, "/h/maple/settings/security?tab=sessions");
  await screen.findByText("Phone");
  await browserUser.click(main().getByRole("link", { name: "Security" }));
  await ready();
  await renameDeskKey(browserUser);

  await goBack();

  expect(screen.getByRole("tab", { selected: true }).textContent).toBe("Active sessions");
  expect(box("Edit passkey")).not.toBeNull();
});

const asked = () => box("Save your changes?");

test.each([
  {
    how: "Discard",
    leave: async (browserUser: BrowserUser) => {
      await browserUser.click(button("Discard"));
      expect(field("Change password", "New password").value).toBe("");
      await browserUser.click(button("Close"));
      expect(asked()).toBeNull();
    },
  },
  {
    how: "Escape, then Discard",
    leave: async (browserUser: BrowserUser) => {
      await browserUser.keyboard("{Escape}");
      expect(within(asked()!).getByText("You haven't saved your password change.")).not.toBeNull();
      await browserUser.click(within(asked()!).getByRole("button", { name: "Discard" }));
    },
  },
  {
    how: "Save",
    leave: async (browserUser: BrowserUser) => {
      await browserUser.click(button("Save"));
      await screen.findByText("Password changed.");
      await waitFor(() => expect(tabButtons().off).toEqual([]));
    },
  },
])("a typed password is gone after $how", async ({ leave }) => {
  stubPasskeyCreation();
  const browserUser = userEvent.setup();
  installFetch((request) =>
    request.path === "/api/auth/password" ? noContent() : undefined,
  );
  const queryClient = renderSecurity();
  await ready();
  await typePasswords(browserUser);
  expect(kept(queryClient)).not.toContain("a-made-up");

  await leave(browserUser);

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(button("Change password"));
  expect(document.body.innerHTML).not.toContain("a-made-up");
  expect(kept(queryClient)).not.toContain("a-made-up");
  await browserUser.click(button("Change password"));
  expect(field("Change password", "Current password").value).toBe("");
  expect(field("Change password", "New password").value).toBe("");
});

test("typed passwords go when nobody knows whether they were saved", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/password") throw new TypeError("connection lost");
    return undefined;
  });
  renderSecurity();
  await ready();
  await changePassword(browserUser);

  expect((await inBox("Change password").findByRole("alert")).textContent).toBe(noAnswer);
  expect(field("Change password", "Current password").value).toBe("");
  expect(field("Change password", "New password").value).toBe("");
  await waitFor(() => expect(asksFor(calls, "GET", "/api/auth/sessions")).toHaveLength(2));
});

test("a name that's typed asks about closing only where there's a Save", async () => {
  stubPasskeyCreation();
  const browserUser = userEvent.setup();
  installFetch();
  renderSecurity();
  await ready();

  await browserUser.click(button(editDeskKey));
  await browserUser.type(field("Edit passkey", "Name"), " two");
  await browserUser.keyboard("{Escape}");
  expect(within(asked()!).getByText("You renamed “Desk key” and haven't saved it.")).not.toBeNull();
  await browserUser.click(within(asked()!).getByRole("button", { name: "Discard" }));
  await browserUser.click(button(editDeskKey));
  expect(field("Edit passkey", "Name").value).toBe("Desk key");
  await browserUser.keyboard("{Escape}");

  await namePasskey(browserUser);
  await browserUser.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  await browserUser.click(button("Add a passkey"));
  expect(field("Add a passkey", "Name").value).toBe("");
});

test("what's missing is said at its field, with nothing asked or sent", async () => {
  stubPasskeyCreation();
  const browserUser = userEvent.setup();
  const calls = installFetch();
  renderSecurity();
  await ready();

  await browserUser.click(button("Change password"));
  const current = field("Change password", "Current password");
  const fresh = field("Change password", "New password");
  await browserUser.type(fresh, "a-made-up-new-password{Enter}");
  expect(inBox("Change password").getByRole("alert").textContent).toBe(
    "Enter your current password.",
  );
  expect(document.activeElement).toBe(current);
  await browserUser.type(current, "x");
  expect(screen.queryByRole("alert")).toBeNull();
  await browserUser.clear(fresh);
  await browserUser.click(button("Save"));
  expect(inBox("Change password").getByRole("alert").textContent).toBe("Enter a new password.");
  expect(document.activeElement).toBe(fresh);
  await browserUser.click(button("Discard"));
  expect(screen.queryByRole("alert")).toBeNull();
  await browserUser.keyboard("{Escape}");

  for (const [opens, window] of [
    [editDeskKey, "Edit passkey"],
    ["Add a passkey", "Add a passkey"],
  ]) {
    await browserUser.click(button(opens));
    await browserUser.clear(field(window, "Name"));
    await browserUser.type(field(window, "Name"), "  {Enter}");
    expect(inBox(window).getByRole("alert").textContent).toBe("Give the passkey a name.");
    if (window === "Edit passkey") await browserUser.click(button("Discard"));
    await browserUser.keyboard("{Escape}");
  }
  expect(box("Confirm it's you")).toBeNull();
  expect(writes(calls)).toHaveLength(0);
});

test.each([
  { row: "a passkey", canAdd: true, place: () => button("Add a passkey") },
  {
    row: "a passkey, with no Add",
    canAdd: false,
    place: () => screen.getByRole("heading", { name: "Passkeys" }),
  },
])("when $row is removed the cursor goes to its card", async ({ canAdd, place }) => {
  if (canAdd) stubPasskeyCreation();
  const browserUser = userEvent.setup();
  let removed = false;
  installFetch((request) => {
    if (request.method === "DELETE") {
      removed = true;
      return noContent();
    }
    return removed && request.path === "/api/auth/passkeys"
      ? Response.json({ passkeys: [] })
      : undefined;
  });
  renderSecurity();
  await ready();
  await removeDeskKey(browserUser);

  await waitFor(() => expect(screen.queryByText("Desk key")).toBeNull());
  expect(document.activeElement).toBe(place());
  expect(place().className).not.toContain("outline-none"); // it can be seen there
});

test("when a session is signed out the cursor goes to its tab", async () => {
  const browserUser = userEvent.setup();
  installFetch();
  renderSecurity();
  await ready();
  await endPhone(browserUser);

  await waitFor(() => expect(screen.queryByText("Phone")).toBeNull());
  expect(document.activeElement).toBe(screen.getByRole("tab", { name: "Active sessions" }));
});

test("a cursor they've moved stays where it is when the row goes", async () => {
  const browserUser = userEvent.setup();
  let answer!: (response: Response) => void;
  let ended = false;
  installFetch((request) => {
    if (request.method === "DELETE") {
      return new Promise<Response>((resolve) => {
        answer = resolve;
      });
    }
    return ended && request.path === "/api/auth/sessions"
      ? Response.json({ sessions: [thisMac] })
      : undefined;
  });
  renderSecurity();
  await ready();
  await endPhone(browserUser);
  const link = await screen.findByRole("link", { name: "Add a second Admin." });
  link.focus();
  ended = true;
  await act(async () => answer(noContent()));

  await waitFor(() => expect(screen.queryByText("Phone")).toBeNull());
  expect(document.activeElement).toBe(link);
});

test("a passkey that's gone when its window closes leaves the cursor in the card", async () => {
  stubPasskeyCreation();
  const browserUser = userEvent.setup();
  let gone = false;
  installFetch((request) =>
    gone && request.path === "/api/auth/passkeys" ? Response.json({ passkeys: [] }) : undefined,
  );
  const queryClient = renderSecurity();
  await ready();
  await browserUser.click(button(editDeskKey));
  gone = true;
  await act(() => queryClient.refetchQueries({ queryKey: ["security", "passkeys"] }));
  expect(box("Edit passkey")).not.toBeNull();

  await browserUser.keyboard("{Escape}");

  expect(document.activeElement).toBe(button("Add a passkey"));
});

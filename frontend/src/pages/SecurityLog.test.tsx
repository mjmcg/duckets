import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router";
import { beforeEach, expect, test, vi } from "vitest";
import { pageNavigation } from "../api/client";
import { HouseholdLog, InstallLog } from "./SecurityLog";

const AT = "2026-12-22T12:38:00+00:00";

const householdEvent = {
  id: 1,
  at: AT,
  actor_kind: "user",
  actor_id: "user-1",
  actor_name: "Alex",
  session_id: "session-1",
  device: null,
  action: "household_created",
  subject_id: null,
  subject_name: null,
  detail: null,
};

const installEvent = {
  id: 1,
  at: AT,
  actor_kind: "user",
  actor_id: "user-1",
  actor_email: "alex@example.test",
  session_id: "session-1",
  device: null,
  address: null,
  action: "signed_out",
  outcome: "ok",
  subject_id: null,
  subject_email: null,
  detail: null,
};

const blair = { subject_id: "user-2", subject_name: "Blair" };
const blairEmail = { subject_id: "user-2", subject_email: "blair@example.test" };
const nobody = { actor_id: null, actor_email: null, outcome: "refused" };
const command = { actor_kind: "maintenance", actor_id: null, session_id: null };

const pages = {
  household: { component: HouseholdLog, address: "/h/known/settings/log" },
  install: { component: InstallLog, address: "/admin/log" },
};

type Kind = keyof typeof pages;

function answer(events: object[], next: number | null = null): Response {
  return Response.json({ events, next });
}

function refusal(status: number, code: string): Response {
  return Response.json({ error: { code, message: "ignored" } }, { status });
}

function serve(...responses: (Response | Promise<Response>)[]) {
  const requests: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      requests.push(String(input));
      const response = responses.shift();
      if (!response) throw new Error(`Unexpected request: ${String(input)}`);
      return response;
    }),
  );
  return requests;
}

function held() {
  let release!: (response: Response) => void;
  const response = new Promise<Response>((resolve) => {
    release = resolve;
  });
  return { response, release };
}

// Both clicks in one act(), so the button can't disable itself between them.
async function clickTwice(name: string) {
  const button = screen.getByRole("button", { name });
  await act(async () => {
    fireEvent.click(button);
    fireEvent.click(button);
  });
}

function mount(
  kind: Kind,
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) {
  const { component: Page, address } = pages[kind];
  window.history.replaceState({}, "", address);
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[address]}>
        <Routes>
          <Route path="/h/:householdId/settings/log" element={<Page />} />
          <Route path="/admin/log" element={<Page />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function entries(): Promise<string[]> {
  const items = await screen.findAllByRole("listitem");
  return items.map((item) => item.firstElementChild?.textContent ?? "");
}

beforeEach(() => {
  vi.stubEnv("TZ", "America/New_York");
});

test.each([
  [{ action: "household_created" }, "Alex created this household."],
  [{ action: "invite_created", detail: "editor" }, "Alex created an invite. Role: Editor."],
  [{ action: "invite_removed", subject_id: "invite-1" }, "Alex removed an invite."],
  [{ action: "invite_accepted", detail: "viewer" }, "Alex accepted an invite. Role: Viewer."],
  [{ action: "role_changed", detail: "editor", ...blair }, "Alex set Blair's role to Editor."],
  [{ action: "role_changed", detail: "viewer_until", ...blair }, "Alex changed when Blair's access ends."],
  [{ action: "user_removed", ...blair }, "Alex removed Blair."],
  [{ action: "setting_changed", detail: "quicken_file_set" }, "Alex set the Quicken file."],
  [{ action: "setting_changed", detail: "quicken_file_cleared" }, "Alex cleared the Quicken file."],
  [{ action: "setting_changed", detail: "price_key_set" }, "Alex set the price key."],
  [{ action: "setting_changed", detail: "price_key_cleared" }, "Alex cleared the price key."],
  [
    { action: "command_run", detail: "refresh-prices", actor_name: null, ...command },
    "A command on the server ran: refresh-prices.",
  ],
  [{ action: "quicken_sync_started" }, "Alex started a Quicken sync."],
  [
    { action: "quicken_sync_started", detail: "automatic", actor_name: null, ...command },
    "Duckets started a Quicken sync by itself.",
  ],
  [
    { action: "household_created", actor_name: null, ...command },
    "A command on the server created this household.",
  ],
  [{ action: "invite_removed", actor_name: null }, "Someone removed an invite."],
  [{ action: "user_removed", subject_id: "user-2" }, "Alex removed someone."],
])("household log: %o reads as %s", async (event, sentence) => {
  serve(answer([{ ...householdEvent, ...event }]));
  mount("household");

  expect(await entries()).toEqual([sentence]);
});

test.each([
  [{ action: "signed_in", detail: "password" }, "alex@example.test signed in with a password."],
  [{ action: "signed_in", detail: "passkey" }, "alex@example.test signed in with a passkey."],
  [{ action: "signed_in", detail: "code" }, "alex@example.test signed in with a password and code."],
  [{ action: "signed_in", detail: "invite" }, "alex@example.test signed in with an invite."],
  [
    { action: "signed_in", detail: "reset" },
    "alex@example.test signed in with a reset link. It replaced how they sign in, removed any authenticator codes and signed out their other devices.",
  ],
  [{ action: "signed_in", detail: "setup" }, "alex@example.test set up Duckets."],
  [
    { action: "signed_in", outcome: "refused", detail: "password" },
    "Sign-in refused for alex@example.test: password.",
  ],
  [
    { action: "signed_in", outcome: "refused", detail: "passkey" },
    "Sign-in refused for alex@example.test: passkey.",
  ],
  [
    { action: "signed_in", outcome: "refused", detail: "code" },
    "Sign-in refused for alex@example.test: authenticator code.",
  ],
  [
    { action: "signed_in", detail: "password", ...nobody },
    "Sign-in refused for an unknown email: password.",
  ],
  [{ action: "signed_in", detail: "passkey", ...nobody }, "A passkey sign-in was refused."],
  [
    { action: "signed_in", outcome: "refused", detail: "code_needed" },
    "The password for alex@example.test was right; the authenticator code was still needed.",
  ],
  [
    { action: "confirm", outcome: "refused", detail: "password" },
    "A password check was refused for alex@example.test, who was signed in.",
  ],
  [
    { action: "confirm", outcome: "refused", detail: "passkey" },
    "A passkey check was refused for alex@example.test, who was signed in.",
  ],
  [{ action: "signed_out" }, "alex@example.test signed out."],
  [
    { action: "session_ended", detail: "session-2", ...blairEmail },
    "alex@example.test signed out one of blair@example.test's devices.",
  ],
  [
    { action: "signed_out_everywhere", ...blairEmail },
    "alex@example.test signed out blair@example.test everywhere.",
  ],
  [{ action: "password_set" }, "alex@example.test set a password."],
  [{ action: "password_removed" }, "alex@example.test removed their password."],
  [{ action: "passkey_added" }, "alex@example.test added a passkey."],
  [{ action: "passkey_removed" }, "alex@example.test removed a passkey."],
  [{ action: "code_turned_on" }, "alex@example.test turned authenticator codes on."],
  [{ action: "code_turned_off" }, "alex@example.test turned authenticator codes off."],
  [
    { action: "admin_invite_created", ...blairEmail },
    "alex@example.test invited blair@example.test to be an Admin.",
  ],
  [
    { action: "admin_invite_removed", ...blairEmail },
    "alex@example.test removed the Admin invite for blair@example.test.",
  ],
  [
    { action: "admin_added", ...blairEmail },
    "alex@example.test made blair@example.test an Admin.",
  ],
  [
    { action: "admin_added", detail: "invite", subject_id: "user-1" },
    "alex@example.test became an Admin by invite.",
  ],
  [
    { action: "admin_removed", ...blairEmail },
    "alex@example.test stopped blair@example.test being an Admin.",
  ],
  [
    { action: "reset_link_created", actor_email: null, ...command, ...blairEmail },
    "A command on the server made a reset link for blair@example.test.",
  ],
  [
    { action: "account_deleted", ...blairEmail },
    "alex@example.test deleted blair@example.test's account.",
  ],
  [
    { action: "household_removed", detail: "house-2", actor_email: null, ...command },
    "A command on the server removed household house-2 from the list.",
  ],
  [{ action: "account_deleted" }, "alex@example.test deleted someone's account."],
])("sign-in log: %o reads as %s", async (event, sentence) => {
  serve(answer([{ ...installEvent, ...event }]));
  mount("install");

  expect(await entries()).toEqual([sentence]);
});

test.each([
  ["household", { action: "household_renamed" }, "Alex: household renamed"],
  ["household", { action: "household_renamed", detail: "new name" }, "Alex: household renamed (new name)"],
  ["household", { action: "setting_changed", detail: "time_zone_set" }, "Alex: setting changed (time_zone_set)"],
  ["household", { action: "role_changed", detail: "bookkeeper" }, "Alex: role changed (bookkeeper)"],
  // Logged before there were three roles.
  ["household", { action: "invite_created", detail: "owner" }, "Alex: invite created (owner)"],
  ["household", { action: "invite_accepted", detail: "view_only" }, "Alex: invite accepted (view_only)"],
  ["household", { action: "role_changed", detail: "member", ...blair }, "Alex: role changed (member)"],
  ["household", { action: "user_removed", detail: "by_date" }, "Alex: user removed (by_date)"],
  ["household", { action: "toString" }, "Alex: toString"],
  ["install", { action: "signed_in", detail: "sms" }, "alex@example.test: signed in (sms)"],
  [
    "install",
    { action: "signed_in", outcome: "refused", detail: "sms" },
    "alex@example.test: signed in (sms) (refused)",
  ],
  ["install", { action: "signed_out", outcome: "refused" }, "alex@example.test: signed out (refused)"],
  [
    "install",
    { action: "admin_added", outcome: "refused", ...blairEmail },
    "alex@example.test: admin added (refused)",
  ],
  ["install", { action: "confirm", detail: "password" }, "alex@example.test: confirm (password)"],
] as const)("an unknown action or detail still shows: %s %o", async (kind, event, sentence) => {
  const base = kind === "household" ? householdEvent : installEvent;
  serve(answer([{ ...base, ...event }]));
  mount(kind);

  expect(await entries()).toEqual([sentence]);
});

test("someone acting on themselves", async () => {
  const self = { subject_id: "user-1", subject_email: "alex@example.test" };
  serve(
    answer([
      { ...installEvent, id: 2, action: "session_ended", detail: "session-2", ...self },
      { ...installEvent, id: 1, action: "signed_out_everywhere", ...self },
    ]),
  );
  mount("install");

  expect(await entries()).toEqual([
    "alex@example.test signed out another of their own devices.",
    "alex@example.test signed out themselves everywhere.",
  ]);
});

test("show more asks for the next page and keeps the first", async () => {
  const requests = serve(
    answer([{ ...householdEvent, id: 102, action: "invite_removed" }], 102),
    answer([{ ...householdEvent, id: 101 }]),
  );
  mount("household");
  const user = userEvent.setup();

  await user.click(await screen.findByRole("button", { name: "Show more" }));

  await waitFor(async () =>
    expect(await entries()).toEqual(["Alex removed an invite.", "Alex created this household."]),
  );
  expect(requests).toEqual([
    "/api/households/known/security-log",
    "/api/households/known/security-log?before=102",
  ]);
  expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
});

test("a failed show more keeps the entries", async () => {
  const requests = serve(
    answer([{ ...installEvent, id: 102 }], 102),
    refusal(503, "household_busy"),
    refusal(503, "household_busy"),
    answer([{ ...installEvent, id: 101, action: "password_set" }]),
  );
  mount("install", retrying());
  const user = userEvent.setup();

  await user.click(await screen.findByRole("button", { name: "Show more" }));

  expect((await screen.findByRole("alert")).textContent).toBe("Duckets is busy. Try again later.");
  expect(await entries()).toEqual(["alex@example.test signed out."]);

  await user.click(screen.getByRole("button", { name: "Try again" }));

  await waitFor(async () =>
    expect(await entries()).toEqual([
      "alex@example.test signed out.",
      "alex@example.test set a password.",
    ]),
  );
  expect(screen.queryByRole("alert")).toBeNull();
  expect(requests.slice(1)).toEqual([
    "/api/admin/security-log?before=102",
    "/api/admin/security-log?before=102",
    "/api/admin/security-log?before=102",
  ]);
});

test("two clicks on show more ask once", async () => {
  const next = held();
  const requests = serve(answer([{ ...householdEvent, id: 102 }], 102), next.response);
  mount("household");
  await entries();

  await clickTwice("Show more");

  expect(requests.slice(1)).toEqual(["/api/households/known/security-log?before=102"]);
  next.release(answer([{ ...householdEvent, id: 101, action: "invite_removed" }]));
  await waitFor(async () =>
    expect(await entries()).toEqual(["Alex created this household.", "Alex removed an invite."]),
  );
});

test("two clicks on try again after a failed show more ask once", async () => {
  const next = held();
  const requests = serve(
    answer([{ ...installEvent, id: 102 }], 102),
    refusal(503, "household_busy"),
    refusal(503, "household_busy"),
    next.response,
  );
  mount("install", retrying());
  await userEvent.setup().click(await screen.findByRole("button", { name: "Show more" }));
  await screen.findByRole("alert");

  await clickTwice("Try again");

  const working = await screen.findByRole("button", { name: "Trying again…" });
  expect(working).toHaveProperty("disabled", true);
  expect(working.querySelector("svg")).not.toBeNull();
  expect(requests.slice(3)).toEqual(["/api/admin/security-log?before=102"]);
  next.release(answer([{ ...installEvent, id: 101, action: "password_set" }]));
  await waitFor(async () =>
    expect(await entries()).toEqual([
      "alex@example.test signed out.",
      "alex@example.test set a password.",
    ]),
  );
});

test("two clicks on try again after a failed re-read ask once", async () => {
  const next = held();
  const requests = serve(
    answer([householdEvent]),
    refusal(503, "household_busy"),
    refusal(503, "household_busy"),
    next.response,
  );
  const queryClient = retrying();
  mount("household", queryClient);
  await entries();
  await act(() => queryClient.invalidateQueries());
  await screen.findByRole("alert");

  await clickTwice("Try again");

  expect(requests.slice(3)).toEqual(["/api/households/known/security-log"]);
  next.release(answer([{ ...householdEvent, action: "invite_removed" }]));
  await waitFor(async () => expect(await entries()).toEqual(["Alex removed an invite."]));
});

test.each([
  ["household", {}, "Alex: session ended"],
  ["install", { outcome: "refused" }, "alex@example.test: session ended (refused)"],
] as const)(
  "the fallback line leaves out a session's ID: %s %o",
  async (kind, event, sentence) => {
    const base = kind === "household" ? householdEvent : installEvent;
    serve(answer([{ ...base, ...event, action: "session_ended", detail: "made-up-session-id" }]));
    mount(kind);

    expect(await entries()).toEqual([sentence]);
    expect(document.body.textContent).not.toContain("made-up-session-id");
  },
);

// Coming back to the tab, as React Query hears it.
async function returnToTab() {
  await act(async () => {
    window.dispatchEvent(new Event("visibilitychange"));
  });
}

test.each([
  ["household", householdEvent, "/h/known"],
  ["install", installEvent, "/me/security"],
] as const)(
  "returning to the tab after access ended takes the entries off: %s",
  async (kind, event, destination) => {
    const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
    const second = held();
    const requests = serve(answer([event]), second.response);
    mount(kind);
    const shown = await entries();

    await returnToTab();

    expect(requests).toHaveLength(2);
    expect(await entries()).toEqual(shown);
    second.release(refusal(403, "not_allowed"));
    await waitFor(() => expect(assign).toHaveBeenCalledWith(destination));
    expect(screen.queryByRole("listitem")).toBeNull();
  },
);

test.each([
  ["household", householdEvent, { action: "invite_removed" }, "Alex removed an invite."],
  ["install", installEvent, { action: "password_set" }, "alex@example.test set a password."],
] as const)(
  "returning to the tab reads the log again and keeps the entries: %s",
  async (kind, event, newer, sentence) => {
    const second = held();
    const requests = serve(answer([event]), second.response);
    mount(kind);
    const shown = await entries();

    await returnToTab();

    expect(requests).toHaveLength(2);
    expect(await entries()).toEqual(shown);
    second.release(answer([{ ...event, ...newer, id: 2 }, event]));
    await waitFor(async () => expect(await entries()).toEqual([sentence, ...shown]));
  },
);

test("a failed first read can be tried again", async () => {
  serve(refusal(503, "household_busy"), refusal(503, "household_busy"), answer([householdEvent]));
  mount("household", retrying());
  const user = userEvent.setup();

  expect((await screen.findByRole("alert")).textContent).toBe("Duckets is busy. Try again later.");
  expect(screen.queryByText("Nothing recorded yet.")).toBeNull();
  await user.click(screen.getByRole("button", { name: "Try again" }));

  expect(await entries()).toEqual(["Alex created this household."]);
  expect(screen.queryByRole("alert")).toBeNull();
});

test("the last page has no show more", async () => {
  serve(answer([householdEvent]));
  mount("household");

  await entries();
  expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
});

test.each([
  [
    "household",
    "Security log",
    "Who changed what in this household. Sign-ins are in the Admin's log.",
    "/api/households/known/security-log",
  ],
  [
    "install",
    "Sign-in log",
    "Sign-ins, and changes to accounts and Admins.",
    "/api/admin/security-log",
  ],
] as const)("nothing recorded yet: %s", async (kind, heading, subtitle, path) => {
  const requests = serve(answer([]));
  mount(kind);

  expect(screen.getByText("Loading…")).not.toBeNull();
  expect(await screen.findByText("Nothing recorded yet.")).not.toBeNull();
  expect(screen.getByRole("heading", { name: heading })).not.toBeNull();
  expect(screen.getByText(subtitle)).not.toBeNull();
  expect(screen.queryByText("Loading…")).toBeNull();
  expect(requests).toEqual([path]);
});

function retrying() {
  return new QueryClient({ defaultOptions: { queries: { retry: 3, retryDelay: 0 } } });
}

test.each([
  [403, "not_allowed", "/h/known"],
  [404, "unknown_household", "/"],
])("view only is sent to the household's first page (%i %s)", async (status, code, destination) => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const requests = serve(refusal(status, code));
  mount("household", retrying());

  await waitFor(() => expect(assign).toHaveBeenCalledWith(destination));
  expect(requests).toHaveLength(1);
});

test.each([
  ["household", householdEvent, "view only is sent", "/h/known"],
  ["install", installEvent, "someone who is no longer an Admin is sent away", "/me/security"],
] as const)(
  "access that ends takes the %s entries off the screen: %s",
  async (kind, event, _case, destination) => {
    const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
    serve(answer([event], 1), refusal(403, "not_allowed"));
    mount(kind, retrying());
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Show more" }));

    await waitFor(() => expect(assign).toHaveBeenCalledWith(destination));
    expect(screen.queryAllByRole("listitem")).toEqual([]);
  },
);

test("someone who is no longer an Admin is sent away", async () => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const requests = serve(refusal(403, "not_allowed"));
  mount("install", retrying());

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/me/security"));
  expect(requests).toHaveLength(1);
});

test("the address and device show only when there are any", async () => {
  serve(
    answer([
      { ...installEvent, id: 3, device: "Safari on Mac", address: "192.0.2.1" },
      { ...installEvent, id: 2, device: "Safari on Mac" },
      { ...installEvent, id: 1 },
    ]),
  );
  mount("install");

  const items = await screen.findAllByRole("listitem");
  expect(items.map((item) => item.lastElementChild?.textContent)).toEqual([
    "Dec 22, 2026, 7:38 AM · Safari on Mac · 192.0.2.1",
    "Dec 22, 2026, 7:38 AM · Safari on Mac",
    "Dec 22, 2026, 7:38 AM",
  ]);
});

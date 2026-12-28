import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { pageNavigation, resetPageNavigationForTests } from "../../api/client";
import { HouseholdLog, ServerLog } from "./Logs";
import { cedar, maple, open, page, serve as serveApp, settle } from "./testing";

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
const unreadable = "Duckets can't read this log right now.";

const pages = {
  household: {
    component: () => <HouseholdLog household={{ id: "known", name: "Known" }} />,
    address: "/h/known/settings/log",
  },
  install: { component: ServerLog, address: "/admin/log" },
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

// Both clicks in one act(), so the button can't turn itself off between them.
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

afterEach(() => onlineManager.setOnline(true));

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

  expect((await screen.findByRole("alert")).textContent).toBe(unreadable);
  expect(await entries()).toEqual(["alex@example.test signed out."]);

  await user.click(screen.getByRole("button", { name: "Try again" }));

  await waitFor(async () =>
    expect(await entries()).toEqual([
      "alex@example.test signed out.",
      "alex@example.test set a password.",
    ]),
  );
  expect(screen.queryByRole("alert")).toBeNull();
  expect(document.activeElement?.textContent).toContain("set a password.");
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
  expect(working.getAttribute("aria-disabled")).toBe("true");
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

  expect((await screen.findByRole("alert")).textContent).toBe(unreadable);
  expect(screen.queryByText("Nothing recorded yet.")).toBeNull();
  await user.click(screen.getByRole("button", { name: "Try again" }));

  expect(await entries()).toEqual(["Alex created this household."]);
  expect(screen.queryByRole("alert")).toBeNull();
  // Try again has gone, and the cursor with it.
  expect(document.activeElement).toBe(screen.getByRole("listitem"));
});

test("a log tried again and found empty keeps the cursor on the page", async () => {
  serve(refusal(503, "household_busy"), refusal(503, "household_busy"), answer([]));
  mount("household", retrying());

  await userEvent.setup().click(await screen.findByRole("button", { name: "Try again" }));

  await waitFor(() =>
    expect(document.activeElement).toBe(screen.getByText("Nothing recorded yet.")),
  );
});

test("offline, a log says it can't be read, and is read when the connection's back", async () => {
  onlineManager.setOnline(false);
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => {
      if (!onlineManager.isOnline()) throw new TypeError("Failed to fetch");
      return answer([householdEvent]);
    }),
  );
  mount("household", retrying());

  expect((await screen.findByRole("alert")).textContent).toBe(unreadable);
  expect(screen.queryByText("Loading…")).toBeNull();

  act(() => onlineManager.setOnline(true));
  expect(await entries()).toEqual(["Alex created this household."]);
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
    "Who changed what in Known. For another household, switch to it first.",
    "/api/households/known/security-log",
  ],
  [
    "install",
    "Sign-ins, and changes to accounts and Admins. The same for every household.",
    "/api/admin/security-log",
  ],
] as const)("nothing recorded yet: %s", async (kind, subtitle, path) => {
  const requests = serve(answer([]));
  mount(kind);

  expect(screen.getByText("Loading…")).not.toBeNull();
  expect(await screen.findByText("Nothing recorded yet.")).not.toBeNull();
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

// Made-up events, newest first, down to number 1.
const many = (from: number, count: number) =>
  Array.from({ length: count }, (_, at) => ({
    ...installEvent,
    id: from - at,
    actor_email: `person-${from - at}@example.test`,
  }));
const sentence = (id: number) => `person-${id}@example.test signed out.`;
const showMore = () => screen.queryByRole("button", { name: "Show more" });

test("ten at a time, with the cursor on the first new one", async () => {
  const requests = serve(answer(many(25, 25)));
  mount("install");
  const user = userEvent.setup();
  expect(await entries()).toHaveLength(10);

  await user.click(showMore()!);
  expect(await entries()).toHaveLength(20);
  expect(document.activeElement?.firstElementChild?.textContent).toBe(sentence(15));

  await user.click(showMore()!);
  expect(await entries()).toHaveLength(25);
  expect(document.activeElement?.firstElementChild?.textContent).toBe(sentence(5));
  expect(showMore()).toBeNull();
  expect(requests).toHaveLength(1);
});

test("the server is asked again only for the 101st, and only once", async () => {
  const next = held();
  const requests = serve(answer(many(125, 100), 26), next.response);
  mount("install");
  const user = userEvent.setup();
  await entries();
  for (let shown = 20; shown <= 100; shown += 10) {
    await user.click(showMore()!);
    expect(await entries()).toHaveLength(shown);
  }
  expect(requests).toHaveLength(1);

  const button = showMore()!;
  await clickTwice("Show more");
  await user.click(button);
  expect(button.getAttribute("aria-disabled")).toBe("true");
  expect(document.activeElement).toBe(button); // it waits there
  expect(requests.slice(1)).toEqual(["/api/admin/security-log?before=26"]);

  next.release(answer(many(25, 25)));
  await waitFor(async () => expect(await entries()).toHaveLength(110));
  expect(document.activeElement?.firstElementChild?.textContent).toBe(sentence(25));
  await user.click(showMore()!);
  expect(await entries()).toHaveLength(120);
  await user.click(showMore()!);
  expect(await entries()).toHaveLength(125);
  expect(showMore()).toBeNull();
  expect(requests).toHaveLength(2);
});

test.each(["Show more", "Try again"])(
  "after a failed next page, %s shows ten more, with the cursor on the first",
  async (name) => {
    const requests = serve(
      answer(many(125, 100), 26),
      refusal(503, "household_busy"),
      refusal(503, "household_busy"),
      answer(many(25, 25)),
    );
    mount("install", retrying());
    const user = userEvent.setup();
    await entries();
    for (let shown = 20; shown <= 100; shown += 10) await user.click(showMore()!);
    await user.click(showMore()!);
    expect((await screen.findByRole("alert")).textContent).toBe(unreadable);
    expect(await entries()).toHaveLength(100);

    await user.click(screen.getByRole("button", { name }));

    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    expect(await entries()).toHaveLength(110);
    expect(document.activeElement?.firstElementChild?.textContent).toBe(sentence(25));
    expect(requests).toHaveLength(4);
  },
);

test.each([
  { where: "on another entry", move: () => screen.getAllByRole("listitem")[3].focus(), at: 122 },
  { where: "nowhere", move: () => showMore()!.blur(), at: 25 },
])("a slow Show more finds the cursor $where", async ({ move, at }) => {
  const next = held();
  serve(answer(many(125, 100), 26), next.response);
  mount("install");
  const user = userEvent.setup();
  await entries();
  for (let shown = 20; shown <= 110; shown += 10) await user.click(showMore()!);

  act(move);
  next.release(answer(many(25, 25)));

  await waitFor(async () => expect(await entries()).toHaveLength(110));
  expect(document.activeElement?.firstElementChild?.textContent).toBe(sentence(at));
});

test("a slow Try again leaves a cursor that's been moved", async () => {
  const next = held();
  serve(
    answer(many(3, 3)),
    refusal(503, "household_busy"),
    refusal(503, "household_busy"),
    next.response,
  );
  const queryClient = retrying();
  mount("install", queryClient);
  await entries();
  await act(() => queryClient.invalidateQueries());
  await userEvent.setup().click(await screen.findByRole("button", { name: "Try again" }));

  act(() => screen.getAllByRole("listitem")[2].focus());
  next.release(answer(many(3, 3)));

  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  expect(document.activeElement?.firstElementChild?.textContent).toBe(sentence(1));
});

test("a refused entry is marked in words, and only that one", async () => {
  serve(
    answer([
      { ...installEvent, id: 2, action: "signed_in", detail: "code_needed", outcome: "refused" },
      { ...installEvent, id: 1 },
    ]),
  );
  mount("install");

  const [refused, other] = await screen.findAllByRole("listitem");
  const mark = screen.getByRole("img", { name: "Refused" });
  expect(refused.contains(mark)).toBe(true);
  expect(refused.firstElementChild!.classList).toContain("font-semibold");
  expect(other.firstElementChild!.classList).not.toContain("font-semibold");
});

// The whole page, in the app.

const serverPath = "/api/admin/security-log";
const maplePath = "/api/households/maple/security-log";

// `logs` answers each log; what's asked for is kept.
function serveLogs(
  given: Parameters<typeof serveApp>[0] = {},
  logs: (path: string, times: number) => Response | Promise<Response> = (path) =>
    answer([path === serverPath ? installEvent : householdEvent]),
) {
  const asked: string[] = [];
  serveApp({
    ...given,
    answer: (_method, path) => {
      if (path === "/api/admin/users") return Response.json({ users: [] });
      if (!path.includes("/security-log")) return undefined;
      asked.push(path);
      return logs(path, asked.filter((each) => each === path).length);
    },
  });
  return asked;
}

const tab = (name: string) => page().getByRole("tab", { name });
const openTab = () => page().getByRole("tab", { selected: true }).textContent;

test("Logs opens on Server, and reads each log when its tab is first opened", async () => {
  const asked = serveLogs();
  await open("/h/maple/settings/log");
  const user = userEvent.setup();

  expect(page().getByRole("heading", { level: 2, name: "Logs" })).not.toBeNull();
  expect(page().getByRole("heading", { level: 3, name: "Security log" })).not.toBeNull();
  expect(page().getByRole("tablist", { name: "Security log" })).not.toBeNull();
  expect(page().getAllByRole("tab").map(({ textContent }) => textContent)).toEqual([
    "Household",
    "Server",
  ]);
  expect(openTab()).toBe("Server");
  expect(await page().findByText("alex@example.test signed out.")).not.toBeNull();
  expect(asked).toEqual([serverPath]);

  await user.click(tab("Household"));

  expect(await page().findByText("Alex created this household.")).not.toBeNull();
  expect(page().queryByText("alex@example.test signed out.")).toBeNull();
  expect(
    page().getByText("Who changed what in Maple Street. For another household, switch to it first."),
  ).not.toBeNull();
  expect(asked).toEqual([serverPath, maplePath]);
});

test("with no household open there's only the server's log, and no tabs", async () => {
  const asked = serveLogs({ households: [] });
  await open("/admin/log");

  expect(page().getByRole("heading", { level: 2, name: "Logs" })).not.toBeNull();
  expect(await page().findByText("alex@example.test signed out.")).not.toBeNull();
  expect(page().queryByRole("tab")).toBeNull();
  expect(page().queryByRole("tabpanel")).toBeNull();
  expect(asked).toEqual([serverPath]);
});

test.each([
  ["/h/maple/settings/log?tab=household", "Household"],
  ["/h/maple/settings/log?tab=server", "Server"],
  ["/h/maple/settings/log?tab=attic", "Server"],
])("%s opens on %s", async (address, name) => {
  const asked = serveLogs();
  await open(address);

  expect(openTab()).toBe(name);
  await waitFor(() => expect(asked).toEqual([name === "Server" ? serverPath : maplePath]));
});

test("a link to the page while it's open on the other tab goes to the usual one", async () => {
  serveLogs();
  await open("/h/maple/settings/log");
  const user = userEvent.setup();

  for (const _time of [1, 2]) {
    await user.click(tab("Household"));
    expect(openTab()).toBe("Household");
    await user.click(page().getByRole("link", { name: "Logs" }));
    expect(openTab()).toBe("Server");
  }
});

test.each([
  ["editor", "/h/maple/settings/log", "/h/maple"],
  ["viewer", "/h/maple/settings/log?tab=household", "/h/maple"],
  ["viewer", "/h/maple/settings/log?tab=server", "/h/maple"],
  ["editor", "/admin/log", "/me/security"],
])("no log is asked for by an %s at %s", async (role, address, destination) => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const asked = serveLogs({ role, households: [{ ...maple, role }, cedar] });
  window.history.replaceState({}, "", address);
  const { App } = await import("../../App");
  render(<App />);

  await waitFor(() => expect(assign.mock.calls).toEqual([[destination]]));
  act(() => resetPageNavigationForTests()); // so that a request it would still make goes out
  await settle();
  expect(asked).toEqual([]);
  expect(screen.queryByRole("heading", { name: "Security log" })).toBeNull();
});

test.each([
  ["Server", "/h/maple/settings/log", [maple], "/h/maple"],
  ["Household", "/h/maple/settings/log?tab=household", [maple], "/h/maple"],
  ["server's only", "/admin/log", [], "/me/security"],
])(
  "someone who stops being an Admin with the page open is sent away at the next refusal (%s)",
  async (_tab, address, households, destination) => {
    const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
    serveLogs({ households }, (_path, times) =>
      times === 1 ? answer([{ ...installEvent, ...householdEvent }]) : refusal(403, "not_allowed"),
    );
    await open(address);
    await page().findByRole("list", { name: "Security log" });

    await returnToTab();

    await waitFor(() => expect(assign.mock.calls).toEqual([[destination]]));
    expect(screen.queryByRole("list", { name: "Security log" })).toBeNull();
  },
);

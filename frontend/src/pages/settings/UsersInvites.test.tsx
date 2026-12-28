// Invites, on both tabs: making one, its link, and the ones that wait. What was about invites in
// PeopleAccess.test.tsx and AdminUsers.test.tsx is here.
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { pageNavigation } from "../../api/client";
import { formatDateTime } from "../../lib/format";
import {
  accountsKey,
  accountsPath,
  addresses,
  adminInvitesPath,
  box,
  type BrowserUser,
  button,
  card,
  confirmIt,
  done,
  heading,
  held,
  inADay,
  type Invite,
  invitesPath,
  isOff,
  listPaths,
  lost,
  mountUsers,
  neededTo,
  page,
  people,
  peopleKey,
  peoplePath,
  reads,
  refusal,
  serveUsers,
  settle,
  writes,
} from "./usersTesting";

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
  sessionStorage.clear();
});

// The same on each tab, but for what's given and where it's sent.
const household = {
  at: "household",
  opens: "Invite",
  window: "Invite someone",
  ready: "Invite ready",
  label: "Invite link",
  path: invitesPath,
  waiting: "invites",
  list: peoplePath,
  listKey: peopleKey,
  link: "/invite/known.token-",
} as const;
const server = {
  at: "server",
  opens: "Invite Admin",
  window: "Invite an Admin",
  ready: "Admin invite ready",
  label: "Admin invite link",
  path: adminInvitesPath,
  waiting: "adminInvites",
  list: accountsPath,
  listKey: accountsKey,
  link: "/invite/admin.token-",
} as const;
type Side = typeof household | typeof server;
const sides = [household, server].map((side) => [side.at, side] as [string, Side]);

const email = () => screen.getByLabelText<HTMLInputElement>("Email");
const said = () => page().getByRole("status").textContent;
const waiting = () => page().queryByRole("region", { name: "Waiting invites" });
const row = (id: string, more: Partial<Invite> = {}): Invite => ({
  id,
  email: "sam@example.test",
  role: "editor",
  viewer_until: null,
  expires_at: inADay(),
  ...more,
});
const revokes = () => within(waiting()!).getAllByRole("button", { name: /^Revoke / });

async function mount(side: Side, given: Parameters<typeof serveUsers>[0] = {}, before?: string) {
  const served = serveUsers(given);
  const { queryClient, view } = mountUsers(side.at, { retry: false }, before);
  await screen.findByText("Admin Two");
  await waitFor(() => expect(isOff(button(side.opens))).toBe(false));
  return { user: userEvent.setup(), ...served, queryClient, view };
}

async function askToInvite(user: BrowserUser, side: Side, role?: string, until?: string) {
  await user.click(button(side.opens));
  await user.type(email(), "sam@example.test");
  if (role) await user.selectOptions(screen.getByLabelText("Role"), role);
  if (until) await user.type(screen.getByLabelText(/^Last day/), until);
  await user.click(button("Create invite"));
}

// Only an Admin's invite is confirmed.
const confirmFor = async (user: BrowserUser, side: Side) => {
  if (side.at === "server") await confirmIt(user);
};

async function invite(user: BrowserUser, side: Side, asked = true) {
  await waitFor(() => expect(isOff(button(side.opens))).toBe(false));
  await askToInvite(user, side);
  if (asked) await confirmFor(user, side);
  return screen.findByRole("dialog", { name: side.ready });
}

async function askToRevoke(user: BrowserUser, at = 0) {
  await user.click(revokes()[at]);
  return box("Revoke this invite?");
}

test("the Household window has the email, a role and a Viewer's last day", async () => {
  const { user, calls } = await mount(household);
  await user.click(button("Invite"));
  const window = box("Invite someone");

  expect(document.activeElement).toBe(email());
  expect(window.getByText("Duckets doesn't send email. You get a link to pass on.").id).toBe(
    email().getAttribute("aria-describedby"),
  );
  const role = window.getByLabelText<HTMLSelectElement>("Role");
  expect([...role.options].map(({ textContent }) => textContent)).toEqual(["Editor", "Viewer"]);
  expect(role.value).toBe("editor");
  expect(window.queryByLabelText(/^Last day/)).toBeNull();
  await user.selectOptions(role, "viewer");
  expect(window.getByLabelText(/^Last day/)).not.toBeNull();
  expect(isOff(button("Create invite"))).toBe(true);

  // It isn't a change to save, so closing it doesn't ask.
  await user.type(email(), "half@exam");
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(button("Invite"));
  expect(writes(calls)).toEqual([]);
});

test("the Server window has the email, and says what an Admin can do", async () => {
  const { user } = await mount(server);
  await user.click(button("Invite Admin"));

  expect(box("Invite an Admin").queryByLabelText("Role")).toBeNull();
  expect(
    box("Invite an Admin").getByText(/^They'll be able to open every household on this server/),
  ).not.toBeNull();
});

test.each(sides)("an invite's link is shown once, and is nowhere else (%s)", async (_at, side) => {
  const log = ["log", "info", "warn", "error"].map((name) =>
    vi.spyOn(console, name as "log").mockImplementation(() => undefined),
  );
  const writeText = vi.fn(async () => undefined);
  const { user, state, calls, queryClient } = await mount(side);
  vi.stubGlobal("navigator", { clipboard: { writeText } });
  expect(waiting()).toBeNull();
  const address = window.location.href;
  const box_ = await invite(user, side);
  const token = `token-1`;

  const link = within(box_).getByLabelText<HTMLInputElement>(side.label);
  expect(link.value).toBe(`${window.location.origin}${side.link}1`);
  expect(document.activeElement).toBe(link);
  expect(within(box_).getByText(/^Send this link to/).textContent).toBe(
    "Send this link to sam@example.test. It works once, for that email only, and expires in 24 hours. Duckets won't show it again.",
  );
  expect(writeText).not.toHaveBeenCalled();
  await user.click(button("Copy link"));
  expect(writeText).toHaveBeenCalledWith(link.value);
  await waitFor(() => expect(within(box_).getByRole("status").textContent).toBe("Link copied."));

  const kept = () =>
    JSON.stringify([
      queryClient.getQueryCache().getAll().map(({ queryKey, state: { data } }) => [queryKey, data]),
      queryClient.getMutationCache().getAll().map(({ state: { data, variables } }) => [data, variables]),
      { ...localStorage },
      { ...sessionStorage },
      window.history.state,
      window.location.href,
      log.flatMap(({ mock }) => mock.calls.map(String)),
    ]);
  expect(kept()).not.toContain(token);
  await settle();
  await user.click(button("Done"));

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(button(side.opens));
  expect(kept()).not.toContain(token);
  expect(document.documentElement.outerHTML).not.toContain(token);
  expect([...document.querySelectorAll("input")].map(({ value }) => value)).toEqual([]);
  expect(window.location.href).toBe(address);

  // It waits, without loading again.
  expect(within(waiting()!).getByText("sam@example.test")).not.toBeNull();
  expect(state[side.waiting]).toHaveLength(1);
  expect(writes(calls)).toHaveLength(1);
  for (const path of listPaths) expect(reads(calls, path)).toHaveLength(2);
});

test.each(sides)("the next invite's box says nothing about the last one (%s)", async (_at, side) => {
  const { user } = await mount(side);
  vi.stubGlobal("navigator", { clipboard: { writeText: () => Promise.reject(new Error("no")) } });
  const first = await invite(user, side);
  await user.click(button("Copy link"));
  await waitFor(() =>
    expect(within(first).getByRole("status").textContent).toBe(
      "Couldn't copy. Select the link and copy it.",
    ),
  );
  await user.click(button("Done"));

  const next = await invite(user, side, false); // the last one's confirmation still counts
  expect(within(next).getByLabelText<HTMLInputElement>(side.label).value).toContain("token-2");
  expect(within(next).getByRole("status").textContent).toBe("");
});

test.each(sides)("a list that fails and a recheck keep an invite's link (%s)", async (_at, side) => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  let failing = false;
  const { user, queryClient } = await mount(side, {
    handle: ({ path }) =>
      failing && path === side.list ? refusal(503, "household_busy") : undefined,
  });
  await invite(user, side);
  await settle();

  await act(() => queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] }));
  failing = true;
  await act(() => queryClient.refetchQueries({ queryKey: side.listKey }));

  expect(assign).not.toHaveBeenCalled();
  expect(screen.getByLabelText<HTMLInputElement>(side.label).value).toContain("token-1");
});

test.each(
  sides.flatMap(([at, side]) => [
    [at, "no answer", side, lost],
    [at, "an answer nobody expects", side, () => refusal(500, "server_error")],
    [at, "another site's link", side, () => Response.json({ link: "//example.test/invite/x" })],
  ] as [string, string, Side, () => Response | Promise<Response>][]),
)("%s: an invite with %s closes, says what to do, and reads the list again", async (_at, _how, side, answer) => {
  const { user, state, calls } = await mount(side, {
    handle: ({ method, path }) => {
      if (method !== "POST" || path !== side.path) return undefined;
      state[side.waiting] = [row("made-all-the-same")];
      return answer();
    },
  });
  await askToInvite(user, side);
  await confirmFor(user, side);

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets didn't answer, so the invite may have been made. If it's under Waiting invites, revoke it and make a new one.",
  );
  await waitFor(() => expect(revokes()).toHaveLength(1));
  await settle();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(button(side.opens));
  expect(writes(calls)).toHaveLength(1);
});

test.each(sides)("a refused invite says why in its window, which keeps what's typed (%s)", async (_at, side) => {
  const { user, calls } = await mount(side, {
    handle: ({ method, path }) =>
      method === "POST" && path === side.path ? refusal(409, "already_in_household") : undefined,
  });
  await askToInvite(user, side);
  await confirmFor(user, side);

  const alert = await box(side.window).findByRole("alert");
  expect(alert.textContent).toBe(
    side.at === "household"
      ? "This person already belongs to that household."
      : "That person is already an Admin.",
  );
  await settle();
  expect(email().value).toBe("sam@example.test");
  expect(writes(calls)).toHaveLength(1);
});

test("an email that can't be one, and a last day that has passed, are caught before they're sent", async () => {
  const { user, calls } = await mount(household);
  await askToInvite(user, household, "viewer", "2020-01-01");
  expect(box("Invite someone").getByRole("alert").textContent).toBe(
    "The last day can't be in the past.",
  );
  expect(document.activeElement).toBe(screen.getByLabelText(/^Last day/));

  await user.clear(email());
  await user.type(email(), "sam{Enter}");
  expect(box("Invite someone").getAllByRole("alert")[0].textContent).toBe("Check the email address.");
  expect(document.activeElement).toBe(email());
  expect(writes(calls)).toEqual([]);
});

test.each([
  {
    how: "an Editor",
    side: household,
    role: "editor",
    until: undefined,
    body: { email: "sam@example.test", role: "editor" },
  },
  {
    how: "a Viewer",
    side: household,
    role: "viewer",
    until: undefined,
    body: { email: "sam@example.test", role: "viewer" },
  },
  {
    how: "a Viewer with a last day",
    side: household,
    role: "viewer",
    until: "2031-05-06",
    body: { email: "sam@example.test", role: "viewer", viewer_until: "2031-05-06" },
  },
  {
    how: "an Admin",
    side: server,
    role: undefined,
    until: undefined,
    body: { email: "sam@example.test", admin: true },
    line: "invite sam@example.test as an Admin, who can open every household on this server",
  },
  {
    how: "an Admin, confirmed already",
    side: server,
    role: undefined,
    until: undefined,
    body: { email: "sam@example.test", admin: true },
    confirmed: true,
  },
])("only an Admin's invite is confirmed, which says what it's for, and each is sent once ($how)", async (each) => {
  const { line, confirmed } = each as { line?: string; confirmed?: boolean };
  const sends = { method: "POST", path: each.side.path, body: each.body };
  const { user, calls, refused } = await mount(each.side, { confirmed });
  await askToInvite(user, each.side, each.role, each.until);
  if (line) {
    expect(await neededTo()).toBe(`This is needed to ${line}.`);
    expect(refused).toEqual([sends]);
    expect(writes(calls)).toEqual([]);
    await confirmIt(user);
  }

  expect(await screen.findByRole("dialog", { name: each.side.ready })).not.toBeNull();
  await settle();
  expect(writes(calls)).toEqual([sends]);
  expect(refused).toHaveLength(line ? 1 : 0);
  expect(calls.some(({ path }) => path === "/api/auth/confirm")).toBe(line !== undefined);
});

test.each(sides)("a list refresh keeps what's typed, and nothing is sent until it's done (%s)", async (_at, side) => {
  const again = held();
  let holding = false;
  const { user, calls, queryClient } = await mount(side, {
    handle: ({ path }) => (holding && path === side.list ? again.answer : undefined),
  });
  await user.click(button(side.opens));
  const field = email();
  await user.type(field, "half@exam");

  holding = true;
  act(() => void queryClient.refetchQueries({ queryKey: side.listKey }));
  await waitFor(() => expect(isOff(button("Create invite"))).toBe(true));
  await user.keyboard("ple{Enter}");
  await user.click(button("Create invite"));
  await settle();
  expect(screen.getAllByRole("dialog")).toHaveLength(1);
  expect(writes(calls)).toEqual([]);
  await act(async () => again.release(refusal(503, "household_busy")));

  expect(email()).toBe(field);
  expect(document.activeElement).toBe(field);
  expect(field.value).toBe("half@example");
});

test.each(sides)("an invite's email keeps the cursor and can't be changed while it's sent (%s)", async (_at, side) => {
  const { user, calls } = await mount(side, {
    handle: (call) => (writes([call]).length ? new Promise<Response>(() => undefined) : undefined),
  });
  await user.click(button(side.opens));
  await user.type(email(), "sam@example.test{Enter}");
  await confirmFor(user, side);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(document.activeElement).toBe(email());

  await user.keyboard("x{Enter}");
  await user.click(button("Creating…"));
  await user.keyboard("{Escape}");
  await settle();

  expect(email().readOnly).toBe(true);
  expect(email().value).toBe("sam@example.test");
  expect(writes(calls)).toHaveLength(1);
  expect(screen.getAllByRole("dialog")).toHaveLength(1);
});

test("an invite's role and last day can't be changed while it's sent", async () => {
  const { user, calls } = await mount(household, {
    handle: (call) => (writes([call]).length ? new Promise<Response>(() => undefined) : undefined),
  });
  await user.click(button("Invite"));
  await user.type(email(), "sam@example.test");
  const role = screen.getByLabelText<HTMLSelectElement>("Role");
  await user.selectOptions(role, "viewer");
  const until = screen.getByLabelText<HTMLInputElement>(/^Last day/);
  await user.type(until, "2031-05-06");
  await user.type(email(), "{Enter}");
  await waitFor(() => expect(writes(calls)).toHaveLength(1));

  await user.selectOptions(role, "editor");
  await user.type(until, "2032-01-01");
  await user.click(button("Creating…"));
  await user.keyboard("{Escape}");
  await settle();

  expect([until.readOnly, isOff(role)]).toEqual([true, true]);
  expect([role.value, until.value]).toEqual(["viewer", "2031-05-06"]);
  expect(writes(calls)).toHaveLength(1);
  expect(screen.getAllByRole("dialog")).toHaveLength(1);
});

test.each([
  ["a click", "Cancel"],
  ["a click", "Escape"],
  ["Enter", "Cancel"],
  ["Enter", "Escape"],
])(
  "cancelling an Admin invite's confirmation keeps the window and the cursor, and shows no error (%s, %s)",
  async (asks, way) => {
    const { user, calls } = await mount(server);
    if (asks === "a click") {
      await askToInvite(user, server);
    } else {
      await user.click(button(server.opens));
      await user.type(email(), "sam@example.test{Enter}");
    }
    const confirmation = within(await screen.findByRole("dialog", { name: "Confirm it's you" }));
    const sent = calls.length;
    if (way === "Escape") await user.keyboard("{Escape}");
    else await user.click(confirmation.getByRole("button", { name: "Cancel" }));
    await settle();

    expect(document.activeElement).toBe(email());
    expect(email().value).toBe("sam@example.test");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(calls).toHaveLength(sent); // nothing was made, so no list is read again
  },
);

test("leaving while an Admin invite is confirmed sends nothing", async () => {
  const confirming = held();
  const { user, calls, view } = await mount(server, {
    handle: ({ path }) => (path === "/api/auth/confirm" ? confirming.answer : undefined),
  });
  await askToInvite(user, server);
  await confirmIt(user);

  view.unmount();
  await act(async () => confirming.release(done()));
  await settle();

  expect(writes(calls)).toEqual([]);
});

test.each(["the window", "the link"])(
  "someone who's no longer an Admin in the household's list loses %s",
  async (what) => {
    const { user, state, queryClient } = await mount(household);
    if (what === "the window") await user.click(button("Invite"));
    else await invite(user, household);
    await settle();

    state.people = people.map((each) => (each.id === "user-1" ? { ...each, role: "editor" } : each));
    await act(() => queryClient.refetchQueries({ queryKey: peopleKey }));

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByRole("button", { name: "Invite" })).toBeNull();
    expect(document.documentElement.outerHTML).not.toContain("token-1");
  },
);

async function go(by: -1 | 1) {
  await act(async () => {
    const popped = new Promise((resolve) =>
      window.addEventListener("popstate", resolve, { once: true }),
    );
    window.history.go(by);
    await popped;
  });
  await settle();
}
const goBack = () => go(-1);

test.each(["household", "server"] as const)(
  "Back to the other tab doesn't change what an open window makes (%s)",
  async (at) => {
    const [side, other] = at === "household" ? [household, server] : [server, household];
    const { calls } = serveUsers();
    mountUsers(at, { retry: false }, addresses[other.at]);
    const user = userEvent.setup();
    await screen.findByText("Admin Two");
    await waitFor(() => expect(isOff(button(side.opens))).toBe(false));
    await user.click(button(side.opens));
    await user.type(email(), "sam@example.test");
    await goBack();
    expect(page().getByRole("tab", { selected: true }).textContent?.toLowerCase()).toBe(other.at);

    await user.click(button("Create invite"));
    await confirmFor(user, side);

    expect(await screen.findByRole("dialog", { name: side.ready })).not.toBeNull();
    expect(writes(calls).map(({ path }) => path)).toEqual([side.path]);
    // Its Invite button has gone with its tab.
    await user.click(button("Done"));
    expect(document.activeElement).toBe(page().getByRole("tab", { selected: true }));
  },
);

// The page is left, for the household's Home, with an invite on its way. `end` lets it be made.
async function leaveWhileInviting(side: Side, how: "is made" | "gets no answer" = "is made") {
  const gate = held();
  const mounted = await mount(
    side,
    {
      handle: async (call) => {
        if (!writes([call]).length) return undefined;
        await gate.answer;
        if (how === "is made") return undefined;
        mounted.state[side.waiting] = [row("made-all-the-same")];
        return lost();
      },
    },
    "/h/known",
  );
  await askToInvite(mounted.user, side);
  await confirmFor(mounted.user, side);
  await waitFor(() => expect(writes(mounted.calls)).toHaveLength(1));
  await goBack();
  expect(screen.queryByRole("button", { name: side.opens })).toBeNull();
  const kept = () =>
    JSON.stringify(mounted.queryClient.getQueryCache().getAll().map(({ state }) => state.data)) +
    document.documentElement.outerHTML;
  return { ...mounted, kept, end: () => act(async () => gate.release(done())) };
}

test.each(sides.flatMap(([at, side]) => [
  [at, "is made", side],
  [at, "gets no answer", side],
] as [string, "is made" | "gets no answer", Side][]))(
  "%s: an invite that %s once its page has gone shows on the page open now, without its link",
  async (_at, how, side) => {
    const { calls, kept, end } = await leaveWhileInviting(side, how);
    await go(1);
    await waitFor(() => expect(isOff(button(side.opens))).toBe(false));
    expect(reads(calls, side.path)).toHaveLength(2); // the new page has read its lists
    expect(waiting()).toBeNull();
    act(() => button(side.opens).focus());

    await end();

    await waitFor(() => expect(waiting()).not.toBeNull());
    expect(within(waiting()!).getByText("sam@example.test")).not.toBeNull();
    await settle();
    expect(kept()).not.toContain("token-1");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(said()).toBe("");
    expect(document.activeElement).toBe(button(side.opens));
    expect(writes(calls)).toHaveLength(1);
  },
);

test("with nobody looking at the lists, an invite that ends marks them old and reads none", async () => {
  const { calls, queryClient, kept, end } = await leaveWhileInviting(household);
  const old = () =>
    [peopleKey, ["household", "known", "access", "invites"], accountsKey, ["admin", "invites"]].map(
      (queryKey) => queryClient.getQueryState(queryKey)?.isInvalidated,
    );
  expect(old()).toEqual([false, false, false, false]);

  await end();
  await settle();

  expect(old()).toEqual([true, true, true, true]);
  for (const path of listPaths) expect(reads(calls, path)).toHaveLength(1);
  expect(kept()).not.toContain("token-1");
  await go(1);
  await waitFor(() => expect(waiting()).not.toBeNull());
});

test("an invite that ends while they're signing out reads nothing, and its link is nowhere", async () => {
  const gate = held();
  const { user, calls, queryClient } = await mount(household, {
    handle: async (call) => {
      if (call.path === "/api/auth/sign-out") return new Promise<Response>(() => undefined);
      if (writes([call]).length) await gate.answer;
      return undefined;
    },
  });
  await askToInvite(user, household);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  await user.click(button("Alex: your menu"));
  await user.click(button("Sign out"));
  await screen.findByRole("heading", { name: "Signing out…" });
  const sent = calls.length;

  await act(async () => gate.release(done()));
  await settle();

  expect(calls).toHaveLength(sent);
  const cached = queryClient.getQueryCache().getAll().map(({ state }) => state.data);
  expect(JSON.stringify(cached)).not.toContain("token-1");
  expect(document.documentElement.outerHTML).not.toContain("token-1");
});

test.each(sides)("a waiting invite says who, what and when, and each Revoke has its own name (%s)", async (_at, side) => {
  const soon = new Date(Date.now() + 3 * 3_600_000).toISOString();
  const later = inADay();
  // The server gives an Admin invite no role.
  const given = side.at === "household" ? {} : { role: undefined, viewer_until: undefined };
  await mount(side, {
    [side.waiting]: [
      row("one", { expires_at: soon, ...given }),
      row("two", { expires_at: later, role: "viewer", viewer_until: "2027-04-30", ...given }),
    ],
  });
  await waitFor(() => expect(waiting()).not.toBeNull());

  const rows = within(waiting()!)
    .getAllByRole("listitem")
    .map((each) => [...each.querySelectorAll("p")].map(({ textContent }) => textContent));
  const roles = side.at === "household" ? ["Editor", "Viewer until Apr 30, 2027"] : ["Admin", "Admin"];
  expect(rows).toEqual([
    ["sam@example.test", `${roles[0]} · Expires ${formatDateTime(soon)}`],
    ["sam@example.test", `${roles[1]} · Expires ${formatDateTime(later)}`],
  ]);
  expect(revokes().map((each) => each.getAttribute("aria-label"))).toEqual([
    `Revoke the invite for sam@example.test, expires ${formatDateTime(soon)}`,
    `Revoke the invite for sam@example.test, expires ${formatDateTime(later)}`,
  ]);
});

test.each(sides)("Revoke asks first, with the cursor on Cancel (%s)", async (_at, side) => {
  const { user, calls } = await mount(side, { [side.waiting]: [row("one")] });
  await waitFor(() => expect(waiting()).not.toBeNull());
  const question = await askToRevoke(user);

  expect(question.getByText("sam@example.test")).not.toBeNull();
  expect(question.getByText(/Its link stops working right away\./)).not.toBeNull();
  expect(document.activeElement).toBe(question.getByRole("button", { name: "Cancel" }));
  await user.keyboard("{Enter}");
  await settle();

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(revokes()[0]);
  expect(writes(calls)).toEqual([]);
});

test.each(sides)("Revoke ends one of two for the same email, then the last and its card (%s)", async (_at, side) => {
  const { user, calls } = await mount(side, { [side.waiting]: [row("one"), row("two")] });
  await waitFor(() => expect(waiting()).not.toBeNull());

  for (const [id, left] of [
    ["two", 1],
    ["one", 0],
  ] as const) {
    await waitFor(() => expect(isOff(revokes()[0])).toBe(false));
    const question = await askToRevoke(user, left);
    await user.click(question.getByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(said()).toBe("Revoked the invite."));
    await settle();
    // Neither asks who you are: the server doesn't either.
    expect(calls.some(({ path }) => path === "/api/auth/confirm")).toBe(false);
    expect(writes(calls).at(-1)).toEqual({
      method: "DELETE",
      path: `${side.path}/${id}`,
      body: undefined,
    });
    if (left) expect(revokes()).toHaveLength(left);
    else expect(waiting()).toBeNull();
    expect(document.activeElement).toBe(heading());
  }
  expect(writes(calls)).toHaveLength(2);
});

test("revoking an Admin invite says which one in its question, and ends that one", async () => {
  const expires_at = inADay();
  const { user, calls } = await mount(server, {
    adminInvites: [row("other", { email: "kim@example.test" }), row("one", { expires_at })],
  });
  await waitFor(() => expect(waiting()).not.toBeNull());
  const question = await askToRevoke(user, 1);
  expect(question.getByText("sam@example.test")).not.toBeNull();
  expect(question.getByText(new RegExp(`^It expires ${formatDateTime(expires_at)}\\.`))).not.toBeNull();
  await user.click(question.getByRole("button", { name: "Revoke" }));

  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await settle();
  expect(writes(calls)[0].path).toBe(`${adminInvitesPath}/one`);
  expect(within(waiting()!).getByText("kim@example.test")).not.toBeNull();
  expect(within(waiting()!).queryByText("sam@example.test")).toBeNull();
});

test.each(sides)("an invite that was just used says so, and who joined shows (%s)", async (_at, side) => {
  const { user, state, calls } = await mount(side, { [side.waiting]: [row("one")] });
  await waitFor(() => expect(waiting()).not.toBeNull());
  const question = await askToRevoke(user);
  state[side.waiting] = [];
  const sam = { id: "sam-1", email: "sam@example.test", display_name: "Sam" };
  state.people = [...state.people, { ...sam, role: "editor", viewer_until: null }];
  state.accounts = [...state.accounts, { ...sam, is_admin: false, households: ["Known"] }];
  await user.click(question.getByRole("button", { name: "Revoke" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "That invite isn't waiting any more. It was used, revoked or has run out.",
  );
  expect(await screen.findByText("Sam")).not.toBeNull();
  await settle();
  expect(waiting()).toBeNull();
  expect(document.activeElement).toBe(heading());
  for (const path of listPaths) expect(reads(calls, path)).toHaveLength(2);
});

test.each(sides.flatMap(([at, side]) => [
  [at, "is refused", side, () => refusal(503, "household_busy"), "Duckets is busy. Try again later."],
  [at, "gets no answer", side, lost, /^Duckets didn't get an answer, so this may have been done\./],
] as [string, string, Side, () => Response | Promise<Response>, string | RegExp][]))(
  "%s: a Revoke that %s says so, and the invite still waits",
  async (_at, _how, side, answer, says) => {
    const { user, calls } = await mount(side, {
      [side.waiting]: [row("one")],
      handle: ({ method }) => (method === "DELETE" ? answer() : undefined),
    });
    await waitFor(() => expect(waiting()).not.toBeNull());
    await user.click((await askToRevoke(user)).getByRole("button", { name: "Revoke" }));

    expect((await screen.findByRole("alert")).textContent).toMatch(says);
    await settle();
    expect(document.activeElement).toBe(revokes()[0]);
    expect(writes(calls)).toHaveLength(1);
    expect(said()).toBe("");
  },
);

test.each([
  ["worked", done],
  ["got no answer", lost],
])("when a Revoke %s and the next read fails, the cursor is on the heading", async (_how, answer) => {
  let sent = false;
  const { user } = await mount(household, {
    invites: [row("one")],
    handle: ({ method, path }) => {
      if (method === "DELETE") {
        sent = true;
        return answer();
      }
      return sent && path === invitesPath ? refusal(503, "household_busy") : undefined;
    },
  });
  await waitFor(() => expect(waiting()).not.toBeNull());
  await user.click((await askToRevoke(user)).getByRole("button", { name: "Revoke" }));

  await screen.findByText(/^Duckets couldn't refresh this list\./, {}, { timeout: 3_000 });
  await settle();
  expect(revokes().map(isOff)).toEqual([true]);
  expect(document.activeElement).toBe(heading());
});

test.each(sides)("a waiting list that can't be read says so, and can be tried again (%s)", async (_at, side) => {
  let failing = true;
  const { user } = await mount(side, {
    [side.waiting]: [row("one")],
    handle: ({ path }) => (failing && path === side.path ? refusal(503, "household_busy") : undefined),
  });
  await waitFor(() => expect(waiting()).not.toBeNull(), { timeout: 3_000 });
  expect(within(waiting()!).getByRole("alert").textContent).toBe(
    "Duckets can't read the waiting invites.",
  );
  expect(card().queryByRole("alert")).toBeNull(); // the other list is fine

  failing = false;
  await user.click(within(waiting()!).getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(revokes()).toHaveLength(1));
  expect(document.activeElement).toBe(heading());
});

test("an invite past its time goes by itself, by the server's clock", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const { state, calls } = await mount(household, {
    invites: [row("one", { expires_at: new Date(Date.now() + 90_000).toISOString() })],
  });
  await waitFor(() => expect(waiting()).not.toBeNull());

  await act(() => vi.advanceTimersByTimeAsync(80_000));
  expect(revokes()).toHaveLength(1);
  expect(reads(calls, invitesPath)).toHaveLength(1);

  // The server's clock is behind: it still lists it, and isn't asked again for a minute.
  await act(() => vi.advanceTimersByTimeAsync(20_000));
  expect(reads(calls, invitesPath)).toHaveLength(2);
  expect(revokes()).toHaveLength(1);

  state.invites = [];
  await act(() => vi.advanceTimersByTimeAsync(61_000));
  expect(reads(calls, invitesPath)).toHaveLength(3);
  expect(waiting()).toBeNull();
  await act(() => vi.advanceTimersByTimeAsync(600_000));
  expect(reads(calls, invitesPath)).toHaveLength(3); // nothing waits, so nothing is asked
});

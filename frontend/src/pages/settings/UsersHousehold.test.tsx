// The Household tab's windows. What was in PeopleAccess.test.tsx, where it is now.
import { onlineManager } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { pageNavigation } from "../../api/client";
import {
  box,
  type BrowserUser,
  button,
  card,
  confirmIt,
  done,
  goesOfflineOnceConfirmed,
  heading,
  held,
  isOff,
  listPaths,
  lost,
  mountUsers,
  neededTo,
  page,
  pencil,
  people,
  peopleKey,
  peoplePath,
  type Person,
  reads,
  refusal,
  rowOf,
  serveUsers,
  settle,
  writes,
} from "./usersTesting";

afterEach(() => {
  onlineManager.setOnline(true);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
  sessionStorage.clear();
});

const role = () => screen.getByLabelText<HTMLSelectElement>("Role");
const until = () => screen.getByLabelText<HTMLInputElement>(/^Last day/);
const editing = (name: string) => screen.queryByRole("dialog", { name: `Edit ${name}` });
const said = () => page().getByRole("status").textContent;
const sessionsOf = (id: string) => `${peoplePath}/${id}/sessions`;
const with_ = (id: string, change: Partial<Person>, from = people) =>
  from.map((each) => (each.id === id ? { ...each, ...change } : each));

async function mount(...args: Parameters<typeof serveUsers>) {
  const server = serveUsers(...args);
  const { queryClient, view } = mountUsers("household");
  await screen.findByText("Admin Two");
  await waitFor(() => expect(isOff(pencil("Admin Two"))).toBe(false));
  const readAgain = () => act(() => queryClient.refetchQueries({ queryKey: peopleKey }));
  return { user: userEvent.setup(), ...server, queryClient, view, readAgain };
}

async function change(user: BrowserUser, name: string, to: { role?: string; until?: string }) {
  await user.click(pencil(name));
  if (to.role) await user.selectOptions(role(), to.role);
  if (to.until !== undefined) await user.clear(until());
  if (to.until) await user.type(until(), to.until);
  await user.click(button("Save"));
}

async function remove(user: BrowserUser, name: string) {
  await user.click(pencil(name));
  await user.click(button("Remove"));
  await user.click(box(`Remove ${name}?`).getByRole("button", { name: "Remove" }));
}

async function signOut(user: BrowserUser, name: string) {
  await user.click(pencil(name));
  await user.click(button(`Sign out ${name} everywhere`));
  await user.click(box(`Sign out ${name} everywhere?`).getByRole("button", { name: "Sign out" }));
}

test("an Editor's and a Viewer's window has the role, Remove and Sign out everywhere", async () => {
  const { user } = await mount();

  for (const [name, email, now, line] of [
    ["Editor One", "editor@example.test", "editor", /^Can change this household's data/],
    ["Viewer One", "viewer@example.test", "viewer", /^Sees everything\. Can't change anything\.$/],
  ] as const) {
    await user.click(pencil(name));
    const window = box(`Edit ${name}`);
    expect(window.getByText(email)).not.toBeNull();
    expect(document.activeElement).toBe(role());
    expect(role().value).toBe(now);
    // Admin isn't one of them: that's on the Server tab only.
    expect([...role().options].map(({ textContent }) => textContent)).toEqual(["Editor", "Viewer"]);
    expect(window.getByText(line).id).toBe(role().getAttribute("aria-describedby"));
    expect(screen.queryByLabelText(/^Last day/) !== null).toBe(now === "viewer");
    expect(isOff(button("Save"))).toBe(true);
    expect(window.getByRole("button", { name: "Remove" })).not.toBeNull();
    const out = window.getByRole("button", { name: `Sign out ${name} everywhere` });
    const beside = window.getByText("On every device, in every household. They can sign in again.");
    expect(out.getAttribute("aria-describedby")).toBe(beside.parentElement!.id);
    await user.keyboard("{Escape}");
    expect(document.activeElement).toBe(pencil(name));
  }
});

test("an Admin's window says where that's changed, and has only Sign out everywhere", async () => {
  const { user } = await mount();
  await user.click(pencil("Admin Two"));
  const window = box("Edit Admin Two");

  expect(
    window.getAllByRole("button").map((each) => each.getAttribute("aria-label") ?? each.textContent),
  ).toEqual(["Close", "Sign out Admin Two everywhere"]);
  expect(screen.queryByLabelText("Role")).toBeNull();
  const link = window.getByRole("link", { name: "Server tab" });
  expect(link.getAttribute("href")).toBe("/h/known/settings/people?tab=server");

  await user.click(link);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.getByRole("tab", { name: "Server" }).getAttribute("aria-selected")).toBe("true");
  expect(document.activeElement).toBe(screen.getByRole("tab", { name: "Server" }));
});

test("two people with one name are told apart by their emails", async () => {
  const [alex, , editor, viewer] = people;
  serveUsers({
    people: [alex, { ...editor, display_name: "Pat" }, { ...viewer, display_name: "Pat" }],
  });
  mountUsers("household");
  const user = userEvent.setup();
  await screen.findAllByText("Pat");

  await user.click(button("Edit Pat, viewer@example.test"));
  expect(box("Edit Pat").getByText("viewer@example.test")).not.toBeNull();
  await user.click(button("Remove"));
  const question = box("Remove Pat?");
  expect(question.getByText("viewer@example.test")).not.toBeNull();
  await user.click(question.getByRole("button", { name: "Remove" }));
  expect(await neededTo()).toBe("This is needed to remove viewer@example.test (Pat) from Known.");
});

test("someone missing from the list sees no actions", async () => {
  serveUsers({ people: people.slice(1) });
  mountUsers("household");

  expect(await screen.findByText("Editor One")).not.toBeNull();
  await settle();
  expect(card().queryAllByRole("button")).toEqual([]);
});

test.each([
  ["Admin Two", "admin-2"],
  ["Editor One", "editor-1"],
])("signing %s out everywhere asks first, then sends one request", async (name, id) => {
  const { user, calls } = await mount();
  await user.click(pencil(name));
  await user.click(button(`Sign out ${name} everywhere`));

  const question = box(`Sign out ${name} everywhere?`);
  expect(question.getByText(/They have to sign in again on every device\./)).not.toBeNull();
  expect(document.activeElement).toBe(question.getByRole("button", { name: "Cancel" }));
  await user.keyboard("{Enter}");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(writes(calls)).toEqual([]);
  expect(document.activeElement).toBe(pencil(name));

  await signOut(user, name);
  await waitFor(() => expect(said()).toBe(`${name} is signed out everywhere.`));
  await settle();
  expect(writes(calls)).toEqual([{ method: "DELETE", path: sessionsOf(id), body: undefined }]);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(document.activeElement).toBe(pencil(name));
});

test("Remove asks first, with the cursor on Cancel", async () => {
  const { user, calls } = await mount();
  await user.click(pencil("Editor One"));
  await user.click(button("Remove"));

  const question = box("Remove Editor One?");
  expect(document.activeElement).toBe(question.getByRole("button", { name: "Cancel" }));
  await user.keyboard("{Enter}");
  await settle();

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(pencil("Editor One"));
  expect(writes(calls)).toEqual([]);
});

test("the window follows a role that changed in a refresh", async () => {
  const { user, state, readAgain } = await mount();

  state.people = with_("editor-1", { role: "admin" }, with_("admin-2", { role: "editor" }));
  await readAgain();

  await user.click(pencil("Editor One"));
  expect(screen.queryByLabelText("Role")).toBeNull();
  await user.keyboard("{Escape}");
  await user.click(pencil("Admin Two"));
  expect(role().value).toBe("editor");
});

test("a role recheck closes the window of someone who becomes an Admin, and says why", async () => {
  const { user, state, readAgain } = await mount();
  await user.click(pencil("Editor One"));

  state.people = with_("editor-1", { role: "admin" });
  await readAgain();

  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(page().getByRole("alert").textContent).toBe(
    "This person's access changed. Nothing was sent.",
  );
  expect(document.activeElement).toBe(pencil("Editor One"));
});

test("a role recheck closes a window that's no longer allowed", async () => {
  const { user, state, readAgain } = await mount();
  await user.click(pencil("Editor One"));

  state.people = with_("user-1", { role: "editor" });
  await readAgain();

  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(screen.getByText("Editor One")).not.toBeNull();
  expect(card().queryAllByRole("button")).toEqual([]);
});

test.each([
  {
    status: 409,
    code: "access_changed",
    says: "This person's role or last day has changed. Nothing was saved.",
    window: "closes",
  },
  { status: 404, code: "unknown_user", says: "That person no longer exists.", window: "closes" },
  { status: 422, code: "invalid", says: "Check the request and try again.", window: "stays open" },
  {
    status: 503,
    code: "busy_try_again",
    says: "Duckets is busy. Try again later.",
    window: "stays open",
  },
  { status: 403, code: "not_allowed", says: "You can't do that here.", window: "stays open" },
])("a Save answered $code: the window $window and the lists are read again", async (answer) => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const { user, calls } = await mount({
    handle: ({ method }) =>
      method === "PATCH" ? refusal(answer.status, answer.code) : undefined,
  });
  await change(user, "Editor One", { role: "viewer" });
  await confirmIt(user);

  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toBe(answer.says);
  await waitFor(() => {
    for (const path of listPaths) expect(reads(calls, path)).toHaveLength(2);
  });
  await settle();
  expect(editing("Editor One") !== null).toBe(answer.window === "stays open");
  expect(alert.closest("[role=dialog]")).toBe(editing("Editor One")); // else the page says it
  expect(writes(calls)).toHaveLength(1);
  expect(assign).not.toHaveBeenCalled();
  expect(window.location.pathname).toBe("/h/known/settings/people");
});

test("a Save with no answer says it may have been done, and saving again can't do harm", async () => {
  const { user, state, calls } = await mount({
    handle: ({ method }) => {
      if (method !== "PATCH" || writes(calls).length > 1) return undefined;
      state.people = with_("editor-1", { role: "viewer" }); // it was done all the same
      return lost();
    },
  });
  await change(user, "Editor One", { role: "viewer" });
  await confirmIt(user);

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets didn't get an answer, so this may have been done. Check what's shown here before you try again.",
  );
  await waitFor(() => expect(isOff(button("Save"))).toBe(false));
  await user.click(button("Save"));
  await confirmIt(user);
  await waitFor(() => expect(editing("Editor One")).toBeNull());
  expect(said()).toBe("Editor One is now a Viewer.");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(writes(calls)).toHaveLength(2);
});

test("a Save sends one request with no read just before it, and says what it did", async () => {
  const { user, calls } = await mount();
  await change(user, "Editor One", { role: "viewer", until: "2031-05-06" });
  await confirmIt(user);

  await waitFor(() =>
    expect(said()).toBe("Editor One is now a Viewer until May 6, 2031."),
  );
  await settle();
  const asked = calls.filter((call) => call.path.startsWith(peoplePath)).map((call) => call.method);
  expect(asked).toEqual(["GET", "PATCH", "GET"]);
  expect(writes(calls)[0].body).toEqual({
    was: { role: "editor", viewer_until: null },
    role: "viewer",
    viewer_until: "2031-05-06",
  });
  expect(rowOf("Editor One").getByText("Viewer until May 6, 2031")).not.toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(document.activeElement).toBe(pencil("Editor One"));
});

test("a second confirmation can't save over a newer change", async () => {
  const answers = [refusal(403, "confirm_required"), refusal(409, "access_changed")];
  const { user, calls } = await mount({
    handle: ({ method }) => (method === "PATCH" ? answers.shift() : undefined),
  });
  await change(user, "Viewer One", { until: "2031-05-06" });
  const line = await neededTo();
  await confirmIt(user);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  await settle();
  expect(await neededTo()).toBe(line);
  await confirmIt(user);

  expect((await screen.findByRole("alert")).textContent).toMatch(/Nothing was saved\.$/);
  const asked = {
    method: "PATCH",
    path: `${peoplePath}/viewer-1`,
    body: {
      was: { role: "viewer", viewer_until: "2030-01-01" },
      role: "viewer",
      viewer_until: "2031-05-06",
    },
  };
  expect(writes(calls)).toEqual([asked, asked]);
  expect(editing("Viewer One")).toBeNull();
});

test.each([
  ["Save", (user: BrowserUser) => change(user, "Editor One", { role: "viewer" })],
  ["Remove", (user: BrowserUser) => remove(user, "Editor One")],
])("leaving while confirming sends nothing (%s)", async (_what, ask) => {
  const confirming = held();
  const { user, calls, view } = await mount({
    handle: ({ path }) => (path === "/api/auth/confirm" ? confirming.answer : undefined),
  });
  await ask(user);
  await confirmIt(user);

  view.unmount();
  await act(async () => confirming.release(done()));
  await settle();

  expect(writes(calls)).toEqual([]);
});

// What the window opened with is what's sent as `was`, whatever the list says by then.
test.each([
  { how: "a role", before: { role: "editor" }, after: { role: "viewer", viewer_until: "2029-06-01" } },
  { how: "a last day added", before: { viewer_until: null }, after: { viewer_until: "2029-06-01" } },
  { how: "a last day removed", before: {}, after: { viewer_until: null } },
  { how: "a last day moved", before: {}, after: { viewer_until: "2029-06-01" } },
].flatMap((each) => [
  { ...each, when: "before Save" },
  { ...each, when: "while confirming" },
]))("$how changed by someone else $when isn't saved over", async ({ before, after, when }) => {
  const start = with_("viewer-1", before as Partial<Person>);
  const { user, state, calls, readAgain } = await mount({ people: start });
  const opened = start.find(({ id }) => id === "viewer-1")!;
  await user.click(pencil("Viewer One"));
  await user.selectOptions(role(), "viewer");
  await user.clear(until());
  await user.type(until(), "2031-05-06");
  if (when === "before Save") {
    state.people = with_("viewer-1", after as Partial<Person>, start);
    await readAgain();
    expect(until().value).toBe("2031-05-06");
  }
  await user.click(button("Save"));
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  state.people = with_("viewer-1", after as Partial<Person>, start);
  await confirmIt(user);

  expect((await screen.findByRole("alert")).textContent).toBe(
    "This person's role or last day has changed. Nothing was saved.",
  );
  expect(editing("Viewer One")).toBeNull();
  const was = { role: opened.role, viewer_until: opened.viewer_until };
  const to = { role: "viewer", viewer_until: "2031-05-06" };
  expect(writes(calls).map(({ body }) => body)).toEqual([{ was, ...to }]);

  // Opened again it starts from the change, and that can be saved over.
  await waitFor(() => expect(isOff(pencil("Viewer One"))).toBe(false));
  await user.click(pencil("Viewer One"));
  expect(until().value).toBe((after as Partial<Person>).viewer_until ?? "");
  await user.clear(until());
  await user.type(until(), "2031-05-06");
  await user.click(button("Save"));
  await confirmIt(user);
  await waitFor(() => expect(editing("Viewer One")).toBeNull());
  const now = { role: "viewer", viewer_until: (after as Partial<Person>).viewer_until };
  expect(writes(calls).at(-1)!.body).toEqual({ was: now, ...to });
  expect(screen.queryByRole("alert")).toBeNull();
});

test("a remove confirmed for a person who became an Admin sends nothing", async () => {
  const { user, state, calls } = await mount();
  await remove(user, "Editor One");
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  state.people = with_("editor-1", { role: "admin" });
  await confirmIt(user);

  expect((await screen.findByRole("alert")).textContent).toBe(
    "This person's access changed. Nothing was sent.",
  );
  expect(writes(calls)).toEqual([]);
  expect(document.activeElement).toBe(pencil("Editor One"));
});

// As when an earlier change ends just then: it cancels the list's reads, and reads it again.
test.each(["is cancelled", "ends with old rows"])(
  "a read of the list that %s during the check before a removal doesn't answer for it",
  async (how) => {
    const check = held();
    let times = 0;
    const { user, state, calls, queryClient, readAgain } = await mount({
      handle: ({ path }) => {
        if (path !== peoplePath) return undefined;
        times += 1;
        if (times === 2) return check.answer;
        return times === 3 && how !== "is cancelled" ? Response.json({ users: people }) : undefined;
      },
    });
    await remove(user, "Editor One");
    await confirmIt(user);
    await waitFor(() => expect(times).toBe(2));
    state.people = with_("editor-1", { role: "admin" });

    if (how === "is cancelled") {
      await act(() => queryClient.cancelQueries({ queryKey: peopleKey }));
    } else {
      await readAgain();
    }
    await settle();
    expect(writes(calls)).toEqual([]);

    await act(async () => check.release(Response.json({ users: state.people })));
    expect((await screen.findByRole("alert")).textContent).toBe(
      "This person's access changed. Nothing was sent.",
    );
    // The list shows how things are now.
    await waitFor(() => expect(rowOf("Editor One").getByText("Admin")).not.toBeNull());
    expect(writes(calls)).toEqual([]);
  },
);

test("someone who's no longer an Admin when a removal is checked sends nothing, and leaves", async () => {
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  let denied = false;
  const { user, calls } = await mount({
    handle: ({ path }) => {
      if (path === "/api/auth/confirm") denied = true;
      return denied && path === peoplePath ? refusal(403, "not_allowed") : undefined;
    },
  });
  await remove(user, "Editor One");
  await confirmIt(user);

  await waitFor(() => expect(load).toHaveBeenCalledWith("/h/known"));
  expect(screen.queryByText("Admin Two")).toBeNull();
  expect(writes(calls)).toEqual([]);
});

test("leaving during the check before a removal sends nothing", async () => {
  const check = held();
  let times = 0;
  const { user, calls, view } = await mount({
    handle: ({ path }) => (path === peoplePath && ++times === 2 ? check.answer : undefined),
  });
  await remove(user, "Editor One");
  await confirmIt(user);
  await waitFor(() => expect(reads(calls, peoplePath)).toHaveLength(2));

  view.unmount();
  await act(async () => check.release(Response.json({ users: people })));
  await settle();

  expect(writes(calls)).toEqual([]);
});

test("a list that can't be read before a removal says so, and nothing is sent", async () => {
  let failing = false;
  const { user, calls } = await mount({
    handle: ({ path }) => {
      if (path === "/api/auth/confirm") failing = true;
      return failing && path === peoplePath ? refusal(503, "household_busy") : undefined;
    },
  });
  await remove(user, "Editor One");
  await confirmIt(user);

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets is busy. Try again later. Nothing was sent.",
  );
  expect(writes(calls)).toEqual([]);
});

test("a removal with no connection fails at once, and isn't sent when it's back", async () => {
  const { user, calls } = await mount({ handle: goesOfflineOnceConfirmed });
  await remove(user, "Editor One");
  await confirmIt(user);

  expect(
    await screen.findByText("Duckets couldn't check this person first, so nothing was sent. Try again."),
  ).not.toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();
  const sent = reads(calls, peoplePath).length;

  act(() => onlineManager.setOnline(true));
  await waitFor(() => expect(reads(calls, peoplePath)).toHaveLength(sent + 1));
  await waitFor(() => expect(isOff(pencil("Editor One"))).toBe(false)); // it can be asked again
  await settle();
  expect(writes(calls)).toEqual([]);
});

test("someone is removed only once it's confirmed, and the cursor goes to the heading", async () => {
  const { user, calls } = await mount();
  await remove(user, "Editor One");
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(writes(calls)).toEqual([]);
  await confirmIt(user);

  await waitFor(() => expect(screen.queryByText("Editor One")).toBeNull());
  expect(said()).toBe("Removed Editor One.");
  expect(writes(calls)).toEqual([
    { method: "DELETE", path: `${peoplePath}/editor-1`, body: undefined },
  ]);
  await settle();
  expect(reads(calls, peoplePath)).toHaveLength(3); // at first, before it's sent and after
  expect(document.activeElement).toBe(heading());
});

test.each([
  ["answered, but the next read fails", () => undefined],
  ["not answered, and the next read fails", lost],
  ["refused, and the next read fails", () => refusal(503, "household_busy")],
])("after a removal that's %s, the cursor is on the heading", async (_how, answer) => {
  let failing = false;
  const { user } = await mount({
    handle: ({ method, path }) => {
      if (method === "DELETE") {
        failing = true;
        return answer();
      }
      return failing && path === peoplePath ? refusal(503, "household_busy") : undefined;
    },
  });
  await remove(user, "Editor One");
  await confirmIt(user);

  await screen.findByText(/^Duckets couldn't refresh this list\./, {}, { timeout: 3_000 });
  await settle();
  expect(screen.getByText("Editor One")).not.toBeNull(); // nothing says the row has gone
  expect(document.activeElement).toBe(heading());
});

test("a removal with no answer that was done all the same leaves the cursor on the heading", async () => {
  const { user, state } = await mount({
    handle: ({ method }) => {
      if (method !== "DELETE") return undefined;
      state.people = people.filter(({ id }) => id !== "editor-1");
      return lost();
    },
  });
  await remove(user, "Editor One");
  await confirmIt(user);

  await waitFor(() => expect(screen.queryByText("Editor One")).toBeNull());
  await settle();
  expect(page().getByRole("alert").textContent).toMatch(/^Duckets didn't get an answer/);
  expect(document.activeElement).toBe(heading());
});

test("a removed person leaves the list when the list had not loaded yet", async () => {
  const deleting = held();
  const background = held();
  let times = 0;
  const { user, state, calls, queryClient } = await mount({
    handle: ({ method, path }) => {
      if (method === "DELETE") return deleting.answer;
      return path === peoplePath && ++times === 3 ? background.answer : undefined;
    },
  });
  await remove(user, "Editor One");
  await confirmIt(user);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  let reset!: Promise<void>;
  act(() => {
    reset = queryClient.resetQueries({ queryKey: peopleKey, exact: true });
  });
  await waitFor(() => expect(reads(calls, peoplePath)).toHaveLength(3));
  state.people = people.filter(({ id }) => id !== "editor-1");
  await act(async () => deleting.release(done()));

  await waitFor(() => expect(reads(calls, peoplePath)).toHaveLength(4));
  await screen.findByText("Admin Two");
  expect(screen.queryByText("Editor One")).toBeNull();
  await act(async () => {
    background.release(Response.json({ users: people }));
    await reset;
  });
  expect(screen.queryByText("Editor One")).toBeNull();
});

test("leaving the page after signing out everywhere sends nothing more", async () => {
  const answer = held();
  const { user, calls, view } = await mount({
    handle: ({ method }) => (method === "DELETE" ? answer.answer : undefined),
  });
  await signOut(user, "Editor One");
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  const sent = calls.length;

  view.unmount();
  await act(async () => answer.release(done()));
  await settle();

  expect(calls).toHaveLength(sent);
});

test("a sign-out that fails is reported once, isn't retried, and doesn't say it worked", async () => {
  const { user, calls } = await mount({
    handle: ({ path }) =>
      path === sessionsOf("editor-1") ? refusal(503, "household_busy") : undefined,
  });
  await signOut(user, "Viewer One");
  await waitFor(() => expect(said()).toBe("Viewer One is signed out everywhere."));
  await settle();

  await signOut(user, "Editor One");
  expect((await screen.findByRole("alert")).textContent).toBe("Duckets is busy. Try again later.");
  await settle();
  expect(said()).toBe("");
  expect(writes(calls).map(({ path }) => path)).toEqual(
    ["viewer-1", "editor-1"].map(sessionsOf),
  );
  expect(reads(calls, peoplePath)).toHaveLength(3);
});

test("opening the next window clears what was said", async () => {
  const { user } = await mount();
  await signOut(user, "Editor One");
  await waitFor(() => expect(said()).toBe("Editor One is signed out everywhere."));
  await settle();

  await user.click(pencil("Viewer One"));

  expect(said()).toBe("");
});

const confirmations = [
  {
    action: "changing a role",
    ask: (user: BrowserUser) => change(user, "Editor One", { role: "viewer" }),
    line: "change editor@example.test (Editor One) from Editor to Viewer",
  },
  {
    action: "changing a role, with a last day",
    ask: (user: BrowserUser) => change(user, "Editor One", { role: "viewer", until: "2031-05-06" }),
    line: "change editor@example.test (Editor One) from Editor to Viewer until 2031-05-06",
  },
  {
    action: "changing a role that had a last day",
    ask: (user: BrowserUser) => change(user, "Viewer One", { role: "editor" }),
    line: "change viewer@example.test (Viewer One) from Viewer to Editor",
  },
  {
    action: "changing only the last day",
    ask: (user: BrowserUser) => change(user, "Viewer One", { until: "2031-05-06" }),
    line: "change the last day for viewer@example.test (Viewer One) to 2031-05-06",
  },
  {
    action: "removing the last day",
    ask: (user: BrowserUser) => change(user, "Viewer One", { until: "" }),
    line: "remove the last day for viewer@example.test (Viewer One)",
  },
  {
    action: "removing someone",
    ask: (user: BrowserUser) => remove(user, "Editor One"),
    line: "remove editor@example.test (Editor One) from Known",
  },
];

test.each(confirmations)(
  "the confirmation, and a second one, say what it's for ($action)",
  async ({ ask, line }) => {
    const { user, calls } = await mount({
      handle: (call) => (writes([call]).length ? refusal(403, "confirm_required") : undefined),
    });
    await ask(user);
    expect(await neededTo()).toBe(`This is needed to ${line}.`);
    await confirmIt(user);
    await waitFor(() => expect(writes(calls)).toHaveLength(1)); // so this is the server's own
    await settle();

    expect(await neededTo()).toBe(`This is needed to ${line}.`);
  },
);

test("a list refresh keeps a half-filled window, its text and the cursor", async () => {
  const reading = held();
  let holding = false;
  const { user, queryClient } = await mount({
    handle: ({ path }) => (holding && path === peoplePath ? reading.answer : undefined),
  });
  await user.click(pencil("Editor One"));
  await user.selectOptions(role(), "viewer");
  const day = until();
  await user.type(day, "2031-05-06");

  holding = true;
  act(() => void queryClient.refetchQueries({ queryKey: peopleKey }));
  await waitFor(() => expect(isOff(button("Save"))).toBe(true));
  await user.click(button("Save"));
  expect(screen.queryByRole("dialog", { name: "Confirm it's you" })).toBeNull();
  act(() => day.focus());
  await act(async () => reading.release(Response.json({ users: people })));
  await settle();

  expect(until()).toBe(day);
  expect(document.activeElement).toBe(day);
  expect([role().value, day.value]).toEqual(["viewer", "2031-05-06"]);
  expect(isOff(button("Save"))).toBe(false);
});

test("a list refresh keeps the pencils, which open nothing until it's done", async () => {
  const reading = held();
  let holding = false;
  const { user, queryClient } = await mount({
    handle: ({ path }) => (holding && path === peoplePath ? reading.answer : undefined),
  });
  const kept = ["Admin Two", "Editor One", "Viewer One"].map(pencil);
  act(() => kept[0].focus());

  holding = true;
  act(() => void queryClient.refetchQueries({ queryKey: peopleKey }));
  await waitFor(() => expect(kept.map(isOff)).toEqual([true, true, true]));
  expect(document.activeElement).toBe(kept[0]);
  for (const each of kept) await user.click(each);
  expect(screen.queryByRole("dialog")).toBeNull();

  await act(async () => reading.release(Response.json({ users: people })));
  await settle();
  expect(kept.map((each) => each.isConnected && !isOff(each))).toEqual([true, true, true]);
});

test("a failed list refresh keeps the window, which then sends nothing", async () => {
  let failing = false;
  const { user, calls, readAgain } = await mount({
    handle: ({ path }) =>
      failing && path === peoplePath ? refusal(503, "household_busy") : undefined,
  });
  await user.click(pencil("Editor One"));
  await user.selectOptions(role(), "viewer");

  failing = true;
  await readAgain();
  await user.click(button("Save"));
  await user.type(until(), "{Enter}");
  await user.click(button("Close"));
  await user.click(box("Save your changes?").getByRole("button", { name: "Save" }));
  await settle();

  expect(role().value).toBe("viewer");
  expect(screen.queryByRole("dialog", { name: "Confirm it's you" })).toBeNull();
  expect(writes(calls)).toEqual([]);
});

test.each([
  ["Save", "Cancel"],
  ["Save", "Escape"],
  ["Save, by Enter", "Cancel"],
  ["Save, by Enter", "Escape"],
  ["Remove", "Cancel"],
  ["Remove", "Escape"],
])("cancelling the confirmation keeps the cursor and shows no error (%s, %s)", async (asked, way) => {
  const { user, calls } = await mount();
  if (asked === "Remove") {
    await remove(user, "Editor One");
  } else {
    await user.click(pencil("Viewer One"));
    await user.clear(until());
    if (asked === "Save") await user.click(button("Save"));
    else await user.type(until(), "{Enter}");
  }
  const confirmation = within(await screen.findByRole("dialog", { name: "Confirm it's you" }));
  if (way === "Escape") await user.keyboard("{Escape}");
  else await user.click(confirmation.getByRole("button", { name: "Cancel" }));
  await settle();

  // A press on Save leaves the cursor in its field too.
  expect(document.activeElement).toBe(asked === "Remove" ? pencil("Editor One") : until());
  expect(screen.queryByRole("alert")).toBeNull();
  expect(writes(calls)).toEqual([]);
});

test.each([
  ["signing out", signOut],
  ["removing", remove],
])("while %s is under way, nothing else opens", async (_action, start) => {
  const { user, calls } = await mount({
    handle: (call) => (writes([call]).length ? new Promise<Response>(() => undefined) : undefined),
  });
  await start(user, "Editor One");
  if (start === remove) await confirmIt(user);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(document.activeElement).toBe(pencil("Editor One"));

  for (const name of ["Editor One", "Viewer One"]) {
    expect(isOff(pencil(name))).toBe(true);
    await user.click(pencil(name));
  }
  await settle();

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(writes(calls)).toHaveLength(1);
});

test("while a role is saved, its window can't be changed, closed or saved again", async () => {
  const { user, calls } = await mount({
    handle: ({ method }) =>
      method === "PATCH" ? new Promise<Response>(() => undefined) : undefined,
  });
  await user.click(pencil("Viewer One"));
  await user.clear(until());
  await user.type(until(), "2031-05-06{Enter}");
  await confirmIt(user);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(document.activeElement).toBe(until());

  await user.selectOptions(role(), "editor");
  await user.type(until(), "2032-01-01{Enter}");
  await user.keyboard("{Escape}");
  await settle();

  expect([until().readOnly, isOff(role()), isOff(button("Saving…"))]).toEqual([true, true, true]);
  expect([role().value, until().value]).toEqual(["viewer", "2031-05-06"]);
  expect(writes(calls)).toHaveLength(1);
  expect(screen.getAllByRole("dialog")).toHaveLength(1);
});

test("the cursor stays where the person has since put it", async () => {
  const answer = held();
  const { user } = await mount({
    handle: ({ method }) => (method === "DELETE" ? answer.answer : undefined),
  });
  await signOut(user, "Editor One");
  const elsewhere = pencil("Viewer One");
  act(() => elsewhere.focus());

  await act(async () => answer.release(done()));
  await settle();

  expect(document.activeElement).toBe(elsewhere);
});

test.each([
  ["2020-01-01", "The last day can't be in the past."],
  ["half", "Enter the full date, or clear it."],
])("a last day of %s is caught before it's sent", async (typed, says) => {
  const { user, calls } = await mount();
  await user.click(pencil("Viewer One"));
  if (typed === "half") {
    await user.clear(until());
    Object.defineProperty(until(), "validity", { value: { badInput: true } });
  } else {
    await user.clear(until());
    await user.type(until(), typed);
  }
  await user.click(button("Save"));

  expect(box("Edit Viewer One").getByRole("alert").textContent).toBe(says);
  expect(document.activeElement).toBe(until());
  expect(screen.queryByRole("dialog", { name: "Confirm it's you" })).toBeNull();
  expect(writes(calls)).toEqual([]);
});

test("closing with a change asks, and Discard puts the window back as it opened", async () => {
  const { user, calls } = await mount();
  await user.click(pencil("Viewer One"));
  await user.selectOptions(role(), "editor");
  // Remove and Sign out would drop what's been chosen, so they wait.
  expect(box("Edit Viewer One").queryByRole("button", { name: /^(Remove|Sign out)/ })).toBeNull();
  await user.keyboard("{Escape}");
  expect(box("Save your changes?").getByText(/You changed “Viewer One”/)).not.toBeNull();
  await user.keyboard("{Escape}");

  await user.click(button("Discard"));
  expect([role().value, until().value]).toEqual(["viewer", "2030-01-01"]);
  expect(isOff(button("Save"))).toBe(true);
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(writes(calls)).toEqual([]);
});

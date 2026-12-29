// The Server tab's windows. What was in AdminUsers.test.tsx, where it is now; its invites are in
// UsersInvites.test.tsx.
import { onlineManager, type QueryClient } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { pageNavigation } from "../../api/client";
import {
  type Account,
  accounts,
  accountsKey,
  accountsPath,
  box,
  type BrowserUser,
  button,
  card,
  confirmBox,
  confirmIt,
  done,
  heading,
  held,
  isOff,
  listPaths,
  lost,
  mountUsers,
  neededTo,
  page,
  pencil,
  peoplePath,
  reads,
  refusal,
  rowOf,
  serveUsers,
  settle,
  whileOnline,
  writes,
} from "./usersTesting";

afterEach(() => {
  onlineManager.setOnline(true);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
  sessionStorage.clear();
});

const editorPath = `${accountsPath}/editor-1`;
const withoutEditor = accounts.filter(({ id }) => id !== "editor-1");
const said = () => page().getByRole("status").textContent;
const stale = "Duckets couldn't refresh this list. It may be out of date.";
const serverError = () => refusal(500, "server_error");
const question = () => box(/^Delete account for /);

async function mount({
  at = "alone",
  ...given
}: Parameters<typeof serveUsers>[0] & { at?: "alone" | "server" } = {}) {
  const server = serveUsers(given);
  const { queryClient, view } = mountUsers(at);
  await screen.findByText("Admin Two");
  await waitFor(() => expect(isOff(pencil("Admin Two"))).toBe(false));
  return { user: userEvent.setup(), ...server, queryClient, view };
}

const readAccounts = (queryClient: QueryClient) =>
  act(() => queryClient.refetchQueries({ queryKey: accountsKey }));

async function choose(user: BrowserUser, name: string, asks: string) {
  await user.click(pencil(name));
  await user.click(box(`Edit ${name}`).getByRole("button", { name: asks }));
}

const adminQuestion = (name: string, asks: string) =>
  asks === "Make an Admin"
    ? { title: `Make ${name} an Admin?`, answer: "Make Admin" }
    : { title: `Stop ${name} being an Admin?`, answer: "Stop" };

// Makes someone an Admin or stops them being one, and answers its question.
async function changeAdmin(user: BrowserUser, name: string, asks: string) {
  await choose(user, name, asks);
  const { title, answer } = adminQuestion(name, asks);
  await user.click(box(title).getByRole("button", { name: answer }));
}

const emails: Record<string, string> = {
  "Editor One": "editor@example.test",
  "Admin Two": "admin-two@example.test",
};

async function typeToDelete(user: BrowserUser, name: string) {
  await choose(user, name, "Delete account");
  await user.type(question().getByLabelText("Type the account email"), emails[name]);
}
async function askToDelete(user: BrowserUser, name: string) {
  await typeToDelete(user, name);
  await user.keyboard("{Enter}");
}
const deleteEditor = (user: BrowserUser) => askToDelete(user, "Editor One");
const deleteAdmin = (user: BrowserUser) => askToDelete(user, "Admin Two"); // the server asks first

test("your own row has nothing to change or delete, and everyone else's has a pencil", async () => {
  await mount();

  expect(rowOf("Alex").queryAllByRole("button")).toEqual([]);
  for (const name of ["Editor One", "Admin Two", "Casey"]) expect(pencil(name)).not.toBeNull();
});

test.each([
  {
    name: "Editor One",
    email: "editor@example.test",
    says: /^Has a role in Known and Other\. An Admin can open every household on this server/,
    buttons: ["Close", "Make an Admin", "Make reset link", "Delete account"],
  },
  {
    name: "Riley",
    email: "riley@example.test",
    says: /^Has a role in Known\. An Admin can open every household on this server/,
    buttons: ["Close", "Make an Admin", "Make reset link", "Delete account"],
  },
  {
    name: "Casey",
    email: "casey@example.test",
    says: /^Can't open any household yet\. An Admin can open every household on this server/,
    buttons: ["Close", "Make an Admin", "Make reset link", "Delete account"],
  },
  {
    name: "Admin Two",
    email: "admin-two@example.test",
    says: /^Can open every household on this server, and change everything\./,
    buttons: ["Close", "Stop being an Admin", "Make reset link", "Delete account"],
  },
])("the window of $name says what they have, and what can be done", async (each) => {
  const riley = { id: "riley-1", email: "riley@example.test", display_name: "Riley" };
  const { user } = await mount({
    accounts: [...accounts, { ...riley, is_admin: false, households: ["Known"] }],
  });
  await user.click(pencil(each.name));
  const window = box(`Edit ${each.name}`);

  expect(screen.getByRole("dialog").textContent).toContain(each.email); // in parts, so it can wrap
  expect(window.getByText(each.says)).not.toBeNull();
  expect(
    window.getAllByRole("button").map((one) => one.getAttribute("aria-label") ?? one.textContent),
  ).toEqual(each.buttons);
  await user.keyboard("{Escape}");
  expect(document.activeElement).toBe(pencil(each.name));
});

// What an Admin who stops being one is left with. Their households are the ones they have a role in,
// which may not open them: a Viewer's last day can have passed, and the list doesn't say.
test.each([
  {
    how: "an older role",
    households: ["Known"],
    left: "Admin Two goes back to the role they had in Known.",
  },
  {
    how: "two households",
    households: ["Known", "Other"],
    left: "Admin Two goes back to the roles they had in Known and Other.",
  },
  {
    how: "none",
    households: [],
    left: "Admin Two can't open any household until you invite them.",
  },
])("stopping an Admin says what's left, before and after ($how)", async ({ households, left }) => {
  const { user, calls } = await mount({
    at: "server",
    accounts: accounts.map((each) => (each.id === "admin-2" ? { ...each, households } : each)),
  });
  await user.click(pencil("Admin Two"));
  expect(box("Edit Admin Two").getByText(`Without it, ${left}`)).not.toBeNull();

  await user.click(button("Stop being an Admin"));
  const asking = box("Stop Admin Two being an Admin?");
  expect(screen.getByRole("dialog").textContent).toContain("admin-two@example.test");
  expect(asking.getByText(left)).not.toBeNull();
  await user.click(asking.getByRole("button", { name: "Stop" }));
  await confirmIt(user);

  await waitFor(() => expect(said()).toBe(`Admin Two is no longer an Admin. ${left}`));
  await settle();
  expect(writes(calls)).toEqual([
    { method: "PATCH", path: `${accountsPath}/admin-2`, body: { admin: false } },
  ]);
  expect(rowOf("Admin Two").getByText(households.join(", ") || "No households")).not.toBeNull();
  expect(document.activeElement).toBe(pencil("Admin Two"));
});

test("someone made an Admin is one on the Household tab too, without loading again", async () => {
  const { user, calls } = await mount({ at: "server" });
  const households = reads(calls, "/api/households").length;
  await changeAdmin(user, "Casey", "Make an Admin");
  await confirmIt(user);

  await waitFor(() => expect(said()).toBe("Casey is now an Admin."));
  await settle();
  expect(rowOf("Casey").getByText("Every household")).not.toBeNull();
  for (const path of listPaths) expect(reads(calls, path)).toHaveLength(2);
  expect(reads(calls, "/api/households")).toHaveLength(households + 1);
  const sent = calls.length;

  await user.click(screen.getByRole("tab", { name: "Household" }));
  expect(rowOf("Casey").getByText("Admin")).not.toBeNull();
  await settle();
  expect(calls).toHaveLength(sent);
  expect(page().getByRole("status").textContent).toBe(""); // what was said was the other tab's
});

test("when the tab that isn't showing can't be read again, it says so when it's opened", async () => {
  let failing = false;
  const { user } = await mount({
    at: "server",
    handle: ({ method, path }) => {
      if (method === "PATCH") failing = true;
      return failing && path === peoplePath ? refusal(503, "household_busy") : undefined;
    },
  });
  await changeAdmin(user, "Editor One", "Make an Admin");
  await confirmIt(user);
  await waitFor(() => expect(said()).toBe("Editor One is now an Admin."));
  await waitFor(() => expect(isOff(pencil("Editor One"))).toBe(false), { timeout: 3_000 });
  expect(screen.queryByRole("alert")).toBeNull();

  await user.click(screen.getByRole("tab", { name: "Household" }));
  expect(card().getByRole("alert").textContent).toBe(stale);
  expect(rowOf("Editor One").getByText("Editor")).not.toBeNull();
});

test.each([
  [403, "not_allowed", "You can't do that here. Nothing was deleted."],
  [404, "unknown_user", "That person no longer exists. Nothing was deleted."],
  [
    409,
    "cannot_delete_self",
    "You can't delete the account you're signed in with. Nothing was deleted.",
  ],
  [503, "household_busy", "Duckets is busy. Try again later. Nothing was deleted."],
])("a delete refusal %s/%s is fixed, refreshed and not repeated", async (status, code, expected) => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const { user, calls } = await mount({
    handle: ({ method }) => (method === "DELETE" ? refusal(status, code) : undefined),
  });
  await choose(user, "Admin Two", "Delete account");
  const answer = question().getByRole("button", { name: "Delete account" });
  expect(answer).toHaveProperty("disabled", true);
  await user.type(question().getByLabelText("Type the account email"), "admin-two@example.test");
  await user.click(answer);
  expect(writes(calls)).toEqual([]);
  await confirmIt(user);

  expect((await screen.findByRole("alert")).textContent).toBe(expected);
  await settle();
  expect(writes(calls)).toHaveLength(1);
  expect(reads(calls, accountsPath)).toHaveLength(3);
  expect(window.location.pathname).toBe("/admin/users");
  expect(assign).not.toHaveBeenCalled();
});

test.each([
  ["last_admin", 409],
  ["household_unavailable", 503],
  ["server_error", 500],
  ["lost_response", 0],
])("an uncertain delete result %s says the list is current and is not repeated", async (code, status) => {
  const { user, calls } = await mount({
    handle: ({ method }) => {
      if (method !== "DELETE") return undefined;
      return code === "lost_response" ? lost() : refusal(status, code);
    },
  });
  await deleteEditor(user);

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets couldn't finish deleting this account. It may have been removed from some households. The list below is current.",
  );
  await settle();
  expect(writes(calls)).toHaveLength(1);
  expect(reads(calls, accountsPath)).toHaveLength(3);
});

test.each([
  ["household_busy", 503, "Editor One", "Make an Admin", "Duckets is busy. Try again later."],
  ["last_admin", 409, "Editor One", "Make an Admin", "Keep at least one Admin."],
  ["last_admin", 409, "Admin Two", "Stop being an Admin", "Keep at least one Admin."],
])("a refusal %s/%s of %s, %s, is fixed, refreshed and not repeated", async (...each) => {
  const [code, status, name, asks, expected] = each;
  const { user, calls } = await mount({
    handle: ({ method }) => (method === "PATCH" ? refusal(status, code) : undefined),
  });
  await changeAdmin(user, name, asks);
  await confirmIt(user);

  expect((await screen.findByRole("alert")).textContent).toBe(expected);
  await settle();
  expect(writes(calls).map(({ body }) => body)).toEqual([{ admin: asks === "Make an Admin" }]);
  expect(reads(calls, accountsPath)).toHaveLength(2);
  expect(said()).toBe("");
});

const accountsWith = (id: string, change: Partial<Account>) =>
  accounts.map((each) => (each.id === id ? { ...each, ...change } : each));

test.each([
  ["has gone", withoutEditor, "Editor One"],
  ["has another email", accountsWith("editor-1", { email: "new@example.test" }), "Editor One"],
  ["has become an Admin", accountsWith("editor-1", { is_admin: true }), "Editor One"],
  ["is no longer an Admin", accountsWith("admin-2", { is_admin: false }), "Admin Two"],
  [
    "is for someone else to delete: you're no longer an Admin",
    accountsWith("user-1", { is_admin: false }),
    "Editor One",
  ],
])("a delete answered for an account that %s sends nothing", async (_how, now, name) => {
  const { user, state, calls, refused } = await mount();
  await typeToDelete(user, name);
  state.accounts = now;
  await user.keyboard("{Enter}");

  expect((await screen.findByRole("alert")).textContent).toBe(
    "This person's access changed. Nothing was sent.",
  );
  expect(screen.queryByRole("dialog")).toBeNull();
  expect([...writes(calls), ...refused]).toEqual([]);
});

test("a delete goes on when only their name or their households have changed", async () => {
  const { user, state, calls } = await mount();
  await typeToDelete(user, "Editor One");
  state.accounts = accountsWith("editor-1", { display_name: "Editor 1", households: [] });
  await user.keyboard("{Enter}");

  await waitFor(() => expect(said()).toBe("Deleted Editor One's account."));
  expect(writes(calls)).toHaveLength(1);
});

// As when an earlier change ends just then: it cancels the list's reads, and reads it again.
test.each(["is cancelled", "ends with old rows"])(
  "a read of the list that %s during the check before a delete doesn't answer for it",
  async (how) => {
    const check = held();
    let times = 0;
    const { user, state, calls, queryClient } = await mount({
      handle: ({ path }) => {
        if (path !== accountsPath) return undefined;
        times += 1;
        if (times === 2) return check.answer;
        return times === 3 && how !== "is cancelled" ? Response.json({ users: accounts }) : undefined;
      },
    });
    await deleteEditor(user);
    await waitFor(() => expect(times).toBe(2));
    state.accounts = accounts.map((each) =>
      each.id === "editor-1" ? { ...each, email: "new@example.test" } : each,
    );

    if (how === "is cancelled") {
      await act(() => queryClient.cancelQueries({ queryKey: accountsKey }));
    } else {
      await readAccounts(queryClient);
    }
    await settle();
    expect(writes(calls)).toEqual([]);

    await act(async () => check.release(Response.json({ users: state.accounts })));
    expect((await screen.findByRole("alert")).textContent).toBe(
      "This person's access changed. Nothing was sent.",
    );
    // The list shows how things are now.
    await waitFor(() => expect(rowOf("Editor One").getByText("new@example.test")).not.toBeNull());
    expect(writes(calls)).toEqual([]);
  },
);

test("someone who's no longer an Admin when a delete is checked sends nothing, and leaves", async () => {
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  let denied = false;
  const { user, calls } = await mount({
    handle: ({ path }) =>
      denied && path === accountsPath ? refusal(403, "not_allowed") : undefined,
  });
  await typeToDelete(user, "Editor One");
  denied = true;
  await user.keyboard("{Enter}");

  await waitFor(() => expect(load).toHaveBeenCalledWith("/me/security"));
  expect(screen.queryByText("Admin Two")).toBeNull();
  expect(writes(calls)).toEqual([]);
});

test("leaving during the check before a delete sends nothing", async () => {
  const check = held();
  let times = 0;
  const { user, calls, view } = await mount({
    handle: ({ path }) => (path === accountsPath && ++times === 2 ? check.answer : undefined),
  });
  await deleteEditor(user);
  await waitFor(() => expect(times).toBe(2));

  view.unmount();
  await act(async () => check.release(Response.json({ users: accounts })));
  await settle();

  expect(writes(calls)).toEqual([]);
});

test("the delete question keeps the cursor in it, closes on Escape and gives it back", async () => {
  const { user } = await mount();
  await choose(user, "Editor One", "Delete account");

  expect(screen.getAllByRole("dialog")).toHaveLength(1); // in place of the window
  const input = question().getByLabelText("Type the account email");
  expect(document.activeElement).toBe(input);
  // The safe answer comes first.
  expect(question().getAllByRole("button").map(({ textContent }) => textContent)).toEqual([
    "Keep account",
    "Delete account",
  ]);
  await user.tab({ shift: true });
  expect(document.activeElement).toBe(button("Keep account"));
  await user.tab();
  expect(document.activeElement).toBe(input);
  await user.keyboard("{Escape}");

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(pencil("Editor One"));
});

test.each([
  ["Cancel", "a click"],
  ["Escape", "a click"],
  ["Cancel", "Enter"],
  ["Escape", "Enter"],
  // Safari doesn't focus a clicked button: the focus stays on the dialog itself.
  ["Cancel", "a click with the focus on the dialog itself"],
  ["Escape", "a click with the focus on the dialog itself"],
])("cancelling the confirmation returns the cursor to the delete question (%s, after %s)", async (way, submit) => {
  const { user, calls } = await mount();
  await choose(user, "Admin Two", "Delete account");
  const input = question().getByLabelText<HTMLInputElement>("Type the account email");
  await user.type(input, "admin-two@example.test");
  const answer = question().getByRole("button", { name: "Delete account" });
  if (submit === "Enter") {
    await user.keyboard("{Enter}");
  } else if (submit === "a click") {
    await user.click(answer);
  } else {
    act(() => screen.getByRole("dialog").focus());
    fireEvent.click(answer);
  }
  const confirmation = within(await screen.findByRole("dialog", { name: "Confirm it's you" }));

  if (way === "Escape") await user.keyboard("{Escape}");
  else await user.click(confirmation.getByRole("button", { name: "Cancel" }));

  await waitFor(() => expect(document.activeElement).toBe(input));
  expect(input.value).toBe("admin-two@example.test");
  expect(writes(calls)).toEqual([]);
});

test("with the confirmation over the delete question, Tab cycles password, Confirm, Cancel", async () => {
  const { user } = await mount();
  await deleteAdmin(user);
  const confirmation = within(await screen.findByRole("dialog", { name: "Confirm it's you" }));
  const password = confirmation.getByLabelText("Current password");
  expect(document.activeElement).toBe(password);

  for (const name of ["Confirm", "Cancel"]) {
    await user.tab();
    expect(document.activeElement).toBe(confirmation.getByRole("button", { name }));
  }
  await user.tab();
  expect(document.activeElement).toBe(password);
});

// Answers the first reads of the accounts only, so a later one stays under way.
function holdingRefresh(answered = 1) {
  let times = 0;
  return ({ path }: { path: string }) =>
    path === accountsPath && ++times > answered ? new Promise<Response>(() => undefined) : undefined;
}

async function beginRefresh(queryClient: QueryClient) {
  const row = pencil("Admin Two");
  act(() => void queryClient.refetchQueries({ queryKey: accountsKey }));
  await waitFor(() => expect(isOff(row)).toBe(true)); // so the page has drawn it
}

test("a list refresh leaves the cursor in the confirmation", async () => {
  const { user, queryClient } = await mount({ handle: holdingRefresh(2) }); // and the delete's own check
  await deleteAdmin(user);
  const confirmation = within(await screen.findByRole("dialog", { name: "Confirm it's you" }));

  // The row's pencil already waits, for the delete that's being confirmed.
  act(() => void queryClient.refetchQueries({ queryKey: accountsKey }));
  await settle();

  expect(document.activeElement).toBe(confirmation.getByLabelText("Current password"));
});

test("a list refresh leaves the cursor where it was put in the delete question", async () => {
  const { user, queryClient } = await mount({ handle: holdingRefresh() });
  await choose(user, "Editor One", "Delete account");
  await user.tab({ shift: true });
  expect(document.activeElement).toBe(button("Keep account"));

  await beginRefresh(queryClient);

  expect(document.activeElement).toBe(button("Keep account"));
});

function failingAfterFirst() {
  let times = 0;
  return ({ path }: { path: string }) =>
    path === accountsPath && ++times > 1 ? refusal(503, "household_busy") : undefined;
}

test("a delete that couldn't be checked says so in its question, which stays open", async () => {
  const { user, calls } = await mount({ handle: failingAfterFirst() });
  await deleteEditor(user);

  const alert = await question().findByRole("alert");
  expect(alert.textContent).toBe("Duckets is busy. Try again later. Nothing was sent.");
  expect(question().getByLabelText<HTMLInputElement>("Type the account email").value).toBe(
    "editor@example.test",
  );
  expect(writes(calls)).toEqual([]);
  // The page behind doesn't say it too: the check isn't a read of its list.
  expect(screen.getAllByRole("alert")).toEqual([alert]);

  await user.click(button("Keep account"));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

test.each(["left open", "closed"])(
  "a delete with no connection fails at once, and isn't sent when it's back (its question %s)",
  async (then) => {
    const { user, calls } = await mount({ handle: whileOnline });
    await typeToDelete(user, "Admin Two");
    act(() => onlineManager.setOnline(false));
    await user.keyboard("{Enter}");

    expect((await question().findByRole("alert")).textContent).toBe(
      "Duckets couldn't check this person first, so nothing was sent. Try again.",
    );
    expect(button("Keep account").disabled).toBe(false);
    if (then === "closed") {
      await user.keyboard("{Escape}");
      expect(screen.queryByRole("dialog")).toBeNull();
    }
    const sent = reads(calls, accountsPath).length;

    act(() => onlineManager.setOnline(true));
    await waitFor(() => expect(reads(calls, accountsPath)).toHaveLength(sent + 1));
    await settle();
    expect(writes(calls)).toEqual([]);
    expect(rowOf("Admin Two")).not.toBeNull();

    if (then === "closed") return;
    // What was typed is still there: it can be tried again.
    await user.click(question().getByRole("button", { name: "Delete account" }));
    await screen.findByRole("dialog", { name: "Confirm it's you" });
    expect(writes(calls)).toEqual([]);
  },
);

test("a delete whose confirmation is cancelled says nothing, and leaves its question as it was", async () => {
  const { user, calls, refused } = await mount();
  await deleteAdmin(user);
  await neededTo();
  expect(refused.map(({ method, path }) => `${method} ${path}`)).toEqual([
    `DELETE ${accountsPath}/admin-2`,
  ]);
  const sent = calls.length;
  await user.keyboard("{Escape}");
  await settle();

  expect(screen.queryByRole("alert")).toBeNull();
  expect(question().getByLabelText<HTMLInputElement>("Type the account email").value).toBe(
    "admin-two@example.test",
  );
  expect(question().getByRole<HTMLButtonElement>("button", { name: "Delete account" }).disabled).toBe(
    false,
  );
  expect(rowOf("Admin Two")).not.toBeNull();
  expect(calls).toHaveLength(sent); // nothing was deleted, so no list is read again
});

test("a list that fails behind the delete question still says so when the question doesn't", async () => {
  const { user, queryClient } = await mount({ handle: failingAfterFirst() });
  await choose(user, "Editor One", "Delete account");
  await readAccounts(queryClient);

  expect((await screen.findByRole("alert")).textContent).toBe(stale);
  expect(question().queryByRole("alert")).toBeNull();
});

test("deleting an account takes the row off both tabs, and the cursor goes to the heading", async () => {
  const { user, calls } = await mount({ at: "server" });
  await deleteEditor(user);

  await waitFor(() => expect(screen.queryByText("Editor One")).toBeNull());
  await settle();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(said()).toBe("Deleted Editor One's account.");
  expect(writes(calls)).toEqual([{ method: "DELETE", path: editorPath, body: undefined }]);
  expect(document.activeElement).toBe(heading());
  expect(screen.queryByRole("alert")).toBeNull();

  await user.click(screen.getByRole("tab", { name: "Household" }));
  expect(screen.getByText("Viewer One")).not.toBeNull();
  expect(screen.queryByText("Editor One")).toBeNull();
});

test("an account deleted though the answer was an error leaves the cursor on the heading", async () => {
  const { user, state } = await mount({
    handle: ({ method }) => {
      if (method !== "DELETE") return undefined;
      state.accounts = withoutEditor;
      return serverError();
    },
  });
  await deleteEditor(user);

  await waitFor(() => expect(screen.queryByText("Editor One")).toBeNull());
  await settle();
  expect(document.activeElement).toBe(heading());
  expect(screen.getByRole("alert").textContent).toMatch(
    /^Duckets couldn't finish deleting this account\..* The list below is current\.$/,
  );
});

test.each([
  ["worked", done],
  ["failed", serverError],
])("when a delete %s and the next read fails, the row doesn't keep the cursor", async (_how, answer) => {
  let sent = false;
  const { user } = await mount({
    handle: ({ method, path }) => {
      if (method === "DELETE") {
        sent = true;
        return answer();
      }
      return sent && path === accountsPath ? refusal(503, "household_busy") : undefined;
    },
  });
  await deleteEditor(user);

  await screen.findByText(stale, {}, { timeout: 3_000 });
  await settle();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.getByText("Editor One")).not.toBeNull();
  expect(document.activeElement).toBe(heading());
});

test("when the account had already gone, the cursor goes to the heading", async () => {
  const { user, state, calls } = await mount();
  await typeToDelete(user, "Editor One");
  state.accounts = withoutEditor;
  await user.keyboard("{Enter}");

  await screen.findByText("This person's access changed. Nothing was sent.");
  await settle();
  expect(document.activeElement).toBe(heading());
  expect(writes(calls)).toEqual([]);
});

test.each(["Keep account", "Escape"])(
  "an account that goes while its delete question is open, then %s: the cursor is on the heading",
  async (way) => {
    const { user, state, queryClient } = await mount();
    await choose(user, "Editor One", "Delete account");
    state.accounts = withoutEditor;
    await readAccounts(queryClient);
    await waitFor(() => expect(screen.queryByText("Editor One")).toBeNull());
    expect(question().getByText(/can't be undone/)).not.toBeNull();

    if (way === "Escape") await user.keyboard("{Escape}");
    else await user.click(button(way));

    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(heading());
  },
);

test.each(
  [
    { how: "goes", now: withoutEditor, cursor: heading },
    {
      how: "becomes an Admin",
      now: accountsWith("editor-1", { is_admin: true }),
      cursor: () => pencil("Editor One"),
    },
  ].flatMap((each) => ["window", "question"].map((which) => ({ ...each, which }))),
)("someone who $how in another read closes their $which, which says why", async (each) => {
  const { now, cursor, which } = each;
  const { user, state, queryClient } = await mount();
  await user.click(pencil("Editor One"));
  if (which === "question") {
    await user.click(button("Make an Admin"));
    expect(box("Make Editor One an Admin?")).not.toBeNull();
  }
  state.accounts = now;
  await readAccounts(queryClient);

  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(page().getByRole("alert").textContent).toBe(
    "This person's access changed. Nothing was sent.",
  );
  expect(document.activeElement).toBe(cursor());
});

test("a delete that failed returns the cursor to the pencil", async () => {
  const { user } = await mount({
    handle: ({ method }) => (method === "DELETE" ? serverError() : undefined),
  });
  await deleteEditor(user);

  await screen.findByText(/^Duckets couldn't finish deleting this account\./);
  await settle();
  expect(document.activeElement).toBe(pencil("Editor One"));
});

test("after a delete, a cursor moved while the list is read again stays where it was put", async () => {
  const again = held();
  let sent = false;
  const { user, calls } = await mount({
    handle: ({ method, path }) => {
      if (method === "DELETE") {
        sent = true;
        return serverError();
      }
      return sent && path === accountsPath ? again.answer : undefined;
    },
  });
  await deleteEditor(user);
  await waitFor(() => expect(reads(calls, accountsPath)).toHaveLength(3));
  const elsewhere = pencil("Admin Two");
  act(() => elsewhere.focus());

  await act(async () => again.release(Response.json({ users: withoutEditor })));
  await waitFor(() => expect(screen.queryByText("Editor One")).toBeNull());
  await settle();
  expect(document.activeElement).toBe(elsewhere);
});

test("the refresh after a delete is a new read", async () => {
  const background = held();
  let times = 0;
  const { user, calls, queryClient } = await mount({
    handle: ({ method, path }) => {
      if (method === "DELETE") return serverError();
      return path === accountsPath && ++times === 2 ? background.answer : undefined;
    },
  });
  await choose(user, "Editor One", "Delete account");
  await user.type(question().getByLabelText("Type the account email"), "editor@example.test");
  let read!: Promise<void>;
  act(() => {
    read = queryClient.refetchQueries({ queryKey: accountsKey });
  });
  await waitFor(() => expect(times).toBe(2));
  await user.click(question().getByRole("button", { name: "Delete account" }));

  await waitFor(() => expect(times).toBe(4));
  expect(writes(calls)).toHaveLength(1);
  await act(async () => {
    background.release(Response.json({ users: accounts }));
    await read;
  });
});

test("a list refresh keeps the pencils and the window, which do nothing until it's done", async () => {
  const again = held();
  let holding = false;
  const { user, calls, queryClient } = await mount({
    handle: ({ path }) => (holding && path === accountsPath ? again.answer : undefined),
  });
  await user.click(pencil("Editor One"));
  const names = ["Make an Admin", "Make reset link", "Delete account"];
  const kept = names.map(button);
  act(() => kept[0].focus());

  holding = true;
  await beginRefresh(queryClient);
  expect(document.activeElement).toBe(kept[0]);
  for (const each of kept) {
    expect([each.isConnected, isOff(each)]).toEqual([true, true]);
    await user.click(each);
  }
  await settle();
  expect(screen.getAllByRole("dialog")).toHaveLength(1);
  await user.keyboard("{Escape}");
  await user.click(pencil("Casey"));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(writes(calls)).toEqual([]);

  await act(async () => again.release(Response.json({ users: accounts })));
  await settle();
  expect(isOff(pencil("Casey"))).toBe(false);
});

test.each(["Make an Admin", "Make reset link"])(
  "while %s is under way, nothing else opens or is sent",
  async (asks) => {
    const { user, calls } = await mount({
      handle: (call) =>
        writes([call]).length ? new Promise<Response>(() => undefined) : undefined,
    });
    await (asks === "Make reset link" ? choose : changeAdmin)(user, "Editor One", asks);
    await confirmIt(user);
    await waitFor(() => expect(writes(calls)).toHaveLength(1));
    expect(document.activeElement).toBe(pencil("Editor One"));

    for (const name of ["Editor One", "Casey", "Admin Two"]) {
      expect(isOff(pencil(name))).toBe(true);
      await user.click(pencil(name));
    }
    await settle();

    expect(writes(calls)).toHaveLength(1);
    expect(screen.queryByRole("dialog")).toBeNull();
  },
);

test.each(
  [
    ["Editor One", "Make an Admin"],
    ["Admin Two", "Stop being an Admin"],
    ["Editor One", "Make reset link"],
  ].flatMap(([name, asks]) => [
    [name, asks, "Cancel"],
    [name, asks, "Escape"],
  ]),
)("cancelling the confirmation returns the cursor and shows no error (%s, %s, %s)", async (name, asks, way) => {
  const { user, calls } = await mount();
  await (asks === "Make reset link" ? choose : changeAdmin)(user, name, asks);
  const confirmation = within(await screen.findByRole("dialog", { name: "Confirm it's you" }));
  expect(screen.getAllByRole("dialog")).toHaveLength(1); // the question closed first
  const sent = calls.length;

  if (way === "Escape") await user.keyboard("{Escape}");
  else await user.click(confirmation.getByRole("button", { name: "Cancel" }));
  await settle();

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(pencil(name));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(calls).toHaveLength(sent); // nothing was done, so no list is read again
});

// Everything on this tab the server confirms, but for inviting an Admin.
const confirmed = [
  {
    action: "making an Admin",
    ask: (user: BrowserUser) => changeAdmin(user, "Editor One", "Make an Admin"),
    line: "make editor@example.test (Editor One) an Admin, who can open every household on this server",
    sends: { method: "PATCH", path: editorPath, body: { admin: true } },
  },
  {
    action: "stopping an Admin",
    ask: (user: BrowserUser) => changeAdmin(user, "Admin Two", "Stop being an Admin"),
    line: "stop admin-two@example.test (Admin Two) being an Admin",
    sends: { method: "PATCH", path: `${accountsPath}/admin-2`, body: { admin: false } },
  },
  {
    action: "resetting a sign-in",
    ask: (user: BrowserUser) => choose(user, "Editor One", "Make reset link"),
    line: "make a link that resets sign-in for editor@example.test (Editor One)",
    sends: { method: "POST", path: `${editorPath}/reset`, body: undefined },
  },
  {
    action: "deleting an Admin's account",
    ask: deleteAdmin,
    line: "delete the account for admin-two@example.test (Admin Two)",
    sends: { method: "DELETE", path: `${accountsPath}/admin-2`, body: undefined },
  },
];

test.each(confirmed)(
  "the confirmation says what it's for, and answered, the same request goes once more ($action)",
  async ({ ask, line, sends }) => {
    const { user, calls, refused } = await mount();
    await ask(user);
    expect(await neededTo()).toBe(`This is needed to ${line}.`);
    expect(refused).toEqual([sends]);
    expect(writes(calls)).toEqual([]);

    await confirmIt(user);
    await waitFor(() => expect(writes(calls)).toHaveLength(1));
    await settle();
    expect(writes(calls)).toEqual([sends]);
    expect(refused).toHaveLength(1);
    expect(confirmBox()).toBeNull();
  },
);

test("the confirmation names the account when someone becomes an Admin as they're deleted", async () => {
  let times = 0;
  const { user, state, calls } = await mount({
    handle: ({ path }) => {
      if (path !== accountsPath || ++times !== 2) return undefined;
      state.accounts = accountsWith("editor-1", { is_admin: true }); // just after the page's check
      return Response.json({ users: accounts });
    },
  });
  await deleteEditor(user);
  expect(await neededTo()).toBe(
    "This is needed to delete the account for editor@example.test (Editor One).",
  );
  expect(writes(calls)).toEqual([]);

  await confirmIt(user);
  await waitFor(() => expect(said()).toBe("Deleted Editor One's account."));
  expect(writes(calls)).toEqual([{ method: "DELETE", path: editorPath, body: undefined }]);
});

test("deleting someone who isn't an Admin opens no box", async () => {
  const { user, calls, refused } = await mount();
  await deleteEditor(user);

  await waitFor(() => expect(said()).toBe("Deleted Editor One's account."));
  expect(refused).toEqual([]);
  expect(calls.some(({ path }) => path === "/api/auth/confirm")).toBe(false);
});

test.each(confirmed)("with nothing to confirm it's sent once, and no box opens ($action)", async ({ ask, sends }) => {
  const { user, calls } = await mount({ confirmed: true });
  await ask(user);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(confirmBox()).toBeNull();
  await settle();

  expect(writes(calls)).toEqual([sends]);
  expect(calls.some(({ path }) => path === "/api/auth/confirm")).toBe(false);
});

test.each(confirmed)("leaving while confirming sends nothing ($action)", async ({ ask }) => {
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

test.each([
  {
    name: "Editor One",
    asks: "Make an Admin",
    says: ["editor@example.test", "They can open every household on this server."],
  },
  {
    name: "Admin Two",
    asks: "Stop being an Admin",
    says: ["admin-two@example.test", "Admin Two goes back to the role they had in Known."],
  },
])("$asks asks first, says who, and sends once it's answered", async ({ name, asks, says }) => {
  const { user, calls } = await mount({ confirmed: true });
  const { title, answer } = adminQuestion(name, asks);

  for (const way of ["Enter", "Escape"]) {
    await choose(user, name, asks);
    const asking = box(title);
    expect(screen.getAllByRole("dialog")).toHaveLength(1); // in place of the window
    expect(asking.getAllByText(/./, { selector: "p" }).map((each) => each.textContent)).toEqual(says);
    expect(screen.getByRole("dialog", { name: title, description: says.join(" ") })).not.toBeNull();
    expect(document.activeElement).toBe(asking.getByRole("button", { name: "Cancel" }));
    await user.keyboard(`{${way}}`);
    await settle();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(pencil(name));
    expect(writes(calls)).toEqual([]);
  }

  await choose(user, name, asks);
  await user.click(box(title).getByRole("button", { name: answer }));
  await waitFor(() => expect(said()).toMatch(/ an Admin\./));
  await settle();
  expect(writes(calls)).toHaveLength(1);
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("two people with the same name show their own emails", async () => {
  const pats = ["pat@example.test", "pat-two@example.test"].map((email) => ({
    ...accounts[3],
    id: email,
    email,
    display_name: "Pat",
  }));
  const { user } = await mount({ accounts: [...accounts.slice(0, 3), ...pats] });

  for (const { email } of pats) {
    await user.click(button(`Edit Pat, ${email}`));
    expect(screen.getByRole("dialog", { name: "Edit Pat" }).textContent).toContain(email);
    await user.click(button("Make an Admin"));
    expect(screen.getByRole("dialog", { name: "Make Pat an Admin?" }).textContent).toContain(email);
    await user.click(button("Make Admin"));
    expect(await neededTo()).toBe(
      `This is needed to make ${email} (Pat) an Admin, who can open every household on this server.`,
    );
    await user.click(button("Cancel"));
    await settle();
  }
});

test("a name that looks like another person's email comes after the real one, each on its own", async () => {
  const display_name = "pat@example.test (\u05d3\u05e0\u05d4\u2028\u2069";
  const { user } = await mount({
    accounts: accounts.map((each) => (each.id === "editor-1" ? { ...each, display_name } : each)),
  });
  const row = within(screen.getByText("editor@example.test").closest("li")!);
  await user.click(row.getByRole("button"));
  await user.click(button("Make reset link"));

  expect(await neededTo(true)).toBe(
    "This is needed to make a link that resets sign-in for \u2068editor@example.test\u2069 (\u2068pat@example.test (\u05d3\u05e0\u05d4 \u2069).",
  );
});

// The words are read once: what's sent is what they said, whatever happens on the page behind.
test("the confirmation still names what it sends after a list refresh and a second click", async () => {
  const { user, state, calls, queryClient } = await mount();
  await changeAdmin(user, "Editor One", "Make an Admin");
  const line = await neededTo();

  // Someone else makes them an Admin meanwhile, under another name.
  state.accounts = accounts.map((each) =>
    each.id === "editor-1" ? { ...each, display_name: "Renamed", is_admin: true } : each,
  );
  await readAccounts(queryClient);
  await screen.findByText("Renamed");
  fireEvent.click(pencil("Admin Two"));
  expect(await neededTo()).toBe(line);

  await confirmIt(user);
  await waitFor(() =>
    expect(writes(calls)).toEqual([{ method: "PATCH", path: editorPath, body: { admin: true } }]),
  );
  await settle();
});

test("an uncertain delete reports a refresh failure instead of calling it current", async () => {
  let sent = false;
  const { user } = await mount({
    handle: ({ method, path }) => {
      if (method === "DELETE") {
        sent = true;
        return serverError();
      }
      return sent && path === accountsPath ? refusal(503, "household_unavailable") : undefined;
    },
  });
  await deleteEditor(user);

  expect(
    await screen.findByText(
      "Duckets couldn't finish deleting this account. It may have been removed from some households. The list couldn't be refreshed.",
      {},
      { timeout: 3_000 },
    ),
  ).not.toBeNull();
});

test("offline after a lost delete response, the page doesn't call the list current", async () => {
  const { user, calls } = await mount({
    handle: ({ method }) => {
      if (method !== "DELETE") return undefined;
      onlineManager.setOnline(false);
      return lost();
    },
  });
  await deleteEditor(user);

  expect(
    await screen.findByText(
      "Duckets couldn't finish deleting this account. It may have been removed from some households. The list couldn't be refreshed.",
    ),
  ).not.toBeNull();
  expect(card().getByRole("alert").textContent).toBe(stale);
  // The first read and the check before the delete; nothing after it.
  expect(reads(calls, accountsPath)).toHaveLength(2);
});

// An Admin's is confirmed first, and the cursor comes back from there.
test.each(["Editor One", "Admin Two"])("a pending delete keeps the cursor in its question (%s)", async (name) => {
  const answer = held();
  const { user, calls } = await mount({
    handle: ({ method }) => (method === "DELETE" ? answer.answer : undefined),
  });
  await askToDelete(user, name);
  if (name === "Admin Two") await confirmIt(user);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  const dialog = screen.getByRole("dialog", { name: `Delete account for ${name}?` });

  await waitFor(() => expect(document.activeElement).toBe(dialog));
  await user.tab();
  expect(document.activeElement).toBe(dialog);
  await user.tab({ shift: true });
  expect(document.activeElement).toBe(dialog);
  await user.keyboard("{Escape}");
  expect(dialog.isConnected).toBe(true);

  await act(async () => answer.release(done()));
  await settle();
});

test("a reset link survives a same-account recheck and copies only on request", async () => {
  const writeText = vi.fn(async () => undefined);
  const { user, queryClient } = await mount();
  vi.stubGlobal("navigator", { clipboard: { writeText } });
  await choose(user, "Editor One", "Make reset link");
  await confirmIt(user);

  const dialog = within(await screen.findByRole("dialog", { name: "Reset link ready" }));
  const input = dialog.getByLabelText<HTMLInputElement>("Reset link");
  expect(document.activeElement).toBe(input);
  expect(input.value).toBe(`${window.location.origin}/reset/for-editor-1`);
  expect(dialog.getByText(/^Send this link to editor@example\.test\./).textContent).toBe(
    "Send this link to editor@example.test. It works once and expires in 24 hours. Duckets won't show it again.",
  );
  expect(writeText).not.toHaveBeenCalled();
  // On the page before it says anything, so a screen reader reads out what it then says.
  const copied = dialog.getByRole("status");
  expect(copied.textContent).toBe("");

  await user.click(dialog.getByRole("button", { name: "Copy link" }));
  expect(writeText).toHaveBeenCalledWith(input.value);
  await waitFor(() => expect(copied.textContent).toBe("Link copied."));

  await act(() => queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] }));
  expect(screen.getByRole("dialog", { name: "Reset link ready" })).not.toBeNull();
  const kept = () =>
    JSON.stringify([
      queryClient.getQueryCache().getAll().map(({ state }) => state.data),
      queryClient.getMutationCache().getAll().map(({ state }) => state),
      { ...localStorage },
      { ...sessionStorage },
      window.history.state,
      window.location.href,
    ]);
  expect(kept()).not.toContain("for-editor-1");

  act(() => input.focus());
  await user.tab({ shift: true });
  expect(document.activeElement).toBe(button("Done"));
  await user.tab();
  expect(document.activeElement).toBe(input);
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(pencil("Editor One"));
  expect(kept()).not.toContain("for-editor-1");
  expect(document.documentElement.outerHTML).not.toContain("for-editor-1");
});

test.each([
  { result: "works", says: "Link copied.", way: "Done" },
  { result: "works", says: "Link copied.", way: "Escape" },
  { result: "fails", says: "Couldn't copy. Select the link and copy it.", way: "Done" },
  { result: "fails", says: "Couldn't copy. Select the link and copy it.", way: "Escape" },
])("a link's box stays open until its copy $result, then $way closes it", async (outcome) => {
  const { result, says, way } = outcome;
  let finish!: () => void;
  const copy = new Promise<void>((resolve, reject) => {
    finish = result === "works" ? resolve : () => reject(new Error("not allowed"));
  });
  const writeText = vi.fn(() => copy);
  const { user } = await mount();
  vi.stubGlobal("navigator", { clipboard: { writeText } });
  const reset = async (name: string, asked = false) => {
    await waitFor(() => expect(isOff(pencil(name))).toBe(false));
    await choose(user, name, "Make reset link");
    if (asked) await confirmIt(user);
    return screen.findByRole("dialog", { name: "Reset link ready" });
  };

  const first = await reset("Editor One", true); // once is enough for the next one too
  const link = within(first).getByLabelText<HTMLInputElement>("Reset link");
  await user.click(button("Copy link"));
  expect(button("Copying…").disabled).toBe(true);
  // The cursor is on the link, all of it selected.
  expect(document.activeElement).toBe(link);
  expect([link.disabled, link.selectionStart, link.selectionEnd]).toEqual([
    false,
    0,
    link.value.length,
  ]);
  await user.click(button("Done"));
  await user.keyboard("{Escape}");
  await settle();

  expect(screen.getAllByRole("dialog")).toEqual([first]);
  expect(button("Done").disabled).toBe(true);
  expect(link.value).toContain("for-editor-1");
  // Tab can't take the cursor to the page behind.
  await user.tab();
  expect(document.activeElement).toBe(link);
  await user.tab({ shift: true });
  expect(document.activeElement).toBe(link);

  await act(async () => finish());
  expect(within(first).getByRole("status").textContent).toBe(says);
  expect(button("Copy link").disabled).toBe(false);
  expect(document.activeElement).toBe(link);
  expect(writeText).toHaveBeenCalledTimes(1);
  if (way === "Escape") await user.keyboard("{Escape}");
  else await user.click(button("Done"));
  expect(screen.queryByRole("dialog")).toBeNull();

  // The next link's box says nothing about the last one.
  const next = await reset("Admin Two");
  expect(within(next).getByLabelText<HTMLInputElement>("Reset link").value).toContain(
    "for-admin-2",
  );
  expect(within(next).getByRole("status").textContent).toBe("");
  expect(button("Copy link").disabled).toBe(false);
});

test("a copy that ends after its page has closed says nothing in the next link's box", async () => {
  let finish!: () => void;
  const writeText = vi.fn(() => new Promise<void>((resolve) => (finish = resolve)));
  const first = await mount();
  vi.stubGlobal("navigator", { clipboard: { writeText } });
  await choose(first.user, "Editor One", "Make reset link");
  await confirmIt(first.user);
  await screen.findByRole("dialog", { name: "Reset link ready" });
  await first.user.click(button("Copy link"));
  const late = finish;
  first.view.unmount();

  const { user } = await mount();
  await choose(user, "Admin Two", "Make reset link");
  await confirmIt(user);
  const next = within(await screen.findByRole("dialog", { name: "Reset link ready" }));
  await act(async () => late());
  await settle();

  expect(next.getByLabelText<HTMLInputElement>("Reset link").value).toContain("for-admin-2");
  expect(next.getByRole("status").textContent).toBe("");
});

test.each([
  ["another site's link", () => Response.json({ link: "//example.test/reset/x" }, { status: 201 })],
  ["a link with a backslash", () => Response.json({ link: "/reset/\\x" }, { status: 201 })],
  ["no answer", lost],
])("%s for a reset opens no box, and says to try again", async (_what, answer) => {
  const { user } = await mount({
    handle: ({ path }) => (path.endsWith("/reset") ? answer() : undefined),
  });
  await choose(user, "Editor One", "Make reset link");
  await confirmIt(user);

  // A second link does no harm: the first stops working.
  expect((await screen.findByRole("alert")).textContent).toBe("Something went wrong. Try again.");
  await settle();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(pencil("Editor One"));
});

test("a late reset-link response after unmount does not refetch or navigate", async () => {
  const answer = held();
  const { user, calls, view } = await mount({
    handle: ({ path }) => (path.endsWith("/reset") ? answer.answer : undefined),
  });
  await choose(user, "Editor One", "Make reset link");
  await confirmIt(user);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  const sent = calls.length;

  view.unmount();
  await act(async () =>
    answer.release(Response.json({ link: "/reset/late-reset-token" }, { status: 201 })),
  );
  await settle();

  expect(calls).toHaveLength(sent);
  expect(document.body.textContent).not.toContain("late-reset-token");
});

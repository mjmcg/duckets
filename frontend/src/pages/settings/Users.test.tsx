import { onlineManager } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { pageNavigation } from "../../api/client";
import {
  accountsKey,
  accountsPath,
  addresses,
  adminInvitesPath,
  button,
  card,
  heading,
  held,
  invitesPath,
  listPaths,
  mountUsers,
  page,
  people,
  peopleKey,
  peoplePath,
  reads,
  refusal,
  rowOf,
  serveUsers,
  settle,
} from "./usersTesting";

afterEach(() => {
  onlineManager.setOnline(true);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
  sessionStorage.clear();
});

const HOUSEHOLD =
  "Who can sign in to Known, and what they can do. Admins can open every household.";
const SERVER = "Everyone who can sign in to this server, in any household.";
const STALE = "Duckets couldn't refresh this list. It may be out of date.";
const tab = (name: string) => screen.getByRole("tab", { name });
const leaves = () => vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);

test.each([
  ["household", "Household", HOUSEHOLD, SERVER],
  ["server", "Server", SERVER, HOUSEHOLD],
] as const)("with a household open, %s opens %s of two tabs", async (address, open, line, other) => {
  serveUsers();
  mountUsers(address);

  expect(await screen.findByRole("heading", { name: "Users" })).not.toBeNull();
  expect(screen.getAllByRole("tab").map(({ textContent }) => textContent)).toEqual([
    "Household",
    "Server",
  ]);
  expect(tab(open).getAttribute("aria-selected")).toBe("true");
  expect(await page().findByText(line)).not.toBeNull();
  expect(page().queryByText(other)).toBeNull();
  expect(window.location.pathname + window.location.search).toBe(addresses[address]);
});

test("with no household open there's only the server's side, and no household is read", async () => {
  const { calls } = serveUsers();
  mountUsers("alone");

  expect(await screen.findByRole("heading", { name: "Users" })).not.toBeNull();
  expect(await page().findByText(SERVER)).not.toBeNull();
  await screen.findByText("Casey");
  expect(screen.queryByRole("tab")).toBeNull();
  expect(page().queryByText(HOUSEHOLD)).toBeNull();
  expect(calls.filter(({ path }) => path.includes("/access/"))).toEqual([]);
  expect(window.location.pathname).toBe("/admin/users");
});

// An Editor and a Viewer both: the server's own word for them decides nothing but the name.
test.each(
  (["household", "server", "alone"] as const).flatMap((address) => [
    [address, "editor"] as const,
    [address, "viewer"] as const,
  ]),
)("at %s, role %s is sent away with nothing read or drawn", async (address, role) => {
  const assign = leaves();
  const { calls } = serveUsers({
    isAdmin: false,
    handle: ({ path }) =>
      path === "/api/households"
        ? Response.json({ households: [{ id: "known", name: "Known", role }] })
        : undefined,
  });
  mountUsers(address);

  const to = address === "alone" ? "/me/security" : "/h/known";
  await waitFor(() => expect(assign).toHaveBeenCalledExactlyOnceWith(to));
  expect(calls.filter(({ path }) => listPaths.includes(path))).toEqual([]);
  expect(screen.queryByRole("heading", { name: "Users" })).toBeNull();
});

test.each([
  ["household", peoplePath, "/h/known"],
  ["household", invitesPath, "/h/known"],
  ["household", accountsPath, "/h/known"],
  ["household", adminInvitesPath, "/h/known"],
  ["server", accountsPath, "/h/known"],
  ["alone", accountsPath, "/me/security"],
  ["alone", adminInvitesPath, "/me/security"],
] as const)(
  "someone who stops being an Admin at %s leaves once %s says so",
  async (address, path, to) => {
    const assign = leaves();
    let denied = false;
    const { calls } = serveUsers({
      handle: (call) => (denied && call.path === path ? refusal(403, "not_allowed") : undefined),
    });
    const { queryClient } = mountUsers(address, { retry: 3, retryDelay: 0 });
    await screen.findByText("Admin Two");
    await settle();

    denied = true;
    await act(() => queryClient.refetchQueries());

    await waitFor(() => expect(assign).toHaveBeenCalledExactlyOnceWith(to));
    expect(reads(calls, path)).toHaveLength(2);
    expect(screen.queryByText("Admin Two")).toBeNull();
    expect(screen.queryByRole("heading", { name: "Users" })).toBeNull();
  },
);

test("a household that disappears loads the chooser without retrying", async () => {
  const assign = leaves();
  const { calls } = serveUsers({
    handle: ({ path }) => (path === peoplePath ? refusal(404, "unknown_household") : undefined),
  });
  mountUsers("household", { retry: 3, retryDelay: 0 });

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
  expect(reads(calls, peoplePath)).toHaveLength(1);
});

test("Household lists everyone who can open it, every Admin too, with their role", async () => {
  serveUsers();
  mountUsers("household");
  await screen.findByText("Editor One");

  const rows = card().getAllByRole("listitem");
  expect(rows.map((row) => [...row.querySelectorAll("p")].map((each) => each.textContent))).toEqual([
    ["Alex", "alex@example.test", "Admin"],
    ["Admin Two", "admin-two@example.test", "Admin"],
    ["Editor One", "editor@example.test", "Editor"],
    ["Viewer One", "viewer@example.test", "Viewer until Jan 1, 2030"],
  ]);
});

test("Server lists everyone, with an Admin tag and the households they can open", async () => {
  serveUsers();
  mountUsers("server");
  await screen.findByText("Casey");

  const rows = card().getAllByRole("listitem");
  expect(rows.map((row) => [...row.querySelectorAll("p")].map((each) => each.textContent))).toEqual([
    ["AlexAdmin", "alex@example.test", "Every household"],
    ["Editor One", "editor@example.test", "Known, Other"],
    ["Admin TwoAdmin", "admin-two@example.test", "Every household"],
    ["Casey", "casey@example.test", "No households"],
  ]);
});

test.each(["household", "server", "alone"] as const)("at %s your own row says You", async (at) => {
  serveUsers();
  mountUsers(at);
  await screen.findByText("Admin Two");

  expect(rowOf("alex@example.test").getByText("You")).not.toBeNull();
  expect(rowOf("alex@example.test").queryByRole("button")).toBeNull();
  expect(card().getAllByText("You")).toHaveLength(1);
});

test("a long email can wrap after its @ and its dots", async () => {
  const email = "a-very-long-first-name.and-a-longer-last-name@mail.example.test";
  serveUsers({ people: [people[0], { ...people[2], email }] });
  mountUsers("household");
  const shown = (await screen.findByText("Editor One")).closest("p")!.nextElementSibling!;

  expect(shown.textContent).toBe(email); // what's copied is the email as it is
  // A browser would break after a hyphen too: a part that has one is a box that stays whole.
  const whole = (part: string) => `<span class="inline-block">${part}</span>`;
  expect(shown.innerHTML.split("<wbr>")).toEqual([
    whole("a-very-long-first-name."),
    whole("and-a-longer-last-name@"),
    "mail.",
    "example.",
    "test",
  ]);
});

test.each([
  ["household", peoplePath],
  ["server", accountsPath],
] as const)("%s's list that can't be read says so, and can be tried again", async (at, path) => {
  const user = userEvent.setup();
  let failing = true;
  serveUsers({
    handle: (call) => (failing && call.path === path ? refusal(503, "household_busy") : undefined),
  });
  mountUsers(at);
  await screen.findByRole("heading", { name: "Users" });

  const alert = await card().findByRole("alert", {}, { timeout: 3_000 });
  expect(alert.textContent).toBe("Duckets can't read who can sign in.");
  expect(card().queryByRole("listitem")).toBeNull();

  failing = false;
  await user.click(card().getByRole("button", { name: "Try again" }));

  expect(await screen.findByText("Admin Two")).not.toBeNull();
  expect(card().queryByRole("alert")).toBeNull();
  expect(document.activeElement).toBe(heading()); // the button is gone
});

test.each([
  ["household", "Server", accountsPath, accountsKey],
  ["server", "Household", peoplePath, peopleKey],
] as const)(
  "from %s, a list on the other tab that can't be read again says so there",
  async (at, other, path, queryKey) => {
    const user = userEvent.setup();
    let failing = false;
    const { calls } = serveUsers({
      handle: (call) =>
        failing && call.path === path ? refusal(503, "household_busy") : undefined,
    });
    const { queryClient } = mountUsers(at);
    await screen.findByText("Admin Two");
    await settle();
    expect(reads(calls, path)).toHaveLength(1); // it's read though its tab isn't showing

    failing = true;
    await act(() => queryClient.refetchQueries({ queryKey }));
    expect(card().queryByRole("alert")).toBeNull();
    await user.click(tab(other));

    expect(card().getByRole("alert").textContent).toBe(STALE);
    expect(card().getByText("Admin Two")).not.toBeNull();
    failing = false;
    await user.click(button("Try again"));
    await waitFor(() => expect(card().queryByRole("alert")).toBeNull());
    expect(document.activeElement).toBe(heading());
  },
);

test("Try again does nothing while it's trying", async () => {
  const user = userEvent.setup();
  const again = held();
  let answers: (() => Response | Promise<Response>) | undefined;
  const { calls } = serveUsers({
    handle: ({ path }) => (path === peoplePath ? answers?.() : undefined),
  });
  const { queryClient } = mountUsers("household");
  await screen.findByText("Editor One");
  answers = () => refusal(503, "household_busy");
  await act(() => queryClient.refetchQueries({ queryKey: peopleKey }));
  answers = () => again.answer;
  const before = reads(calls, peoplePath).length;
  await user.click(await screen.findByRole("button", { name: "Try again" }));
  await user.click(await screen.findByRole("button", { name: "Trying again…" }));
  await settle();
  expect(reads(calls, peoplePath)).toHaveLength(before + 1);

  // It wasn't cancelled: its answer is what's shown.
  const answer = people.filter(({ id }) => id !== "editor-1");
  await act(async () => again.release(Response.json({ users: answer })));
  await waitFor(() => expect(screen.queryByText("Editor One")).toBeNull());
  expect(card().queryByRole("alert")).toBeNull();
  expect(reads(calls, peoplePath)).toHaveLength(before + 1);
});

test("offline, a list that waits to be read again says it may be out of date", async () => {
  serveUsers();
  const { queryClient } = mountUsers("household");
  await screen.findByText("Editor One");

  onlineManager.setOnline(false);
  await act(() => queryClient.refetchQueries({ queryKey: peopleKey }));

  expect((await card().findByRole("alert")).textContent).toBe(STALE);
  expect(within(card().getAllByRole("listitem")[2]).getByText("Editor One")).not.toBeNull();
});

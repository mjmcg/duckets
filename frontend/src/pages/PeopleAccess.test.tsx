import { QueryClient } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { pageNavigation } from "../api/client";

type Call = {
  path: string;
  method: string;
  body: Record<string, unknown> | undefined;
};

type Person = {
  id: string;
  email: string;
  display_name: string;
  role: "admin" | "editor" | "viewer";
  viewer_until: string | null;
};

const basePeople: Person[] = [
  {
    id: "user-1",
    email: "alex@example.test",
    display_name: "Alex",
    role: "admin",
    viewer_until: null,
  },
  {
    id: "admin-1",
    email: "admin-one@example.test",
    display_name: "Admin One",
    role: "admin",
    viewer_until: null,
  },
  {
    id: "editor-1",
    email: "editor@example.test",
    display_name: "Editor One",
    role: "editor",
    viewer_until: null,
  },
  {
    id: "viewer-1",
    email: "viewer@example.test",
    display_name: "Viewer One",
    role: "viewer",
    viewer_until: "2030-01-01",
  },
];

function readCall(input: RequestInfo | URL, init?: RequestInit): Call {
  return {
    path: String(input),
    method: init?.method ?? "GET",
    body: init?.body
      ? (JSON.parse(String(init.body)) as Record<string, unknown>)
      : undefined,
  };
}

function installFetch({
  me = {
    id: "user-1",
    email: "alex@example.test",
    display_name: "Alex",
    is_admin: true,
    has_password: true,
    totp_on: false,
  },
  people = basePeople,
  handle,
}: {
  me?: {
    id: string;
    email: string;
    display_name: string;
    is_admin: boolean;
    has_password: boolean;
    totp_on: boolean;
  };
  people?: Person[];
  handle?: (call: Call) => Response | Promise<Response> | undefined;
} = {}) {
  const calls: Call[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = readCall(input, init);
    calls.push(request);
    const handled = handle?.(request);
    if (handled !== undefined) return await handled;
    if (request.path === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (request.path === "/api/auth/me") return Response.json(me);
    if (request.path === "/api/households") {
      return Response.json({ households: [{ id: "known", name: "Known" }] });
    }
    if (request.path === "/api/households/known/access/users") {
      return Response.json({ users: people });
    }
    if (request.path === "/api/auth/confirm") {
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected fetch: ${request.method} ${request.path}`);
  }));
  return calls;
}

function mountPeople(
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  }),
) {
  window.history.replaceState({}, "", "/h/known/settings/people");
  const view = render(<App queryClient={queryClient} />);
  return { queryClient, view };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
  sessionStorage.clear();
});

test("the page links to the security log", async () => {
  installFetch();
  mountPeople();

  const link = await screen.findByRole("link", { name: "Security log" });
  expect(link.getAttribute("href")).toBe("/h/known/settings/log");
});

test("an Editor or a Viewer who opens the page is sent to the household's first page", async () => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const calls = installFetch({
    me: { ...adminViewer, is_admin: false },
    handle: (request) =>
      request.path === peoplePath
        ? Response.json({ error: { code: "not_allowed", message: "ignored" } }, { status: 403 })
        : undefined,
  });
  mountPeople();

  await waitFor(() => expect(assign).toHaveBeenCalledExactlyOnceWith("/h/known"));
  expect(peopleReads(calls)).toHaveLength(1);
  expect(screen.queryByRole("button", { name: "Invite person" })).toBeNull();
});

test("there is no security log link while the people load", async () => {
  installFetch({
    handle: (request) =>
      request.path === "/api/households/known/access/users"
        ? new Promise<Response>(() => undefined)
        : undefined,
  });
  mountPeople();

  expect(await screen.findByRole("heading", { name: "People & roles" })).not.toBeNull();
  expect(screen.queryByRole("link", { name: "Security log" })).toBeNull();
});

test("an Admin gets every action for an Editor and a Viewer", async () => {
  installFetch();
  mountPeople();
  await screen.findByRole("button", { name: "Invite person" });

  for (const name of ["Editor One", "Viewer One"]) {
    expect(rowButtons(name)).toEqual([
      `Change role for ${name}`,
      `Remove ${name}`,
      `Sign out ${name} everywhere`,
    ]);
  }
});

test("each row shows the email, so two people with one name can be told apart", async () => {
  const [alex, , editor, viewer] = basePeople;
  installFetch({
    people: [alex, { ...editor, display_name: "Pat" }, { ...viewer, display_name: "Pat" }],
  });
  mountPeople();

  const names = await screen.findAllByText("Pat");
  expect(names.map((name) => name.nextElementSibling?.textContent)).toEqual([
    "editor@example.test",
    "viewer@example.test",
  ]);
  const rows = names.map((name) => within(name.closest("li")!));
  expect(rows[0].getByText("Editor")).not.toBeNull();
  expect(rows[1].getByText("Viewer until 2030-01-01")).not.toBeNull();

  // The confirmation says which of them it's for.
  await userEvent.click(rows[1].getByRole("button", { name: "Remove Pat" }));
  expect(await neededTo()).toBe(
    "This is needed to remove viewer@example.test (Pat) from Known.",
  );
});

test("someone missing from the list sees no actions", async () => {
  installFetch({ me: adminViewer });
  mountPeople();

  expect(await screen.findByText("Editor One")).not.toBeNull();
  expect(screen.queryByRole("button", { name: "Invite person" })).toBeNull();
  expect(rowButtons("Editor One")).toEqual([]);
});

const adminViewer = {
  id: "admin-viewer",
  email: "admin@example.test",
  display_name: "Admin Viewer",
  is_admin: true,
  has_password: true,
  totp_on: false,
};

const peopleWithTwoAdmins: Person[] = [
  {
    id: "admin-viewer",
    email: "admin@example.test",
    display_name: "Admin Viewer",
    role: "admin",
    viewer_until: null,
  },
  {
    id: "admin-target",
    email: "admin-target@example.test",
    display_name: "Admin Target",
    role: "admin",
    viewer_until: null,
  },
  {
    id: "editor-1",
    email: "editor@example.test",
    display_name: "Editor One",
    role: "editor",
    viewer_until: null,
  },
];

function withRole(people: Person[], id: string, role: Person["role"]): Person[] {
  return people.map((person) => (person.id === id ? { ...person, role } : person));
}

function rowButtons(name: string) {
  const row = within(screen.getByRole("list")).getByText(name).closest("li");
  expect(row).not.toBeNull();
  return within(row!).queryAllByRole("button").map(({ textContent }) => textContent);
}

test("another Admin's row points management to the Duckets Admin page", async () => {
  installFetch({ me: adminViewer, people: peopleWithTwoAdmins });
  mountPeople();

  const target = (await screen.findByText("Admin Target")).closest("li");
  expect(target).not.toBeNull();
  expect(within(target!).getByText("Admin")).not.toBeNull();
  expect(
    within(target!).getByText("Admins have full access. Change this on the Duckets Admin page."),
  ).not.toBeNull();
  expect(rowButtons("Admin Target")).toEqual(["Sign out Admin Target everywhere"]);
});

test("an Admin gets no button on their own row", async () => {
  installFetch({ me: adminViewer, people: peopleWithTwoAdmins });
  mountPeople();

  await screen.findByRole("button", { name: "Sign out Editor One everywhere" });
  expect(rowButtons("Admin Viewer")).toEqual([]);
});

test("an Admin signs another Admin out everywhere with one request", async () => {
  const browserUser = userEvent.setup();
  const path = "/api/households/known/access/users/admin-target/sessions";
  const calls = installFetch({
    me: adminViewer,
    people: peopleWithTwoAdmins,
    handle: (request) =>
      request.path === path ? new Response(null, { status: 204 }) : undefined,
  });
  mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Sign out Admin Target everywhere" }),
  );

  await waitFor(() => expect(peopleReads(calls)).toHaveLength(2));
  expect(
    await screen.findByRole("button", { name: "Sign out Admin Target everywhere" }),
  ).not.toBeNull();
  expect(sessionCalls(calls)).toEqual([{ path, method: "DELETE", body: undefined }]);
  expect(screen.queryByRole("alert")).toBeNull();
});

test("the sign-out button follows a role change in a refresh", async () => {
  let people = peopleWithTwoAdmins;
  installFetch({
    me: adminViewer,
    handle: (request) =>
      request.path === "/api/households/known/access/users"
        ? Response.json({ users: people })
        : undefined,
  });
  const { queryClient } = mountPeople();
  const refreshWith = async (next: Person[]) => {
    people = next;
    await act(async () => {
      await queryClient.refetchQueries({
        queryKey: ["household", "known", "access", "users"],
      });
    });
  };
  const memberActions = (name: string) => [
    `Change role for ${name}`,
    `Remove ${name}`,
    `Sign out ${name} everywhere`,
  ];
  await screen.findByRole("button", { name: "Sign out Editor One everywhere" });
  expect(rowButtons("Editor One")).toEqual(memberActions("Editor One"));

  // The Editor becomes an Admin.
  await refreshWith(withRole(people, "editor-1", "admin"));
  await waitFor(() =>
    expect(rowButtons("Editor One")).toEqual(["Sign out Editor One everywhere"]),
  );

  // The other Admin becomes an Editor.
  await refreshWith(withRole(people, "admin-target", "editor"));
  await waitFor(() =>
    expect(rowButtons("Admin Target")).toEqual(memberActions("Admin Target")),
  );
});

test("a household that disappears loads the chooser without retrying", async () => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: {
        retry: 3,
        retryDelay: 0,
      },
    },
  });
  const calls = installFetch({
    handle: (request) => {
      if (request.path === "/api/households/known/access/users") {
        return Response.json(
          { error: { code: "unknown_household", message: "ignored" } },
          { status: 404 },
        );
      }
      return undefined;
    },
  });
  mountPeople(queryClient);

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
  expect(
    calls.filter(
      ({ path }) => path === "/api/households/known/access/users",
    ),
  ).toHaveLength(1);
});

test("a role change on the People page loads the household home", async () => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  let denied = false;
  const calls = installFetch({
    handle: (request) => {
      if (
        request.path === "/api/households/known/access/users" &&
        denied
      ) {
        return Response.json(
          { error: { code: "not_allowed", message: "ignored" } },
          { status: 403 },
        );
      }
      return undefined;
    },
  });
  const { queryClient } = mountPeople();
  await screen.findByText("Editor One");

  denied = true;
  await act(async () => {
    await queryClient.refetchQueries({
      queryKey: ["household", "known", "access", "users"],
    });
  });

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/h/known"));
  expect(
    calls.filter(
      ({ path }) => path === "/api/households/known/access/users",
    ),
  ).toHaveLength(2);
});

test("a role recheck closes invite and role drafts that are no longer allowed", async () => {
  const browserUser = userEvent.setup();
  let people = basePeople;
  installFetch({
    handle: (request) => {
      if (request.path === "/api/households/known/access/users") {
        return Response.json({ users: people });
      }
      return undefined;
    },
  });
  const { queryClient } = mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Invite person" }),
  );
  await browserUser.click(
    screen.getByRole("button", { name: "Change role for Editor One" }),
  );
  expect(
    screen.getByRole("heading", { name: "Invite someone to this household" }),
  ).not.toBeNull();
  expect(screen.getByLabelText("Role for Editor One")).not.toBeNull();

  people = basePeople.map((person) =>
    person.id === "user-1" ? { ...person, role: "editor" } : person,
  );
  await act(async () => {
    await queryClient.refetchQueries({
      queryKey: ["household", "known", "access", "users"],
    });
  });

  await waitFor(() =>
    expect(screen.queryByRole("button", { name: "Invite person" })).toBeNull(),
  );
  expect(
    screen.queryByRole("heading", { name: "Invite someone to this household" }),
  ).toBeNull();
  expect(screen.queryByLabelText("Role for Editor One")).toBeNull();
  expect(screen.getByText("Editor One")).not.toBeNull();
});

test("a role recheck closes a target that becomes an Admin", async () => {
  const browserUser = userEvent.setup();
  let people = basePeople;
  installFetch({
    handle: (request) => {
      if (request.path === "/api/households/known/access/users") {
        return Response.json({ users: people });
      }
      return undefined;
    },
  });
  const { queryClient } = mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Change role for Editor One" }),
  );
  people = basePeople.map((person) =>
    person.id === "editor-1" ? { ...person, role: "admin" } : person,
  );
  await act(async () => {
    await queryClient.refetchQueries({
      queryKey: ["household", "known", "access", "users"],
    });
  });

  await waitFor(() =>
    expect(screen.queryByLabelText("Role for Editor One")).toBeNull(),
  );
  expect(rowButtons("Editor One")).toEqual(["Sign out Editor One everywhere"]);
});

test("a 503 on the people list keeps an issued invite link", async () => {
  const browserUser = userEvent.setup();
  const token = "people-invite-token";
  const writeText = vi.fn(async () => undefined);
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  vi.stubGlobal("navigator", { clipboard: { writeText } });
  let rosterUnavailable = false;
  const calls = installFetch({
    handle: (request) => {
      if (
        request.path === "/api/households/known/access/users" &&
        rosterUnavailable
      ) {
        return Response.json(
          { error: { code: "household_busy", message: "ignored" } },
          { status: 503 },
        );
      }
      if (
        request.path === "/api/households/known/access/invites" &&
        request.method === "POST"
      ) {
        return Response.json(
          {
            id: "invite-1",
            link: `/invite/${token}`,
            expires_at: "2026-12-22T17:00:00+00:00",
          },
          { status: 201 },
        );
      }
      return undefined;
    },
  });
  const { queryClient } = mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Invite person" }),
  );
  await browserUser.type(screen.getByLabelText("Email"), "new-person@example.test");
  await browserUser.selectOptions(screen.getByLabelText("Role"), "editor");
  await browserUser.click(screen.getByRole("button", { name: "Create invite" }));
  const confirmation = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(confirmation).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(
    within(confirmation).getByRole("button", { name: "Confirm" }),
  );

  const dialog = await screen.findByRole("dialog", { name: "Invite ready" });
  const link = within(dialog).getByLabelText("Invite link") as HTMLInputElement;
  expect(document.activeElement).toBe(link);
  expect(link.value).toBe(`${window.location.origin}/invite/${token}`);
  expect(writeText).not.toHaveBeenCalled();
  const cache = JSON.stringify(
    queryClient.getQueryCache().getAll().map(({ queryKey, state }) => ({
      queryKey,
      data: state.data,
    })),
  );
  expect(cache).not.toContain(token);
  expect(JSON.stringify(localStorage)).not.toContain(token);
  expect(JSON.stringify(sessionStorage)).not.toContain(token);
  expect(JSON.stringify(window.history.state)).not.toContain(token);

  const copied = within(dialog).getByRole("status");
  expect(copied.textContent).toBe("");
  await browserUser.click(within(dialog).getByRole("button", { name: "Copy" }));
  expect(writeText).toHaveBeenCalledWith(link.value);
  await waitFor(() => expect(copied.textContent).toBe("Link copied."));

  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] });
  });
  expect(screen.getByRole("dialog", { name: "Invite ready" })).not.toBeNull();
  expect((screen.getByLabelText("Invite link") as HTMLInputElement).value).toContain(token);

  rosterUnavailable = true;
  await act(async () => {
    await queryClient.refetchQueries({
      queryKey: ["household", "known", "access", "users"],
    });
  });
  expect(assign).not.toHaveBeenCalled();
  expect(screen.getByRole("dialog", { name: "Invite ready" })).not.toBeNull();
  expect((screen.getByLabelText("Invite link") as HTMLInputElement).value).toContain(
    token,
  );

  link.focus();
  await browserUser.tab({ shift: true });
  expect(document.activeElement).toBe(
    screen.getByRole("button", { name: "Close invite" }),
  );
  await browserUser.tab();
  expect(document.activeElement).toBe(link);
  await browserUser.keyboard("{Escape}");
  expect(screen.queryByRole("dialog", { name: "Invite ready" })).toBeNull();
  expect(document.activeElement).toBe(
    screen.getByRole("button", { name: "Invite person" }),
  );
  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/households/known/access/invites" && method === "POST",
    ),
  ).toHaveLength(1);
});

test.each([
  { result: "works", says: "Link copied.", way: "Close" },
  { result: "works", says: "Link copied.", way: "Escape" },
  { result: "fails", says: "Couldn't copy. Select the link and copy it.", way: "Close" },
  { result: "fails", says: "Couldn't copy. Select the link and copy it.", way: "Escape" },
])("a link's box stays open until its copy $result, then $way closes it", async (outcome) => {
  const { result, says, way } = outcome;
  const browserUser = userEvent.setup();
  let finish!: () => void;
  const copy = new Promise<void>((resolve, reject) => {
    finish = result === "works" ? resolve : () => reject(new Error("not allowed"));
  });
  const writeText = vi.fn(() => copy);
  vi.stubGlobal("navigator", { clipboard: { writeText } });
  let invites = 0;
  installFetch({
    handle: (request) => {
      if (request.method !== "POST" || !request.path.endsWith("/access/invites")) return undefined;
      invites += 1;
      return Response.json(
        {
          id: `invite-${invites}`,
          link: `/invite/token-${invites}`,
          expires_at: "2026-12-22T17:00:00+00:00",
        },
        { status: 201 },
      );
    },
  });
  mountPeople();
  await screen.findByRole("button", { name: "Invite person" });
  const invite = async () => {
    await waitFor(() =>
      expect(button("Invite person").getAttribute("aria-disabled")).toBe("false"),
    );
    await askToInvite(browserUser, "editor");
    await confirmCurrent(browserUser);
    return screen.findByRole("dialog", { name: "Invite ready" });
  };

  const first = await invite();
  const link = within(first).getByLabelText<HTMLInputElement>("Invite link");
  await browserUser.click(within(first).getByRole("button", { name: "Copy" }));
  expect(button("Copying…").disabled).toBe(true);
  // The cursor is on the link, all of it selected.
  expect(document.activeElement).toBe(link);
  expect([link.disabled, link.selectionStart, link.selectionEnd]).toEqual([
    false,
    0,
    link.value.length,
  ]);
  await browserUser.click(button("Close invite"));
  await browserUser.keyboard("{Escape}");
  await settle();

  expect(screen.getAllByRole("dialog")).toEqual([first]);
  expect(button("Close invite").disabled).toBe(true);
  expect(link.value).toContain("token-1");
  // Tab can't take the cursor to the page behind.
  await browserUser.tab();
  expect(document.activeElement).toBe(link);
  await browserUser.tab({ shift: true });
  expect(document.activeElement).toBe(link);

  await act(async () => finish());
  expect(within(first).getByRole("status").textContent).toBe(says);
  expect(button("Copy").disabled).toBe(false);
  expect(document.activeElement).toBe(link);
  expect(writeText).toHaveBeenCalledTimes(1);
  if (way === "Escape") await browserUser.keyboard("{Escape}");
  else await browserUser.click(button("Close invite"));
  expect(screen.queryByRole("dialog")).toBeNull();

  // The next link's box says nothing about the last one.
  const next = await invite();
  expect(within(next).getByLabelText<HTMLInputElement>("Invite link").value).toContain("token-2");
  expect(within(next).getByRole("status").textContent).toBe("");
  expect(button("Copy").disabled).toBe(false);
});

test.each([
  {
    status: 409,
    code: "access_changed",
    says: "This person's role or last day has changed. Nothing was saved.",
    form: "closes",
  },
  {
    status: 404,
    code: "unknown_user",
    says: "That person no longer exists.",
    form: "closes",
  },
  { status: 422, code: "invalid", says: "Check the request and try again.", form: "stays open" },
  {
    status: 503,
    code: "busy_try_again",
    says: "Duckets is busy. Try again later.",
    form: "stays open",
  },
])("a role change answered $code: the form $form and the list is read again", async (answer) => {
  const browserUser = userEvent.setup();
  const calls = installFetch({
    handle: (request) =>
      request.method === "PATCH"
        ? Response.json(
            { error: { code: answer.code, message: "ignored" } },
            { status: answer.status },
          )
        : undefined,
  });
  mountPeople();
  await screen.findByRole("button", { name: "Invite person" });
  await askToChange(browserUser, "Editor One", "viewer");
  await confirmCurrent(browserUser);

  expect((await screen.findByRole("alert")).textContent).toBe(answer.says);
  await waitFor(() => expect(peopleReads(calls)).toHaveLength(2));
  await settle();
  expect(screen.queryByLabelText("Role for Editor One") !== null).toBe(
    answer.form === "stays open",
  );
  expect(writes(calls)).toHaveLength(1);
});

test("a role change saves with one request and no extra read before it", async () => {
  const browserUser = userEvent.setup();
  const order: string[] = [];
  const calls = installFetch({
    handle: (request) => {
      if (request.path === peoplePath) order.push("read");
      if (request.method !== "PATCH") return undefined;
      order.push("save");
      return Response.json({ id: "editor-1" });
    },
  });
  mountPeople();
  await screen.findByRole("button", { name: "Invite person" });
  await askToChange(browserUser, "Editor One", "viewer");
  await confirmCurrent(browserUser);

  await waitFor(() => expect(order).toEqual(["read", "save", "read"]));
  await waitFor(() => expect(screen.queryByLabelText("Role for Editor One")).toBeNull());
  expect(screen.queryByRole("alert")).toBeNull();
  expect(writes(calls)).toHaveLength(1);
});

test("a second confirmation can't save over a newer change", async () => {
  const browserUser = userEvent.setup();
  const answers = [
    { code: "confirm_required", status: 403 },
    { code: "access_changed", status: 409 },
  ];
  const calls = installFetch({
    handle: (request) => {
      if (request.method !== "PATCH") return undefined;
      const { code, status } = answers.shift()!;
      return Response.json({ error: { code, message: "ignored" } }, { status });
    },
  });
  mountPeople();
  await screen.findByRole("button", { name: "Invite person" });
  await askToChange(browserUser, "Viewer One", "viewer", "2031-05-06");
  const line = await neededTo();
  await confirmCurrent(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  await settle();
  expect(await neededTo()).toBe(line);
  await confirmCurrent(browserUser);

  expect((await screen.findByRole("alert")).textContent).toBe(
    "This person's role or last day has changed. Nothing was saved.",
  );
  const asked = {
    path: `${peoplePath}/viewer-1`,
    method: "PATCH",
    body: {
      was: { role: "viewer", viewer_until: "2030-01-01" },
      role: "viewer",
      viewer_until: "2031-05-06",
    },
  };
  expect(writes(calls)).toEqual([asked, asked]);
  expect(screen.queryByLabelText("Role for Viewer One")).toBeNull();
});

test("leaving while confirming a role change sends nothing", async () => {
  const browserUser = userEvent.setup();
  const confirming = deferred<Response>();
  const calls = installFetch({
    handle: (request) =>
      request.path === "/api/auth/confirm" ? confirming.promise : undefined,
  });
  const { view } = mountPeople();
  await screen.findByRole("button", { name: "Invite person" });
  await askToChange(browserUser, "Editor One", "viewer");
  await confirmCurrent(browserUser);

  view.unmount();
  await act(async () => confirming.resolve(new Response(null, { status: 204 })));
  await settle();

  expect(writes(calls)).toEqual([]);
});

test("changing an Editor to a Viewer includes the last day", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch({
    handle: (request) => {
      if (
        request.path === "/api/households/known/access/users/editor-1" &&
        request.method === "PATCH"
      ) {
        return Response.json({ id: "editor-1" });
      }
      return undefined;
    },
  });
  mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Change role for Editor One" }),
  );
  await browserUser.selectOptions(
    screen.getByLabelText("Role for Editor One"),
    "viewer",
  );
  await browserUser.type(screen.getByLabelText("Last day"), "2030-01-01");
  await browserUser.click(
    screen.getByRole("button", { name: "Save role for Editor One" }),
  );
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  await waitFor(() =>
    expect(
      calls.find(
        ({ path, method }) =>
          path === "/api/households/known/access/users/editor-1" &&
          method === "PATCH",
      )?.body,
    ).toEqual({
      was: { role: "editor", viewer_until: null },
      role: "viewer",
      viewer_until: "2030-01-01",
    }),
  );
});

test("a role refusal stays on the page with fixed text and one write", async () => {
  const browserUser = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const calls = installFetch({
    handle: (request) => {
      if (
        request.path === "/api/households/known/access/users/editor-1" &&
        request.method === "PATCH"
      ) {
        return Response.json(
          { error: { code: "not_allowed", message: "ignored server detail" } },
          { status: 403 },
        );
      }
      return undefined;
    },
  });
  mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Change role for Editor One" }),
  );
  await browserUser.selectOptions(
    screen.getByLabelText("Role for Editor One"),
    "editor",
  );
  await browserUser.click(
    screen.getByRole("button", { name: "Save role for Editor One" }),
  );
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));

  expect((await screen.findByRole("alert")).textContent).toBe("You can't do that here.");
  expect(window.location.pathname).toBe("/h/known/settings/people");
  expect(assign).not.toHaveBeenCalled();
  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/households/known/access/users/editor-1" &&
        method === "PATCH",
    ),
  ).toHaveLength(1);
});

test("a remove confirmed for a person who became an Admin sends nothing", async () => {
  const browserUser = userEvent.setup();
  let people = basePeople;
  const calls = installFetch({
    handle: (request) => {
      if (request.path === "/api/households/known/access/users") {
        return Response.json({ users: people });
      }
      if (
        request.path === "/api/households/known/access/users/editor-1" &&
        request.method === "DELETE"
      ) {
        return new Response(null, { status: 204 });
      }
      return undefined;
    },
  });
  mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Remove Editor One" }),
  );
  const confirmation = await screen.findByRole("dialog", {
    name: "Confirm it's you",
  });
  people = basePeople.map((person) =>
    person.id === "editor-1" ? { ...person, role: "admin" } : person,
  );
  await browserUser.type(
    within(confirmation).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(
    within(confirmation).getByRole("button", { name: "Confirm" }),
  );

  expect((await screen.findByRole("alert")).textContent).toBe(
    "This person's access changed. Nothing was sent.",
  );
  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/households/known/access/users/editor-1" &&
        method === "DELETE",
    ),
  ).toHaveLength(0);
});

test("leaving during the check before a removal sends nothing", async () => {
  const browserUser = userEvent.setup();
  const check = deferred<Response>();
  let reads = 0;
  const calls = installFetch({
    handle: (request) => {
      if (request.path === peoplePath) {
        reads += 1;
        return reads === 2 ? check.promise : undefined;
      }
      return undefined;
    },
  });
  const { view } = mountPeople();

  await browserUser.click(await screen.findByRole("button", { name: "Remove Editor One" }));
  await confirmCurrent(browserUser);
  await waitFor(() => expect(reads).toBe(2));

  view.unmount();
  await act(async () => check.resolve(Response.json({ users: basePeople })));
  await settle();

  expect(writes(calls)).toEqual([]);
});

test("removes a person only after confirmation and refreshes the list", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch({
    handle: (request) => {
      if (
        request.path === "/api/households/known/access/users/editor-1" &&
        request.method === "DELETE"
      ) {
        return new Response(null, { status: 204 });
      }
      return undefined;
    },
  });
  mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Remove Editor One" }),
  );
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/households/known/access/users/editor-1" &&
        method === "DELETE",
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
        ({ path, method }) =>
          path === "/api/households/known/access/users/editor-1" &&
          method === "DELETE",
      ),
    ).toHaveLength(1),
  );
  expect(
    calls.filter(
      ({ path }) => path === "/api/households/known/access/users",
    ),
  ).toHaveLength(3);
});

test("a removed person leaves the list when the list had not loaded yet", async () => {
  const browserUser = userEvent.setup();
  let roster = basePeople;
  let rosterReads = 0;
  let resolveDelete!: (response: Response) => void;
  const deleteWrite = new Promise<Response>((resolve) => {
    resolveDelete = resolve;
  });
  let resolveBackground!: (response: Response) => void;
  const backgroundRead = new Promise<Response>((resolve) => {
    resolveBackground = resolve;
  });
  const calls = installFetch({
    handle: (request) => {
      if (request.path === "/api/households/known/access/users") {
        rosterReads += 1;
        return rosterReads === 3
          ? backgroundRead
          : Response.json({ users: roster });
      }
      if (
        request.path === "/api/households/known/access/users/editor-1" &&
        request.method === "DELETE"
      ) {
        return deleteWrite;
      }
      return undefined;
    },
  });
  const { queryClient } = mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Remove Editor One" }),
  );
  await confirmCurrent(browserUser);
  await waitFor(() =>
    expect(
      calls.filter(
        ({ path, method }) =>
          path === "/api/households/known/access/users/editor-1" &&
          method === "DELETE",
      ),
    ).toHaveLength(1),
  );
  const resetRead = queryClient.resetQueries({
    queryKey: ["household", "known", "access", "users"],
    exact: true,
  });
  await waitFor(() => expect(rosterReads).toBe(3));
  roster = basePeople.filter(({ id }) => id !== "editor-1");
  resolveDelete(new Response(null, { status: 204 }));

  try {
    await waitFor(() => expect(rosterReads).toBe(4));
    expect(screen.queryByText("Editor One")).toBeNull();
  } finally {
    resolveBackground(Response.json({ users: basePeople }));
    await resetRead;
  }
});

const signOutEverywhereRequest: Call = {
  path: "/api/households/known/access/users/editor-1/sessions",
  method: "DELETE",
  body: undefined,
};

function sessionCalls(calls: Call[]) {
  return calls.filter(({ path }) => path.includes("/sessions"));
}

function peopleReads(calls: Call[]) {
  return calls.filter(({ path }) => path === "/api/households/known/access/users");
}

test("signing out everywhere sends one request", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch({
    handle: (request) =>
      request.path === signOutEverywhereRequest.path
        ? new Response(null, { status: 204 })
        : undefined,
  });
  mountPeople();

  const signOut = await screen.findByRole("button", { name: "Sign out Editor One everywhere" });
  // Beside the button it explains, and read out with it.
  const explains = within(signOut.closest("li")!).getByText(
    "This signs them out of every household.",
  );
  expect(signOut.getAttribute("aria-describedby")).toBe(explains.id);
  await browserUser.click(signOut);

  await waitFor(() => expect(peopleReads(calls)).toHaveLength(2));
  expect(
    await screen.findByRole("button", { name: "Sign out Editor One everywhere" }),
  ).not.toBeNull();
  expect(sessionCalls(calls)).toEqual([signOutEverywhereRequest]);
  expect(screen.queryByRole("alert")).toBeNull();
});

test("leaving the page after signing out everywhere sends nothing more", async () => {
  const browserUser = userEvent.setup();
  let resolveWrite!: (response: Response) => void;
  const write = new Promise<Response>((resolve) => {
    resolveWrite = resolve;
  });
  const calls = installFetch({
    handle: (request) =>
      request.path === signOutEverywhereRequest.path ? write : undefined,
  });
  const { view } = mountPeople();

  await browserUser.click(
    await screen.findByRole("button", {
      name: "Sign out Editor One everywhere",
    }),
  );
  await waitFor(() =>
    expect(sessionCalls(calls)).toEqual([signOutEverywhereRequest]),
  );
  const sent = calls.length;

  view.unmount();
  await act(async () => {
    resolveWrite(new Response(null, { status: 204 }));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

  expect(calls).toHaveLength(sent);
});

test("a busy household is reported and signing out everywhere isn't retried", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch({
    handle: (request) =>
      request.path === signOutEverywhereRequest.path
        ? Response.json(
            { error: { code: "household_busy", message: "ignored" } },
            { status: 503 },
          )
        : undefined,
  });
  mountPeople();

  await browserUser.click(
    await screen.findByRole("button", {
      name: "Sign out Editor One everywhere",
    }),
  );

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets is busy. Try again later.",
  );
  await waitFor(() => expect(peopleReads(calls)).toHaveLength(2));
  expect(
    await screen.findByRole("button", { name: "Sign out Editor One everywhere" }),
  ).not.toBeNull();
  expect(sessionCalls(calls)).toEqual([signOutEverywhereRequest]);
});

test("a late invite response after unmount never mounts or refetches from the old page", async () => {
  const browserUser = userEvent.setup();
  let resolveWrite!: (response: Response) => void;
  const write = new Promise<Response>((resolve) => {
    resolveWrite = resolve;
  });
  const calls = installFetch({
    handle: (request) => {
      if (
        request.path === "/api/households/known/access/invites" &&
        request.method === "POST"
      ) {
        return write;
      }
      return undefined;
    },
  });
  const { view } = mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Invite person" }),
  );
  await browserUser.type(screen.getByLabelText("Email"), "late@example.test");
  await browserUser.click(screen.getByRole("button", { name: "Create invite" }));
  await confirmCurrent(browserUser);
  await waitFor(() =>
    expect(
      calls.filter(
        ({ path, method }) =>
          path === "/api/households/known/access/invites" &&
          method === "POST",
      ),
    ).toHaveLength(1),
  );
  const listReads = calls.filter(
    ({ path, method }) =>
      path === "/api/households/known/access/users" && method === "GET",
  ).length;

  view.unmount();
  await act(async () => {
    resolveWrite(
      Response.json(
        {
          id: "late-invite",
          link: "/invite/late-invite-token",
          expires_at: "2026-12-22T17:00:00+00:00",
        },
        { status: 201 },
      ),
    );
    await Promise.resolve();
  });

  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/households/known/access/users" && method === "GET",
    ).length,
  ).toBe(listReads);
  expect(screen.queryByRole("dialog", { name: "Invite ready" })).toBeNull();
});

async function confirmCurrent(browserUser: ReturnType<typeof userEvent.setup>) {
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(
    within(dialog).getByRole("button", { name: "Confirm" }),
  );
}

type BrowserUser = ReturnType<typeof userEvent.setup>;

const peoplePath = "/api/households/known/access/users";
const peopleKey = ["household", "known", "access", "users"];
const saysSignedOut = /is signed out everywhere\./;

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

// Long enough for anything that's going to be drawn to be drawn.
function settle() {
  return act(() => new Promise<void>((resolve) => setTimeout(resolve, 10)));
}

function button(name: string) {
  return screen.getByRole<HTMLButtonElement>("button", { name });
}

function writes(calls: Call[]) {
  return calls.filter(({ path, method }) => method !== "GET" && path !== "/api/auth/confirm");
}

// Answers reads until `hold()`, which starts a refresh and leaves it unanswered until `release()`.
function refreshablePeople() {
  const held = deferred<Response>();
  let holding = false;
  const calls = installFetch({
    handle: (request) =>
      holding && request.path === peoplePath ? held.promise : undefined,
  });
  return {
    calls,
    hold: async (queryClient: QueryClient) => {
      holding = true;
      act(() => {
        void queryClient.refetchQueries({ queryKey: peopleKey });
      });
      await waitFor(() =>
        expect(button("Invite person").getAttribute("aria-disabled")).toBe("true"),
      );
    },
    release: async () => {
      await act(async () => held.resolve(Response.json({ users: basePeople })));
      await settle();
    },
  };
}

async function neededTo() {
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  const line = within(dialog).getByText(/^This is needed to/).textContent;
  return line?.replace(/[\u2068\u2069]/g, ""); // the invisible marks around each name
}

async function askToInvite(browserUser: BrowserUser, role: string, until?: string) {
  await browserUser.click(button("Invite person"));
  await browserUser.type(screen.getByLabelText("Email"), "sam@example.test");
  await browserUser.selectOptions(screen.getByLabelText("Role"), role);
  if (until) await browserUser.type(screen.getByLabelText("Last day"), until);
  await browserUser.click(button("Create invite"));
}

async function askToChange(browserUser: BrowserUser, name: string, role: string, until?: string) {
  await browserUser.click(button(`Change role for ${name}`));
  await browserUser.selectOptions(screen.getByLabelText(`Role for ${name}`), role);
  if (until !== undefined) {
    const field = screen.getByLabelText("Last day");
    await browserUser.clear(field);
    if (until) await browserUser.type(field, until);
  }
  await browserUser.click(button(`Save role for ${name}`));
}

const confirmations = [
  {
    action: "inviting an Editor",
    ask: (browserUser: BrowserUser) => askToInvite(browserUser, "editor"),
    line: "This is needed to invite sam@example.test to Known as an Editor.",
  },
  {
    action: "inviting a Viewer",
    ask: (browserUser: BrowserUser) => askToInvite(browserUser, "viewer"),
    line: "This is needed to invite sam@example.test to Known as a Viewer.",
  },
  {
    action: "inviting a Viewer with a last day",
    ask: (browserUser: BrowserUser) => askToInvite(browserUser, "viewer", "2031-05-06"),
    line: "This is needed to invite sam@example.test to Known as a Viewer until 2031-05-06.",
  },
  {
    action: "changing a role",
    ask: (browserUser: BrowserUser) => askToChange(browserUser, "Editor One", "viewer"),
    line: "This is needed to change editor@example.test (Editor One) from Editor to Viewer.",
  },
  {
    action: "changing a role, with a last day",
    ask: (browserUser: BrowserUser) =>
      askToChange(browserUser, "Editor One", "viewer", "2031-05-06"),
    line: "This is needed to change editor@example.test (Editor One) from Editor to Viewer until 2031-05-06.",
  },
  {
    action: "changing a role that had a last day",
    ask: (browserUser: BrowserUser) => askToChange(browserUser, "Viewer One", "editor"),
    line: "This is needed to change viewer@example.test (Viewer One) from Viewer to Editor.",
  },
  {
    action: "changing only the last day",
    ask: (browserUser: BrowserUser) =>
      askToChange(browserUser, "Viewer One", "viewer", "2031-05-06"),
    line: "This is needed to change the last day for viewer@example.test (Viewer One) to 2031-05-06.",
  },
  {
    action: "removing the last day",
    ask: (browserUser: BrowserUser) => askToChange(browserUser, "Viewer One", "viewer", ""),
    line: "This is needed to remove the last day for viewer@example.test (Viewer One).",
  },
  {
    action: "saving a Viewer as they were",
    ask: (browserUser: BrowserUser) => askToChange(browserUser, "Viewer One", "viewer"),
    line: "This is needed to change viewer@example.test (Viewer One) from Viewer to Viewer until 2030-01-01.",
  },
  {
    action: "removing someone",
    ask: (browserUser: BrowserUser) => browserUser.click(button("Remove Editor One")),
    line: "This is needed to remove editor@example.test (Editor One) from Known.",
  },
];

test.each(confirmations)("the confirmation says what it's for ($action)", async ({ ask, line }) => {
  const browserUser = userEvent.setup();
  installFetch();
  mountPeople();
  await screen.findByRole("button", { name: "Invite person" });

  await ask(browserUser);

  expect(await neededTo()).toBe(line);
});

test.each(confirmations)("a second confirmation says the same ($action)", async ({ ask, line }) => {
  const browserUser = userEvent.setup();
  const calls = installFetch({
    handle: (request) =>
      writes([request]).length > 0
        ? Response.json(
            { error: { code: "confirm_required", message: "ignored" } },
            { status: 403 },
          )
        : undefined,
  });
  mountPeople();
  await screen.findByRole("button", { name: "Invite person" });

  await ask(browserUser);
  await confirmCurrent(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  await settle();

  expect(await neededTo()).toBe(line);
});

test("what a role change started from is what the form opened with, not the list now", async () => {
  const browserUser = userEvent.setup();
  let people = basePeople;
  const calls = installFetch({
    handle: (request) => {
      if (request.path === peoplePath) return Response.json({ users: people });
      if (request.method === "PATCH") return new Response(null, { status: 204 });
      return undefined;
    },
  });
  const { queryClient } = mountPeople();
  await browserUser.click(
    await screen.findByRole("button", { name: "Change role for Editor One" }),
  );
  await browserUser.selectOptions(screen.getByLabelText("Role for Editor One"), "viewer");
  await browserUser.type(screen.getByLabelText("Last day"), "2031-05-06");

  people = basePeople.map((person) =>
    person.id === "editor-1" ? { ...person, role: "viewer", viewer_until: "2029-06-01" } : person,
  );
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: peopleKey });
  });
  expect(await screen.findByText("Viewer until 2029-06-01")).not.toBeNull();
  await browserUser.click(button("Save role for Editor One"));
  expect(await neededTo()).toBe(
    "This is needed to change editor@example.test (Editor One) from Editor to Viewer until 2031-05-06.",
  );
  await confirmCurrent(browserUser);

  await waitFor(() =>
    expect(writes(calls).map(({ body }) => body)).toEqual([
      {
        was: { role: "editor", viewer_until: null },
        role: "viewer",
        viewer_until: "2031-05-06",
      },
    ]),
  );
});

function withEnd(viewer_until: string | null): Person[] {
  return basePeople.map((person) =>
    person.id === "viewer-1" ? { ...person, viewer_until } : person,
  );
}

test.each(
  [
    { change: "added", before: null, after: "2029-06-01" },
    { change: "removed", before: "2030-01-01", after: null },
    { change: "moved", before: "2030-01-01", after: "2029-06-01" },
  ].flatMap((each) => [
    { ...each, when: "before Save" },
    { ...each, when: "while confirming" },
  ]),
)(
  "a last day someone else $change $when isn't saved over, and the form then shows it",
  async ({ before, after, when }) => {
    const browserUser = userEvent.setup();
    let people = withEnd(before);
    const calls = installFetch({
      handle: (request) => {
        if (request.path === peoplePath) return Response.json({ users: people });
        if (request.method !== "PATCH") return undefined;
        // As the server does: `was` must be how the person is now.
        const { role, viewer_until } = people.find(({ id }) => id === "viewer-1")!;
        return JSON.stringify(request.body?.was) === JSON.stringify({ role, viewer_until })
          ? new Response(null, { status: 204 })
          : Response.json(
              { error: { code: "access_changed", message: "ignored" } },
              { status: 409 },
            );
      },
    });
    const { queryClient } = mountPeople();
    await browserUser.click(
      await screen.findByRole("button", { name: "Change role for Viewer One" }),
    );
    if (when === "before Save") {
      people = withEnd(after);
      await act(async () => {
        await queryClient.refetchQueries({ queryKey: peopleKey });
      });
    }
    await browserUser.click(button("Save role for Viewer One"));
    await screen.findByRole("dialog", { name: "Confirm it's you" });
    people = withEnd(after);
    await confirmCurrent(browserUser);

    expect((await screen.findByRole("alert")).textContent).toBe(
      "This person's role or last day has changed. Nothing was saved.",
    );
    expect(screen.queryByLabelText("Role for Viewer One")).toBeNull();
    await waitFor(() =>
      expect(button("Change role for Viewer One").getAttribute("aria-disabled")).toBe("false"),
    );

    // Opened again, the form starts from the new date, and that can be saved.
    await browserUser.click(button("Change role for Viewer One"));
    expect(screen.getByLabelText<HTMLInputElement>("Last day").value).toBe(after ?? "");
    await browserUser.click(button("Save role for Viewer One"));
    await confirmCurrent(browserUser);
    await waitFor(() =>
      expect(writes(calls).map(({ body }) => body)).toEqual(
        [before, after].map((viewer_until) => ({
          was: { role: "viewer", viewer_until },
          role: "viewer",
          viewer_until,
        })),
      ),
    );
    await settle();
    expect(screen.queryByRole("alert")).toBeNull();
  },
);

test("a list refresh keeps a half-filled invite form, its text and the cursor", async () => {
  const browserUser = userEvent.setup();
  const read = refreshablePeople();
  const { queryClient } = mountPeople();
  await browserUser.click(await screen.findByRole("button", { name: "Invite person" }));
  const email = screen.getByLabelText<HTMLInputElement>("Email");
  await browserUser.type(email, "half@exam");

  await read.hold(queryClient);
  expect(screen.queryByLabelText("Email")).toBe(email);
  await browserUser.keyboard("ple");
  expect(document.activeElement).toBe(email);
  await read.release();

  expect(screen.getByLabelText("Email")).toBe(email);
  expect(document.activeElement).toBe(email);
  expect(email.value).toBe("half@example");
});

test("a list refresh keeps a half-filled role form, its text and the cursor", async () => {
  const browserUser = userEvent.setup();
  const read = refreshablePeople();
  const { queryClient } = mountPeople();
  await browserUser.click(
    await screen.findByRole("button", { name: "Change role for Editor One" }),
  );
  const role = screen.getByLabelText<HTMLSelectElement>("Role for Editor One");
  await browserUser.selectOptions(role, "viewer");
  const until = screen.getByLabelText<HTMLInputElement>("Last day");
  await browserUser.type(until, "2031-05-06");

  await read.hold(queryClient);
  expect(screen.queryByLabelText("Last day")).toBe(until);
  expect(document.activeElement).toBe(until);
  await read.release();

  expect(screen.getByLabelText("Last day")).toBe(until);
  expect(document.activeElement).toBe(until);
  expect(until.value).toBe("2031-05-06");
  expect(role.value).toBe("viewer");
});

test("a list refresh keeps the row buttons, which send nothing until it's done", async () => {
  const browserUser = userEvent.setup();
  const read = refreshablePeople();
  const { queryClient } = mountPeople();
  await screen.findByRole("button", { name: "Invite person" });
  const row = [
    "Change role for Editor One",
    "Remove Editor One",
    "Sign out Editor One everywhere",
  ].map(button);
  act(() => row[0].focus());

  await read.hold(queryClient);
  expect(document.activeElement).toBe(row[0]);
  for (const kept of row) {
    expect(kept.isConnected).toBe(true);
    expect(kept.getAttribute("aria-disabled")).toBe("true");
    await browserUser.click(kept);
  }
  await settle();

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByLabelText("Role for Editor One")).toBeNull();
  expect(writes(read.calls)).toEqual([]);
  await read.release();
  expect(row.map((kept) => kept.getAttribute("aria-disabled"))).toEqual([
    "false",
    "false",
    "false",
  ]);
});

test("a failed list refresh keeps the forms but sends nothing", async () => {
  const browserUser = userEvent.setup();
  let failing = false;
  const calls = installFetch({
    handle: (request) =>
      failing && request.path === peoplePath
        ? Response.json(
            { error: { code: "household_busy", message: "ignored" } },
            { status: 503 },
          )
        : undefined,
  });
  const { queryClient } = mountPeople(
    new QueryClient({ defaultOptions: { queries: { retry: false, retryDelay: 0 } } }),
  );
  await browserUser.click(await screen.findByRole("button", { name: "Invite person" }));
  await browserUser.type(screen.getByLabelText("Email"), "new@example.test");
  await browserUser.click(button("Change role for Editor One"));

  failing = true;
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: peopleKey });
  });
  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets is busy. Try again later.",
  );

  expect(screen.getByLabelText<HTMLInputElement>("Email").value).toBe("new@example.test");
  expect(screen.getByLabelText("Role for Editor One")).not.toBeNull();
  for (const name of ["Create invite", "Save role for Editor One"]) {
    expect(button(name).getAttribute("aria-disabled")).toBe("true");
    await browserUser.click(button(name));
  }
  await browserUser.type(screen.getByLabelText("Email"), "{Enter}");
  await settle();

  expect(screen.getByLabelText<HTMLInputElement>("Email").value).toBe("new@example.test");
  expect(screen.getByLabelText("Role for Editor One")).not.toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(writes(calls)).toEqual([]);
});

test("signing out everywhere says it worked and keeps the cursor on the button", async () => {
  const browserUser = userEvent.setup();
  const first = deferred<Response>();
  const second = deferred<Response>();
  installFetch({
    handle: (request) => {
      if (request.path === signOutEverywhereRequest.path) return first.promise;
      if (request.path === `${peoplePath}/viewer-1/sessions`) return second.promise;
      return undefined;
    },
  });
  mountPeople();
  const member = await screen.findByRole("button", {
    name: "Sign out Editor One everywhere",
  });
  const regions = screen.getAllByRole("status");

  await browserUser.click(member);
  expect(screen.queryByText(saysSignedOut)).toBeNull();
  await act(async () => first.resolve(new Response(null, { status: 204 })));

  const message = await screen.findByText("Editor One is signed out everywhere.");
  expect(regions).toContain(message.closest('[role="status"]'));
  await settle();
  expect(document.activeElement).toBe(member);

  await browserUser.click(button("Sign out Viewer One everywhere"));
  expect(screen.queryByText(saysSignedOut)).toBeNull();
  await act(async () => second.resolve(new Response(null, { status: 204 })));
  expect(await screen.findByText("Viewer One is signed out everywhere.")).not.toBeNull();
});

test("a failed sign-out says nothing worked", async () => {
  const browserUser = userEvent.setup();
  installFetch({
    handle: (request) => {
      if (request.path === `${peoplePath}/viewer-1/sessions`) {
        return new Response(null, { status: 204 });
      }
      if (request.path === signOutEverywhereRequest.path) {
        return Response.json(
          { error: { code: "household_busy", message: "ignored" } },
          { status: 503 },
        );
      }
      return undefined;
    },
  });
  mountPeople();
  await browserUser.click(
    await screen.findByRole("button", { name: "Sign out Viewer One everywhere" }),
  );
  await screen.findByText("Viewer One is signed out everywhere.");
  await settle();

  await browserUser.click(button("Sign out Editor One everywhere"));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets is busy. Try again later.",
  );
  await settle();
  expect(screen.queryByText(saysSignedOut)).toBeNull();
});

test.each([
  "Change role for Viewer One",
  "Remove Editor One",
  "Create invite",
  "Save role for Viewer One",
])("starting the next action clears the signed-out message (%s)", async (next) => {
  const browserUser = userEvent.setup();
  installFetch({
    handle: (request) =>
      request.path === signOutEverywhereRequest.path
        ? new Response(null, { status: 204 })
        : undefined,
  });
  mountPeople();
  await browserUser.click(await screen.findByRole("button", { name: "Invite person" }));
  await browserUser.type(screen.getByLabelText("Email"), "new@example.test");
  if (next === "Save role for Viewer One") {
    await browserUser.click(button("Change role for Viewer One"));
  }
  await browserUser.click(button("Sign out Editor One everywhere"));
  await screen.findByText("Editor One is signed out everywhere.");
  await settle();

  await browserUser.click(button(next));

  expect(screen.queryByText(saysSignedOut)).toBeNull();
});

test.each(
  [
    "Create invite",
    "Create invite, by Enter",
    "Save role",
    "Save role, by Enter",
    "Remove",
  ].flatMap((asked) => [
    [asked, "Cancel"],
    [asked, "Escape"],
  ]),
)(
  "cancelling the confirmation returns the cursor to the button that asked (%s, %s)",
  async (asked, way) => {
    const browserUser = userEvent.setup();
    const calls = installFetch();
    mountPeople();
    await screen.findByRole("button", { name: "Invite person" });
    const byEnter = asked.endsWith("by Enter");
    let back: HTMLElement;
    if (asked.startsWith("Create invite")) {
      await browserUser.click(button("Invite person"));
      await browserUser.type(screen.getByLabelText("Email"), "new@example.test");
      back = byEnter ? screen.getByLabelText("Email") : button("Create invite");
    } else if (asked.startsWith("Save role")) {
      await browserUser.click(button("Change role for Viewer One"));
      back = byEnter
        ? screen.getByLabelText("Last day")
        : button("Save role for Viewer One");
    } else {
      back = button("Remove Editor One");
    }
    if (byEnter) await browserUser.type(back, "{Enter}");
    else await browserUser.click(back);
    const confirmation = await screen.findByRole("dialog", { name: "Confirm it's you" });

    if (way === "Escape") await browserUser.keyboard("{Escape}");
    else await browserUser.click(within(confirmation).getByRole("button", { name: "Cancel" }));
    await settle();

    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(back);
    expect(writes(calls)).toEqual([]);
  },
);

test.each(["Create invite", "Save role for Viewer One", "Remove Editor One"])(
  "cancelling the confirmation shows no error (%s)",
  async (asked) => {
    const browserUser = userEvent.setup();
    installFetch();
    mountPeople();
    await screen.findByRole("button", { name: "Invite person" });
    if (asked === "Create invite") {
      await browserUser.click(button("Invite person"));
      await browserUser.type(screen.getByLabelText("Email"), "new@example.test");
    } else if (asked === "Save role for Viewer One") {
      await browserUser.click(button("Change role for Viewer One"));
    }
    await browserUser.click(button(asked));
    const confirmation = await screen.findByRole("dialog", { name: "Confirm it's you" });

    await browserUser.click(within(confirmation).getByRole("button", { name: "Cancel" }));
    await settle();

    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  },
);

test("a list that can't be read before a removal shows an error, and nothing is sent", async () => {
  const browserUser = userEvent.setup();
  let confirmed = false;
  const calls = installFetch({
    handle: (request) => {
      if (request.path === "/api/auth/confirm") confirmed = true;
      return confirmed && request.path === peoplePath
        ? Response.json(
            { error: { code: "household_busy", message: "ignored" } },
            { status: 503 },
          )
        : undefined;
    },
  });
  mountPeople(
    new QueryClient({ defaultOptions: { queries: { retry: false, retryDelay: 0 } } }),
  );
  await browserUser.click(await screen.findByRole("button", { name: "Remove Editor One" }));
  await confirmCurrent(browserUser);

  // The action's message is by the heading. The list shows one of its own lower down.
  const heading = screen.getByRole("heading", { name: "People & roles" });
  expect((await within(heading.parentElement!).findByRole("alert")).textContent).toBe(
    "Duckets is busy. Try again later.",
  );
  expect(writes(calls)).toEqual([]);
});

// Leaves every change in this household unanswered.
function unansweredChanges() {
  return installFetch({
    handle: (request) =>
      request.method !== "GET" && request.path.startsWith("/api/households/")
        ? new Promise<Response>(() => undefined)
        : undefined,
  });
}

// Each starts an action and returns the button that asked for it.
const busyActions = [
  {
    action: "signing out",
    start: async (browserUser: BrowserUser) => {
      const asked = button("Sign out Editor One everywhere");
      await browserUser.click(asked);
      return asked;
    },
  },
  {
    action: "removing",
    start: async (browserUser: BrowserUser) => {
      const asked = button("Remove Editor One");
      await browserUser.click(asked);
      await confirmCurrent(browserUser);
      return asked;
    },
  },
  {
    action: "inviting",
    start: async (browserUser: BrowserUser) => {
      await browserUser.click(button("Invite person"));
      await browserUser.type(screen.getByLabelText("Email"), "new@example.test");
      const asked = button("Create invite");
      await browserUser.click(asked);
      await confirmCurrent(browserUser);
      return asked;
    },
  },
  {
    action: "saving a role",
    start: async (browserUser: BrowserUser) => {
      await browserUser.click(button("Change role for Viewer One"));
      const asked = button("Save role for Viewer One");
      await browserUser.click(asked);
      await confirmCurrent(browserUser);
      return asked;
    },
  },
];

test.each(busyActions)("a second click while busy sends nothing ($action)", async ({ start }) => {
  const browserUser = userEvent.setup();
  const calls = unansweredChanges();
  mountPeople();
  await screen.findByRole("button", { name: "Invite person" });
  const others = [
    "Change role for Editor One",
    "Remove Editor One",
    "Sign out Editor One everywhere",
  ].map(button);

  const asked = await start(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(document.activeElement).toBe(asked);

  for (const busy of [asked, ...others]) {
    expect(busy.isConnected).toBe(true);
    expect(busy.getAttribute("aria-disabled")).toBe("true");
    await browserUser.click(busy);
  }
  await settle();

  expect(writes(calls)).toHaveLength(1);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByLabelText("Role for Editor One")).toBeNull();
});

test.each([
  ["Create invite", "Invite person"],
  ["Save role for Viewer One", "Change role for Viewer One"],
])("a form's button looks off while another action is under way (%s)", async (name, opens) => {
  const browserUser = userEvent.setup();
  const held = deferred<Response>();
  installFetch({
    handle: (request) =>
      request.path === signOutEverywhereRequest.path ? held.promise : undefined,
  });
  mountPeople();
  await browserUser.click(await screen.findByRole("button", { name: opens }));
  const submit = button(name);

  await browserUser.click(button("Sign out Editor One everywhere"));
  expect(submit.getAttribute("aria-disabled")).toBe("true");

  await act(async () => held.resolve(new Response(null, { status: 204 })));
  await waitFor(() => expect(submit.getAttribute("aria-disabled")).toBe("false"));
});

test("an invite form's fields keep the cursor and can't be changed while it's sent", async () => {
  const browserUser = userEvent.setup();
  const calls = unansweredChanges();
  mountPeople();
  await browserUser.click(await screen.findByRole("button", { name: "Invite person" }));
  const email = screen.getByLabelText<HTMLInputElement>("Email");
  const role = screen.getByLabelText<HTMLSelectElement>("Role");
  await browserUser.type(email, "new@example.test");
  await browserUser.selectOptions(role, "viewer");
  const until = screen.getByLabelText<HTMLInputElement>("Last day");
  await browserUser.type(until, "2031-05-06");
  await browserUser.type(email, "{Enter}");
  await confirmCurrent(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(document.activeElement).toBe(email);

  await browserUser.type(email, "x{Enter}");
  await browserUser.selectOptions(role, "editor");
  await browserUser.type(until, "2032-01-01");
  await settle();

  expect([email.readOnly, until.readOnly, role.getAttribute("aria-disabled")]).toEqual([
    true,
    true,
    "true",
  ]);
  expect([email.value, role.value, until.value]).toEqual([
    "new@example.test",
    "viewer",
    "2031-05-06",
  ]);
  expect(writes(calls)).toHaveLength(1);
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("a role form's fields keep the cursor and can't be changed while it's sent", async () => {
  const browserUser = userEvent.setup();
  const calls = unansweredChanges();
  mountPeople();
  await browserUser.click(
    await screen.findByRole("button", { name: "Change role for Viewer One" }),
  );
  const role = screen.getByLabelText<HTMLSelectElement>("Role for Viewer One");
  const until = screen.getByLabelText<HTMLInputElement>("Last day");
  await browserUser.type(until, "{Enter}");
  await confirmCurrent(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(document.activeElement).toBe(until);

  await browserUser.selectOptions(role, "editor");
  await browserUser.type(until, "2032-01-01{Enter}");
  await settle();

  expect([until.readOnly, role.getAttribute("aria-disabled")]).toEqual([true, "true"]);
  expect([role.value, until.value]).toEqual(["viewer", "2030-01-01"]);
  expect(writes(calls)).toHaveLength(1);
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("the cursor stays where the person has since put it", async () => {
  const browserUser = userEvent.setup();
  const held = deferred<Response>();
  installFetch({
    handle: (request) =>
      request.path === signOutEverywhereRequest.path ? held.promise : undefined,
  });
  mountPeople();
  await browserUser.click(
    await screen.findByRole("button", { name: "Sign out Editor One everywhere" }),
  );
  const elsewhere = button("Change role for Viewer One");
  act(() => elsewhere.focus());

  await act(async () => held.resolve(new Response(null, { status: 204 })));
  await settle();

  expect(document.activeElement).toBe(elsewhere);
});

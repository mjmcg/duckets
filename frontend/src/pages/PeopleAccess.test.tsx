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
  display_name: string;
  role: "admin" | "owner" | "member" | "view_only";
  viewer_until: string | null;
};

const basePeople: Person[] = [
  {
    id: "user-1",
    display_name: "Alex",
    role: "owner",
    viewer_until: null,
  },
  {
    id: "owner-2",
    display_name: "Owner Two",
    role: "owner",
    viewer_until: null,
  },
  {
    id: "admin-1",
    display_name: "Admin One",
    role: "admin",
    viewer_until: null,
  },
  {
    id: "member-1",
    display_name: "Member One",
    role: "member",
    viewer_until: null,
  },
  {
    id: "viewer-1",
    display_name: "Viewer One",
    role: "view_only",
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
    is_admin: false,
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

test.each(["admin", "owner", "member"] as const)(
  "the security log link shows for a person whose role is %s",
  async (role) => {
    installFetch({
      people: [{ id: "user-1", display_name: "Alex", role, viewer_until: null }],
    });
    mountPeople();

    const link = await screen.findByRole("link", { name: "Security log" });
    expect(link.getAttribute("href")).toBe("/h/known/settings/log");
  },
);

test("View Only gets no security log link", async () => {
  installFetch({
    people: [{ id: "user-1", display_name: "Alex", role: "view_only", viewer_until: null }],
  });
  mountPeople();

  expect(await screen.findByRole("listitem")).not.toBeNull();
  expect(screen.queryByRole("link", { name: "Security log" })).toBeNull();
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

test("an Owner gets actions only for Members and View Only people", async () => {
  installFetch();
  mountPeople();

  expect(await screen.findByRole("heading", { name: "People & roles" })).not.toBeNull();
  expect(
    await screen.findByRole("button", { name: "Invite person" }),
  ).not.toBeNull();
  const peopleList = screen.getByRole("list");

  for (const name of ["Alex", "Owner Two", "Admin One"]) {
    const row = (await within(peopleList).findByText(name)).closest("li");
    expect(row).not.toBeNull();
    expect(within(row!).queryByRole("button")).toBeNull();
  }
  for (const name of ["Member One", "Viewer One"]) {
    const row = (await within(peopleList).findByText(name)).closest("li");
    expect(row).not.toBeNull();
    expect(
      within(row!).getByRole("button", { name: `Change role for ${name}` }),
    ).not.toBeNull();
    expect(
      within(row!).getByRole("button", { name: `Remove ${name}` }),
    ).not.toBeNull();
    expect(
      within(row!).getByRole("button", { name: `Sign out ${name} everywhere` }),
    ).not.toBeNull();
  }
});

test.each([
  {
    name: "a View Only person",
    me: {
      id: "viewer-1",
      email: "viewer@example.test",
      display_name: "Viewer One",
      is_admin: false,
      has_password: true,
      totp_on: false,
    },
  },
  {
    name: "an install Admin with no matching local row",
    me: {
      id: "elsewhere-admin",
      email: "admin@example.test",
      display_name: "Other Admin",
      is_admin: true,
      has_password: true,
      totp_on: false,
    },
  },
])("$name sees no actions", async ({ me }) => {
  installFetch({ me });
  mountPeople();

  expect(await screen.findByRole("heading", { name: "People & roles" })).not.toBeNull();
  expect(screen.queryByRole("button", { name: "Invite person" })).toBeNull();
  expect(screen.queryAllByRole("button").filter(({ textContent }) =>
    /Change role|Remove |Sign out .* everywhere/.test(textContent ?? "")
  )).toHaveLength(0);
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
    display_name: "Admin Viewer",
    role: "admin",
    viewer_until: null,
  },
  {
    id: "admin-target",
    display_name: "Admin Target",
    role: "admin",
    viewer_until: null,
  },
  {
    id: "member-1",
    display_name: "Member One",
    role: "member",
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

test("a trusted Admin's row points management to the Admin page", async () => {
  installFetch({ me: adminViewer, people: peopleWithTwoAdmins });
  mountPeople();

  const target = (await screen.findByText("Admin Target")).closest("li");
  expect(target).not.toBeNull();
  expect(within(target!).getByText("Duckets Admin")).not.toBeNull();
  expect(
    within(target!).getByText(
      "Duckets Admins have full access. Change this on the Admin page.",
    ),
  ).not.toBeNull();
  expect(rowButtons("Admin Target")).toEqual(["Sign out Admin Target everywhere"]);
});

test("an Admin gets no button on their own row", async () => {
  installFetch({ me: adminViewer, people: peopleWithTwoAdmins });
  mountPeople();

  await screen.findByRole("button", { name: "Sign out Member One everywhere" });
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
  await screen.findByRole("button", { name: "Sign out Member One everywhere" });
  expect(rowButtons("Member One")).toEqual(memberActions("Member One"));

  // The Member becomes an Admin.
  await refreshWith(withRole(people, "member-1", "admin"));
  await waitFor(() =>
    expect(rowButtons("Member One")).toEqual(["Sign out Member One everywhere"]),
  );

  // The viewer becomes an Owner.
  await refreshWith(withRole(people, "admin-viewer", "owner"));
  await waitFor(() => expect(rowButtons("Member One")).toEqual([]));
  expect(rowButtons("Admin Target")).toEqual([]);
  expect(rowButtons("Admin Viewer")).toEqual([]);

  // The other Admin becomes a Member.
  await refreshWith(withRole(people, "admin-target", "member"));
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
  await screen.findByText("Member One");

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
    screen.getByRole("button", { name: "Change role for Member One" }),
  );
  expect(
    screen.getByRole("heading", { name: "Invite someone to this household" }),
  ).not.toBeNull();
  expect(screen.getByLabelText("Role for Member One")).not.toBeNull();

  people = basePeople.map((person) =>
    person.id === "user-1" ? { ...person, role: "member" } : person,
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
  expect(screen.queryByLabelText("Role for Member One")).toBeNull();
  expect(screen.getByText("Member One")).not.toBeNull();
});

test("a role recheck closes a target that becomes a Duckets Admin", async () => {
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
    await screen.findByRole("button", { name: "Change role for Member One" }),
  );
  people = basePeople.map((person) =>
    person.id === "member-1" ? { ...person, role: "admin" } : person,
  );
  await act(async () => {
    await queryClient.refetchQueries({
      queryKey: ["household", "known", "access", "users"],
    });
  });

  await waitFor(() =>
    expect(screen.queryByLabelText("Role for Member One")).toBeNull(),
  );
  const memberRow = screen.getByText("Member One").closest("li");
  expect(within(memberRow!).queryByRole("button")).toBeNull();
  expect(
    within(memberRow!).getByText(
      "Duckets Admins have full access. Change this on the Admin page.",
    ),
  ).not.toBeNull();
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
  await browserUser.selectOptions(screen.getByLabelText("Role"), "member");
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
    await askToInvite(browserUser, "member");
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

test("a confirmation for a person who became an Admin sends nothing", async () => {
  const browserUser = userEvent.setup();
  let people = basePeople;
  const calls = installFetch({
    handle: (request) => {
      if (request.path === "/api/households/known/access/users") {
        return Response.json({ users: people });
      }
      if (
        request.path === "/api/households/known/access/users/member-1" &&
        request.method === "PATCH"
      ) {
        return new Response(null, { status: 204 });
      }
      return undefined;
    },
  });
  mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Change role for Member One" }),
  );
  await browserUser.click(
    screen.getByRole("button", { name: "Save role for Member One" }),
  );
  const confirmation = await screen.findByRole("dialog", {
    name: "Confirm it's you",
  });
  people = basePeople.map((person) =>
    person.id === "member-1" ? { ...person, role: "admin" } : person,
  );
  await browserUser.type(
    within(confirmation).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(confirmation).getByRole("button", { name: "Confirm" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "This person's access changed. Nothing was sent.",
  );
  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/households/known/access/users/member-1" &&
        method === "PATCH",
    ),
  ).toHaveLength(0);
});

test("changing a member to View Only includes the end date", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch({
    handle: (request) => {
      if (
        request.path === "/api/households/known/access/users/member-1" &&
        request.method === "PATCH"
      ) {
        return Response.json({ id: "member-1" });
      }
      return undefined;
    },
  });
  mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Change role for Member One" }),
  );
  await browserUser.selectOptions(
    screen.getByLabelText("Role for Member One"),
    "view_only",
  );
  await browserUser.type(screen.getByLabelText("View only until"), "2030-01-01");
  await browserUser.click(
    screen.getByRole("button", { name: "Save role for Member One" }),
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
          path === "/api/households/known/access/users/member-1" &&
          method === "PATCH",
      )?.body,
    ).toEqual({ role: "view_only", viewer_until: "2030-01-01" }),
  );
});

test("a role refusal stays on the page with fixed text and one write", async () => {
  const browserUser = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const calls = installFetch({
    handle: (request) => {
      if (
        request.path === "/api/households/known/access/users/member-1" &&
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
    await screen.findByRole("button", { name: "Change role for Member One" }),
  );
  await browserUser.selectOptions(
    screen.getByLabelText("Role for Member One"),
    "member",
  );
  await browserUser.click(
    screen.getByRole("button", { name: "Save role for Member One" }),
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
        path === "/api/households/known/access/users/member-1" &&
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
        request.path === "/api/households/known/access/users/member-1" &&
        request.method === "DELETE"
      ) {
        return new Response(null, { status: 204 });
      }
      return undefined;
    },
  });
  mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Remove Member One" }),
  );
  const confirmation = await screen.findByRole("dialog", {
    name: "Confirm it's you",
  });
  people = basePeople.map((person) =>
    person.id === "member-1" ? { ...person, role: "admin" } : person,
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
        path === "/api/households/known/access/users/member-1" &&
        method === "DELETE",
    ),
  ).toHaveLength(0);
});

test.each([
  [
    "a role change",
    ["Change role for Member One", "Save role for Member One"],
  ],
  ["a removal", ["Remove Member One"]],
])(
  "leaving during the check before %s sends nothing",
  async (_action, buttons) => {
    const browserUser = userEvent.setup();
    let resolveCheck!: (response: Response) => void;
    const check = new Promise<Response>((resolve) => {
      resolveCheck = resolve;
    });
    let reads = 0;
    const calls = installFetch({
      handle: (request) => {
        if (request.path === "/api/households/known/access/users") {
          reads += 1;
          return reads === 2 ? check : undefined;
        }
        if (request.path === "/api/households/known/access/users/member-1") {
          return new Response(null, { status: 204 });
        }
        return undefined;
      },
    });
    const { view } = mountPeople();

    for (const name of buttons) {
      await browserUser.click(await screen.findByRole("button", { name }));
    }
    await confirmCurrent(browserUser);
    await waitFor(() => expect(reads).toBe(2));

    view.unmount();
    await act(async () => {
      resolveCheck(Response.json({ users: basePeople }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(
      calls.filter(
        ({ path }) => path === "/api/households/known/access/users/member-1",
      ),
    ).toHaveLength(0);
  },
);

test("removes a person only after confirmation and refreshes the list", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch({
    handle: (request) => {
      if (
        request.path === "/api/households/known/access/users/member-1" &&
        request.method === "DELETE"
      ) {
        return new Response(null, { status: 204 });
      }
      return undefined;
    },
  });
  mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Remove Member One" }),
  );
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/households/known/access/users/member-1" &&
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
          path === "/api/households/known/access/users/member-1" &&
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
        request.path === "/api/households/known/access/users/member-1" &&
        request.method === "DELETE"
      ) {
        return deleteWrite;
      }
      return undefined;
    },
  });
  const { queryClient } = mountPeople();

  await browserUser.click(
    await screen.findByRole("button", { name: "Remove Member One" }),
  );
  await confirmCurrent(browserUser);
  await waitFor(() =>
    expect(
      calls.filter(
        ({ path, method }) =>
          path === "/api/households/known/access/users/member-1" &&
          method === "DELETE",
      ),
    ).toHaveLength(1),
  );
  const resetRead = queryClient.resetQueries({
    queryKey: ["household", "known", "access", "users"],
    exact: true,
  });
  await waitFor(() => expect(rosterReads).toBe(3));
  roster = basePeople.filter(({ id }) => id !== "member-1");
  resolveDelete(new Response(null, { status: 204 }));

  try {
    await waitFor(() => expect(rosterReads).toBe(4));
    expect(screen.queryByText("Member One")).toBeNull();
  } finally {
    resolveBackground(Response.json({ users: basePeople }));
    await resetRead;
  }
});

const signOutEverywhereRequest: Call = {
  path: "/api/households/known/access/users/member-1/sessions",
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

  const signOut = await screen.findByRole("button", { name: "Sign out Member One everywhere" });
  // Beside the button it explains, and read out with it.
  const explains = within(signOut.closest("li")!).getByText(
    "This signs them out of every household.",
  );
  expect(signOut.getAttribute("aria-describedby")).toBe(explains.id);
  await browserUser.click(signOut);

  await waitFor(() => expect(peopleReads(calls)).toHaveLength(2));
  expect(
    await screen.findByRole("button", { name: "Sign out Member One everywhere" }),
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
      name: "Sign out Member One everywhere",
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
      name: "Sign out Member One everywhere",
    }),
  );

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets is busy. Try again later.",
  );
  await waitFor(() => expect(peopleReads(calls)).toHaveLength(2));
  expect(
    await screen.findByRole("button", { name: "Sign out Member One everywhere" }),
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
  if (until) await browserUser.type(screen.getByLabelText("View only until"), until);
  await browserUser.click(button("Create invite"));
}

async function askToChange(browserUser: BrowserUser, name: string, role: string, until?: string) {
  await browserUser.click(button(`Change role for ${name}`));
  await browserUser.selectOptions(screen.getByLabelText(`Role for ${name}`), role);
  if (until !== undefined) {
    const field = screen.getByLabelText("View only until");
    await browserUser.clear(field);
    if (until) await browserUser.type(field, until);
  }
  await browserUser.click(button(`Save role for ${name}`));
}

test.each([
  {
    action: "inviting a Member",
    ask: (browserUser: BrowserUser) => askToInvite(browserUser, "member"),
    line: "This is needed to invite sam@example.test to Known as a Member.",
  },
  {
    action: "inviting an Owner",
    ask: (browserUser: BrowserUser) => askToInvite(browserUser, "owner"),
    line: "This is needed to invite sam@example.test to Known as an Owner.",
  },
  {
    action: "inviting someone to view",
    ask: (browserUser: BrowserUser) => askToInvite(browserUser, "view_only"),
    line: "This is needed to invite sam@example.test to Known as View only.",
  },
  {
    action: "changing a role",
    ask: (browserUser: BrowserUser) => askToChange(browserUser, "Member One", "view_only"),
    line: "This is needed to change Member One from Member to View only.",
  },
  {
    action: "inviting someone to view until a date",
    ask: (browserUser: BrowserUser) => askToInvite(browserUser, "view_only", "2031-05-06"),
    line: "This is needed to invite sam@example.test to Known as View only until 2031-05-06.",
  },
  {
    action: "changing a role until a date",
    ask: (browserUser: BrowserUser) =>
      askToChange(browserUser, "Member One", "view_only", "2031-05-06"),
    line: "This is needed to change Member One from Member to View only until 2031-05-06.",
  },
  {
    action: "ending a role that had an end date",
    ask: (browserUser: BrowserUser) => askToChange(browserUser, "Viewer One", "member"),
    line: "This is needed to change Viewer One from View only to Member.",
  },
  {
    action: "changing only when a role ends",
    ask: (browserUser: BrowserUser) =>
      askToChange(browserUser, "Viewer One", "view_only", "2031-05-06"),
    line: "This is needed to change Viewer One's View only access to end on 2031-05-06.",
  },
  {
    action: "taking away an end date",
    ask: (browserUser: BrowserUser) => askToChange(browserUser, "Viewer One", "view_only", ""),
    line: "This is needed to change Viewer One's View only access to have no end date.",
  },
  {
    action: "removing someone",
    ask: (browserUser: BrowserUser) => browserUser.click(button("Remove Member One")),
    line: "This is needed to remove Member One from Known.",
  },
])("the confirmation says what it's for ($action)", async ({ ask, line }) => {
  const browserUser = userEvent.setup();
  // Only an Admin may invite an Owner.
  installFetch({
    me: { ...adminViewer, id: "admin-1" },
  });
  mountPeople();
  await screen.findByRole("button", { name: "Invite person" });

  await ask(browserUser);

  expect(await neededTo()).toBe(line);
});

test("the confirmation names the role as it is now, not as it was when the form opened", async () => {
  const browserUser = userEvent.setup();
  let people = basePeople;
  const calls = installFetch({
    me: { ...adminViewer, id: "admin-1" },
    handle: (request) => {
      if (request.path === peoplePath) return Response.json({ users: people });
      if (request.method === "PATCH") return new Response(null, { status: 204 });
      return undefined;
    },
  });
  const { queryClient } = mountPeople();
  await browserUser.click(
    await screen.findByRole("button", { name: "Change role for Member One" }),
  );
  await browserUser.selectOptions(screen.getByLabelText("Role for Member One"), "view_only");

  people = withRole(basePeople, "member-1", "owner");
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: peopleKey });
  });
  await browserUser.click(button("Save role for Member One"));
  expect(await neededTo()).toBe("This is needed to change Member One from Owner to View only.");

  await confirmCurrent(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
});

test("a role that changed since the confirmation named it sends nothing", async () => {
  const browserUser = userEvent.setup();
  let people = basePeople;
  const calls = installFetch({
    me: { ...adminViewer, id: "admin-1" },
    handle: (request) => {
      if (request.path === peoplePath) return Response.json({ users: people });
      if (request.method === "PATCH") return new Response(null, { status: 204 });
      return undefined;
    },
  });
  mountPeople();
  await screen.findByRole("button", { name: "Invite person" });
  await askToChange(browserUser, "Member One", "view_only");
  expect(await neededTo()).toBe(
    "This is needed to change Member One from Member to View only.",
  );

  people = withRole(basePeople, "member-1", "owner");
  await confirmCurrent(browserUser);

  expect((await screen.findByRole("alert")).textContent).toBe(
    "This person's access changed. Nothing was sent.",
  );
  expect(writes(calls)).toEqual([]);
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
  "an end date someone else $change $when sends nothing, and the form then shows it",
  async ({ before, after, when }) => {
    const browserUser = userEvent.setup();
    let people = withEnd(before);
    const calls = installFetch({
      handle: (request) => {
        if (request.path === peoplePath) return Response.json({ users: people });
        if (request.method === "PATCH") return new Response(null, { status: 204 });
        return undefined;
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
      "This person's access changed. Nothing was sent.",
    );
    expect(writes(calls)).toEqual([]);
    expect(screen.queryByLabelText("Role for Viewer One")).toBeNull();

    // Opened again, the form starts from the new date, and that can be saved.
    await browserUser.click(button("Change role for Viewer One"));
    expect(screen.getByLabelText<HTMLInputElement>("View only until").value).toBe(after ?? "");
    await browserUser.click(button("Save role for Viewer One"));
    await confirmCurrent(browserUser);
    await waitFor(() =>
      expect(writes(calls).map(({ body }) => body)).toEqual([
        { role: "view_only", viewer_until: after },
      ]),
    );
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
    await screen.findByRole("button", { name: "Change role for Member One" }),
  );
  const role = screen.getByLabelText<HTMLSelectElement>("Role for Member One");
  await browserUser.selectOptions(role, "view_only");
  const until = screen.getByLabelText<HTMLInputElement>("View only until");
  await browserUser.type(until, "2031-05-06");

  await read.hold(queryClient);
  expect(screen.queryByLabelText("View only until")).toBe(until);
  expect(document.activeElement).toBe(until);
  await read.release();

  expect(screen.getByLabelText("View only until")).toBe(until);
  expect(document.activeElement).toBe(until);
  expect(until.value).toBe("2031-05-06");
  expect(role.value).toBe("view_only");
});

test("a list refresh keeps the row buttons, which send nothing until it's done", async () => {
  const browserUser = userEvent.setup();
  const read = refreshablePeople();
  const { queryClient } = mountPeople();
  await screen.findByRole("button", { name: "Invite person" });
  const row = [
    "Change role for Member One",
    "Remove Member One",
    "Sign out Member One everywhere",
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
  expect(screen.queryByLabelText("Role for Member One")).toBeNull();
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
  await browserUser.click(button("Change role for Member One"));

  failing = true;
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: peopleKey });
  });
  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets is busy. Try again later.",
  );

  expect(screen.getByLabelText<HTMLInputElement>("Email").value).toBe("new@example.test");
  expect(screen.getByLabelText("Role for Member One")).not.toBeNull();
  for (const name of ["Create invite", "Save role for Member One"]) {
    expect(button(name).getAttribute("aria-disabled")).toBe("true");
    await browserUser.click(button(name));
  }
  await browserUser.type(screen.getByLabelText("Email"), "{Enter}");
  await settle();

  expect(screen.getByLabelText<HTMLInputElement>("Email").value).toBe("new@example.test");
  expect(screen.getByLabelText("Role for Member One")).not.toBeNull();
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
    name: "Sign out Member One everywhere",
  });
  const regions = screen.getAllByRole("status");

  await browserUser.click(member);
  expect(screen.queryByText(saysSignedOut)).toBeNull();
  await act(async () => first.resolve(new Response(null, { status: 204 })));

  const message = await screen.findByText("Member One is signed out everywhere.");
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

  await browserUser.click(button("Sign out Member One everywhere"));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets is busy. Try again later.",
  );
  await settle();
  expect(screen.queryByText(saysSignedOut)).toBeNull();
});

test.each([
  "Change role for Viewer One",
  "Remove Member One",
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
  await browserUser.click(button("Sign out Member One everywhere"));
  await screen.findByText("Member One is signed out everywhere.");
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
        ? screen.getByLabelText("View only until")
        : button("Save role for Viewer One");
    } else {
      back = button("Remove Member One");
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

test.each(["Create invite", "Save role for Viewer One", "Remove Member One"])(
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

test.each(["Save role for Viewer One", "Remove Member One"])(
  "a list that can't be read after confirming still shows an error (%s)",
  async (asked) => {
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
    await screen.findByRole("button", { name: "Invite person" });
    if (asked === "Save role for Viewer One") {
      await browserUser.click(button("Change role for Viewer One"));
    }
    await browserUser.click(button(asked));
    await confirmCurrent(browserUser);

    // The action's message is by the heading. The list shows one of its own lower down.
    const heading = screen.getByRole("heading", { name: "People & roles" });
    expect((await within(heading.parentElement!).findByRole("alert")).textContent).toBe(
      "Duckets is busy. Try again later.",
    );
    expect(writes(calls)).toEqual([]);
  },
);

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
      const asked = button("Sign out Member One everywhere");
      await browserUser.click(asked);
      return asked;
    },
  },
  {
    action: "removing",
    start: async (browserUser: BrowserUser) => {
      const asked = button("Remove Member One");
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
    "Change role for Member One",
    "Remove Member One",
    "Sign out Member One everywhere",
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
  expect(screen.queryByLabelText("Role for Member One")).toBeNull();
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

  await browserUser.click(button("Sign out Member One everywhere"));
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
  await browserUser.selectOptions(role, "view_only");
  const until = screen.getByLabelText<HTMLInputElement>("View only until");
  await browserUser.type(until, "2031-05-06");
  await browserUser.type(email, "{Enter}");
  await confirmCurrent(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(document.activeElement).toBe(email);

  await browserUser.type(email, "x{Enter}");
  await browserUser.selectOptions(role, "member");
  await browserUser.type(until, "2032-01-01");
  await settle();

  expect([email.readOnly, until.readOnly, role.getAttribute("aria-disabled")]).toEqual([
    true,
    true,
    "true",
  ]);
  expect([email.value, role.value, until.value]).toEqual([
    "new@example.test",
    "view_only",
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
  const until = screen.getByLabelText<HTMLInputElement>("View only until");
  await browserUser.type(until, "{Enter}");
  await confirmCurrent(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(document.activeElement).toBe(until);

  await browserUser.selectOptions(role, "member");
  await browserUser.type(until, "2032-01-01{Enter}");
  await settle();

  expect([until.readOnly, role.getAttribute("aria-disabled")]).toEqual([true, "true"]);
  expect([role.value, until.value]).toEqual(["view_only", "2030-01-01"]);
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
    await screen.findByRole("button", { name: "Sign out Member One everywhere" }),
  );
  const elsewhere = button("Change role for Viewer One");
  act(() => elsewhere.focus());

  await act(async () => held.resolve(new Response(null, { status: 204 })));
  await settle();

  expect(document.activeElement).toBe(elsewhere);
});

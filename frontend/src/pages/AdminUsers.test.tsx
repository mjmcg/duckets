import { onlineManager, QueryClient } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { pageNavigation } from "../api/client";

type Call = {
  path: string;
  method: string;
  body: Record<string, unknown> | undefined;
};

type AdminUser = {
  id: string;
  email: string;
  display_name: string;
  is_admin: boolean;
  households: string[];
};

const users: AdminUser[] = [
  {
    id: "user-1",
    email: "alex@example.test",
    display_name: "Alex",
    is_admin: true,
    households: ["known"],
  },
  {
    id: "target-1",
    email: "target@example.test",
    display_name: "Target Person",
    is_admin: false,
    households: ["known", "other"],
  },
  {
    id: "admin-2",
    email: "admin-two@example.test",
    display_name: "Admin Two",
    is_admin: true,
    households: ["known"],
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

function installFetch(
  handle?: (call: Call) => Response | Promise<Response> | undefined,
) {
  const calls: Call[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = readCall(input, init);
    calls.push(request);
    const handled = handle?.(request);
    if (handled !== undefined) return await handled;
    if (request.path === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (request.path === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: true,
        has_password: true,
        totp_on: false,
      });
    }
    if (request.path === "/api/admin/users") return Response.json({ users });
    if (request.path === "/api/auth/confirm") {
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected fetch: ${request.method} ${request.path}`);
  }));
  return calls;
}

function mountAdmin() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  window.history.replaceState({}, "", "/admin/users");
  const view = render(<App queryClient={queryClient} />);
  return { queryClient, view };
}

async function confirmCurrent(browserUser: ReturnType<typeof userEvent.setup>) {
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  await browserUser.type(
    within(dialog).getByLabelText("Current password"),
    "a-made-up-confirm-password",
  );
  await browserUser.click(within(dialog).getByRole("button", { name: "Confirm" }));
}

afterEach(() => {
  onlineManager.setOnline(true);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
  sessionStorage.clear();
});

test("links to the sign-in log", async () => {
  installFetch();
  mountAdmin();

  const link = await screen.findByRole("link", { name: "Sign-in log" });
  expect(link.getAttribute("href")).toBe("/admin/log");
});

test("lists emails and households but never offers account deletion for self", async () => {
  installFetch();
  mountAdmin();

  expect(await screen.findByRole("heading", { name: "Duckets Admin" })).not.toBeNull();
  const target = (await screen.findByText("Target Person")).closest("li");
  const self = screen.getAllByText("Alex").find((element) => element.closest("li"));
  expect(target).not.toBeNull();
  expect(self).not.toBeUndefined();
  expect(within(target!).getByText("target@example.test")).not.toBeNull();
  expect(within(target!).getByText("known, other")).not.toBeNull();
  expect(
    within(target!).getByRole("button", {
      name: "Delete account for Target Person",
    }),
  ).not.toBeNull();
  expect(
    within(self!.closest("li")!).queryByRole("button", {
      name: "Delete account for Alex",
    }),
  ).toBeNull();
});

test("your own row has no way to stop being an Admin", async () => {
  installFetch();
  mountAdmin();

  await screen.findByRole("button", { name: "Stop Admin Two being an Admin" });
  const self = screen.getByText("alex@example.test", { selector: "li *" }).closest("li");
  expect(within(self!).queryAllByRole("button")).toEqual([]);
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
])(
  "a delete refusal %s/%s is fixed, refreshed and not repeated",
  async (status, code, expected) => {
    const browserUser = userEvent.setup();
    const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
    const calls = installFetch((request) => {
      if (
        request.path === "/api/admin/users/target-1" &&
        request.method === "DELETE"
      ) {
        return Response.json(
          { error: { code, message: "ignored server detail" } },
          { status },
        );
      }
      return undefined;
    });
    mountAdmin();

    await browserUser.click(
      await screen.findByRole("button", {
        name: "Delete account for Target Person",
      }),
    );
    const deletion = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
    expect(
      within(deletion).getByRole("button", { name: "Delete account" }),
    ).toHaveProperty("disabled", true);
    await browserUser.type(
      within(deletion).getByLabelText("Type the account email"),
      "target@example.test",
    );
    await browserUser.click(
      within(deletion).getByRole("button", { name: "Delete account" }),
    );
    expect(
      calls.filter(
        ({ path, method }) =>
          path === "/api/admin/users/target-1" && method === "DELETE",
      ),
    ).toHaveLength(0);
    await confirmCurrent(browserUser);

    expect((await screen.findByRole("alert")).textContent).toBe(expected);
    expect(
      calls.filter(
        ({ path, method }) =>
          path === "/api/admin/users/target-1" && method === "DELETE",
      ),
    ).toHaveLength(1);
    expect(calls.filter(({ path }) => path === "/api/admin/users")).toHaveLength(3);
    expect(window.location.pathname).toBe("/admin/users");
    expect(assign).not.toHaveBeenCalled();
  },
);

test.each([
  ["last_admin", 409],
  ["household_unavailable", 503],
  ["server_error", 500],
  ["lost_response", 0],
])(
  "an uncertain delete result %s says the list is current and is not repeated",
  async (code, status) => {
    const browserUser = userEvent.setup();
    const calls = installFetch((request) => {
      if (
        request.path === "/api/admin/users/target-1" &&
        request.method === "DELETE"
      ) {
        if (code === "lost_response") throw new TypeError("connection lost");
        return Response.json(
          { error: { code, message: "ignored server detail" } },
          { status },
        );
      }
      return undefined;
    });
    mountAdmin();

    await browserUser.click(
      await screen.findByRole("button", {
        name: "Delete account for Target Person",
      }),
    );
    const deletion = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
    await browserUser.type(
      within(deletion).getByLabelText("Type the account email"),
      "target@example.test",
    );
    await browserUser.click(
      within(deletion).getByRole("button", { name: "Delete account" }),
    );
    await confirmCurrent(browserUser);

    expect((await screen.findByRole("alert")).textContent).toBe(
      "Duckets couldn't finish deleting this account. It may have been removed from some households. The list below is current.",
    );
    expect(
      calls.filter(
        ({ path, method }) =>
          path === "/api/admin/users/target-1" && method === "DELETE",
      ),
    ).toHaveLength(1);
    expect(calls.filter(({ path }) => path === "/api/admin/users")).toHaveLength(3);
  },
);

test.each([
  ["household_busy", 503, "Duckets is busy. Try again later."],
  ["last_admin", 409, "Keep at least one Admin."],
])(
  "a promotion refusal %s is fixed, refreshed and not repeated",
  async (code, status, expected) => {
    const browserUser = userEvent.setup();
    const calls = installFetch((request) => {
      if (
        request.path === "/api/admin/users/target-1" &&
        request.method === "PATCH"
      ) {
        return Response.json(
          { error: { code, message: "ignored server detail" } },
          { status },
        );
      }
      return undefined;
    });
    mountAdmin();

    await browserUser.click(
      await screen.findByRole("button", {
        name: "Make Target Person an Admin",
      }),
    );
    await confirmCurrent(browserUser);

    expect((await screen.findByRole("alert")).textContent).toBe(expected);
    expect(
      calls.filter(
        ({ path, method }) =>
          path === "/api/admin/users/target-1" && method === "PATCH",
      ),
    ).toHaveLength(1);
    expect(calls.filter(({ path }) => path === "/api/admin/users")).toHaveLength(2);
  },
);

test("a refused demotion says why", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (
      request.path.startsWith("/api/admin/users/") &&
      request.method === "PATCH"
    ) {
      return Response.json(
        { error: { code: "last_admin", message: "ignored" } },
        { status: 409 },
      );
    }
    return undefined;
  });
  mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", { name: "Stop Admin Two being an Admin" }),
  );
  await confirmCurrent(browserUser);

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Keep at least one Admin.",
  );
  const write = calls.find(
    ({ path, method }) =>
      path.startsWith("/api/admin/users/") && method === "PATCH",
  );
  expect(write?.body).toEqual({ admin: false });
});

test("a confirmation for an account that changed sends nothing", async () => {
  const browserUser = userEvent.setup();
  let directory = users;
  const calls = installFetch((request) => {
    if (request.path === "/api/admin/users") {
      return Response.json({ users: directory });
    }
    if (
      request.path === "/api/admin/users/target-1" &&
      request.method === "DELETE"
    ) {
      return new Response(null, { status: 204 });
    }
    return undefined;
  });
  mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", {
      name: "Delete account for Target Person",
    }),
  );
  const deletion = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Delete account" }),
  );
  const confirmation = await screen.findByRole("dialog", {
    name: "Confirm it's you",
  });
  directory = users.filter(({ id }) => id !== "target-1");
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
        path === "/api/admin/users/target-1" && method === "DELETE",
    ),
  ).toHaveLength(0);
});

test("leaving during the check before a delete sends nothing", async () => {
  const browserUser = userEvent.setup();
  let resolveCheck!: (response: Response) => void;
  const check = new Promise<Response>((resolve) => {
    resolveCheck = resolve;
  });
  let directoryReads = 0;
  const calls = installFetch((request) => {
    if (request.path === "/api/admin/users") {
      directoryReads += 1;
      return directoryReads === 2 ? check : undefined;
    }
    if (request.method === "DELETE") {
      return new Response(null, { status: 204 });
    }
    return undefined;
  });
  const { view } = mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", {
      name: "Delete account for Target Person",
    }),
  );
  const deletion = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Delete account" }),
  );
  await confirmCurrent(browserUser);
  await waitFor(() => expect(directoryReads).toBe(2));

  view.unmount();
  await act(async () => {
    resolveCheck(Response.json({ users }));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

  expect(calls.filter(({ method }) => method === "DELETE")).toHaveLength(0);
});

test("a direct non-Admin visit loads My security without the Admin directory", async () => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    return undefined;
  });
  mountAdmin();

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/me/security"));
  expect(calls.filter(({ path }) => path === "/api/admin/users")).toHaveLength(0);
});

test("losing Admin access loads My security", async () => {
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  let denied = false;
  const calls = installFetch((request) => {
    if (request.path === "/api/admin/users" && denied) {
      return Response.json(
        { error: { code: "not_allowed", message: "ignored" } },
        { status: 403 },
      );
    }
    return undefined;
  });
  const { queryClient } = mountAdmin();
  expect(await screen.findByText("target@example.test")).not.toBeNull();

  denied = true;
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["admin", "users"] });
  });

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/me/security"));
  expect(screen.queryByText("target@example.test")).toBeNull();
  expect(
    screen.queryByRole("button", { name: "Delete account for Target Person" }),
  ).toBeNull();
  expect(calls.filter(({ path }) => path === "/api/admin/users")).toHaveLength(2);
});

test("the delete dialog contains focus, closes on Escape and restores it", async () => {
  const browserUser = userEvent.setup();
  installFetch();
  mountAdmin();
  const trigger = await screen.findByRole("button", {
    name: "Delete account for Target Person",
  });
  trigger.focus();

  await browserUser.click(trigger);
  const dialog = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
  const input = within(dialog).getByLabelText("Type the account email");
  expect(document.activeElement).toBe(input);
  // The safe answer comes first.
  expect(within(dialog).getAllByRole("button").map(({ textContent }) => textContent)).toEqual([
    "Keep account",
    "Delete account",
  ]);
  await browserUser.tab({ shift: true });
  expect(document.activeElement).toBe(
    within(dialog).getByRole("button", { name: "Keep account" }),
  );
  await browserUser.tab();
  expect(document.activeElement).toBe(input);
  await browserUser.keyboard("{Escape}");

  expect(screen.queryByRole("dialog", { name: "Delete account for Target Person?" })).toBeNull();
  expect(document.activeElement).toBe(trigger);
});

test.each([
  ["Cancel", "a click"],
  ["Escape", "a click"],
  ["Cancel", "Enter"],
  ["Escape", "Enter"],
  // Safari doesn't focus a clicked button: the focus stays on the dialog itself.
  ["Cancel", "a click with the focus on the dialog itself"],
  ["Escape", "a click with the focus on the dialog itself"],
])(
  "cancelling the confirmation returns the cursor to the delete dialog (%s, after %s)",
  async (way, submit) => {
    const browserUser = userEvent.setup();
    const calls = installFetch();
    mountAdmin();
    await browserUser.click(
      await screen.findByRole("button", { name: "Delete account for Target Person" }),
    );
    const deletion = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
    const input = within(deletion).getByLabelText("Type the account email");
    await browserUser.type(input, "target@example.test");
    const confirmDeletion = within(deletion).getByRole("button", { name: "Delete account" });
    if (submit === "Enter") {
      await browserUser.keyboard("{Enter}");
    } else if (submit === "a click") {
      await browserUser.click(confirmDeletion);
    } else {
      act(() => deletion.focus());
      fireEvent.click(confirmDeletion);
    }
    const confirmation = await screen.findByRole("dialog", { name: "Confirm it's you" });

    if (way === "Escape") await browserUser.keyboard("{Escape}");
    else await browserUser.click(within(confirmation).getByRole("button", { name: "Cancel" }));

    await waitFor(() => expect(document.activeElement).toBe(input));
    expect(calls.some(({ method }) => method === "DELETE")).toBe(false);
  },
);

test("with the confirmation over the delete dialog, Tab cycles password, Confirm, Cancel", async () => {
  const browserUser = userEvent.setup();
  installFetch();
  mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", {
      name: "Delete account for Target Person",
    }),
  );
  const deletion = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Delete account" }),
  );
  const confirmation = await screen.findByRole("dialog", {
    name: "Confirm it's you",
  });
  const password = within(confirmation).getByLabelText("Current password");
  const confirm = within(confirmation).getByRole("button", { name: "Confirm" });
  const cancel = within(confirmation).getByRole("button", { name: "Cancel" });
  expect(document.activeElement).toBe(password);

  await browserUser.tab();
  expect(document.activeElement).toBe(confirm);
  await browserUser.tab();
  expect(document.activeElement).toBe(cancel);
  await browserUser.tab();
  expect(document.activeElement).toBe(password);
});

// Answers the first directory read only, so a later one stays under way while the page renders it.
function installFetchHoldingRefresh() {
  let reads = 0;
  return installFetch((request) => {
    if (request.path !== "/api/admin/users") return undefined;
    reads += 1;
    return reads === 1 ? undefined : new Promise<Response>(() => undefined);
  });
}

async function renderDirectoryRefresh(queryClient: QueryClient) {
  const invite = screen.getByRole("button", { name: "Invite Admin" });
  act(() => {
    void queryClient.refetchQueries({ queryKey: ["admin", "users"] });
  });
  // The page has rendered the read once the invite button says it can't be used.
  await waitFor(() => expect(invite.getAttribute("aria-disabled")).toBe("true"));
}

test("a directory refresh leaves the cursor in the confirmation", async () => {
  const browserUser = userEvent.setup();
  installFetchHoldingRefresh();
  const { queryClient } = mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", { name: "Delete account for Target Person" }),
  );
  const deletion = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(within(deletion).getByRole("button", { name: "Delete account" }));
  const confirmation = await screen.findByRole("dialog", { name: "Confirm it's you" });
  const password = within(confirmation).getByLabelText("Current password");

  await renderDirectoryRefresh(queryClient);

  expect(document.activeElement).toBe(password);
});

test("a directory refresh leaves the cursor where it was put in the delete dialog", async () => {
  const browserUser = userEvent.setup();
  installFetchHoldingRefresh();
  const { queryClient } = mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", { name: "Delete account for Target Person" }),
  );
  const deletion = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
  await browserUser.tab({ shift: true });
  const keep = within(deletion).getByRole("button", { name: "Keep account" });
  expect(document.activeElement).toBe(keep);

  await renderDirectoryRefresh(queryClient);

  expect(document.activeElement).toBe(keep);
});

test("a delete that couldn't be checked says so in its question, which stays open", async () => {
  const browserUser = userEvent.setup();
  let reads = 0;
  const calls = installFetch((request) => {
    if (request.path !== "/api/admin/users") return undefined;
    reads += 1;
    return reads === 1
      ? undefined
      : Response.json({ error: { code: "household_busy", message: "ignored" } }, { status: 503 });
  });
  mountAdmin();
  await browserUser.click(
    await screen.findByRole("button", { name: "Delete account for Target Person" }),
  );
  const deletion = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
  const input = within(deletion).getByLabelText<HTMLInputElement>("Type the account email");
  await browserUser.type(input, "target@example.test");
  await browserUser.click(within(deletion).getByRole("button", { name: "Delete account" }));
  await confirmCurrent(browserUser);

  // The list is read twice, a second apart, before it counts as failed.
  const alert = await within(deletion).findByRole("alert", {}, { timeout: 3_000 });
  expect(alert.textContent).toBe("Duckets is busy. Try again later.");
  expect(input.value).toBe("target@example.test");
  expect(calls.some(({ method }) => method === "DELETE")).toBe(false);
  // The page behind doesn't say it too.
  expect(screen.getAllByRole("alert")).toEqual([alert]);

  // Only the list's own message is left once the question is answered.
  await browserUser.click(within(deletion).getByRole("button", { name: "Keep account" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.getAllByRole("alert").map(({ textContent }) => textContent)).toEqual([
    "Duckets is busy. Try again later.",
  ]);
});

test("a list that fails behind the delete question still says so when the question doesn't", async () => {
  const browserUser = userEvent.setup();
  let reads = 0;
  installFetch((request) => {
    if (request.path !== "/api/admin/users") return undefined;
    reads += 1;
    return reads === 1
      ? undefined
      : Response.json({ error: { code: "household_busy", message: "ignored" } }, { status: 503 });
  });
  const { queryClient } = mountAdmin();
  await browserUser.click(
    await screen.findByRole("button", { name: "Delete account for Target Person" }),
  );
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["admin", "users"] });
  });

  expect((await screen.findByRole("alert")).textContent).toBe("Duckets is busy. Try again later.");
  expect(within(screen.getByRole("dialog")).queryByRole("alert")).toBeNull();
});

const withoutTarget = users.filter(({ id }) => id !== "target-1");
const serverError = () =>
  Response.json({ error: { code: "server_error", message: "ignored" } }, { status: 500 });

test.each([
  {
    how: "deleted",
    answer: () => new Response(null, { status: 204 }),
    left: withoutTarget,
    line: null,
  },
  {
    how: "deleted, though the answer was an error",
    answer: serverError,
    left: withoutTarget,
    line: /^Duckets couldn't finish deleting this account\..* The list below is current\.$/,
  },
])("once an account is $how, the cursor goes to the list's heading", async (outcome) => {
  const browserUser = userEvent.setup();
  let directory = users;
  installFetch((request) => {
    if (request.path === "/api/admin/users") return Response.json({ users: directory });
    if (request.method !== "DELETE") return undefined;
    directory = outcome.left;
    return outcome.answer();
  });
  mountAdmin();
  await screen.findByText("Target Person");
  await askToDelete(browserUser, "Target Person", "target@example.test");
  await confirmCurrent(browserUser);

  await waitFor(() => expect(screen.queryByText("Target Person")).toBeNull());
  await settle();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(screen.getByRole("heading", { name: "Duckets Admin" }));
  if (outcome.line) expect(screen.getByRole("alert").textContent).toMatch(outcome.line);
  else expect(screen.queryByRole("alert")).toBeNull();
});

test("a deleted account's row that can't be cleared yet doesn't keep the cursor", async () => {
  const browserUser = userEvent.setup();
  let deleted = false;
  installFetch((request) => {
    if (request.method === "DELETE") {
      deleted = true;
      return new Response(null, { status: 204 });
    }
    return request.path === "/api/admin/users" && deleted
      ? Response.json({ error: { code: "household_busy", message: "ignored" } }, { status: 503 })
      : undefined;
  });
  mountAdmin();
  await screen.findByText("Target Person");
  await askToDelete(browserUser, "Target Person", "target@example.test");
  await confirmCurrent(browserUser);

  await screen.findByRole("alert", {}, { timeout: 3_000 });
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(screen.getByRole("heading", { name: "Duckets Admin" }));
});

test("when the account had already gone, the cursor goes to the list's heading", async () => {
  const browserUser = userEvent.setup();
  let directory = users;
  const calls = installFetch((request) =>
    request.path === "/api/admin/users" ? Response.json({ users: directory }) : undefined,
  );
  mountAdmin();
  await screen.findByText("Target Person");
  await askToDelete(browserUser, "Target Person", "target@example.test");
  directory = withoutTarget;
  await confirmCurrent(browserUser);

  await screen.findByText("This person's access changed. Nothing was sent.");
  await settle();
  expect(document.activeElement).toBe(screen.getByRole("heading", { name: "Duckets Admin" }));
  expect(calls.some(({ method }) => method === "DELETE")).toBe(false);
});

test("a delete that failed returns the cursor to its button", async () => {
  const browserUser = userEvent.setup();
  installFetch((request) => (request.method === "DELETE" ? serverError() : undefined));
  mountAdmin();
  await screen.findByText("Target Person");
  await askToDelete(browserUser, "Target Person", "target@example.test");
  await confirmCurrent(browserUser);

  await screen.findByText(/^Duckets couldn't finish deleting this account\./);
  await settle();
  expect(document.activeElement).toBe(button("Delete account for Target Person"));
});

test("after a delete, a cursor moved while the list is read again stays where it was put", async () => {
  const browserUser = userEvent.setup();
  let release!: (response: Response) => void;
  let deleted = false;
  installFetch((request) => {
    if (request.method === "DELETE") {
      deleted = true;
      return serverError();
    }
    return request.path === "/api/admin/users" && deleted
      ? new Promise<Response>((resolve) => {
          release = resolve;
        })
      : undefined;
  });
  mountAdmin();
  await screen.findByText("Target Person");
  await askToDelete(browserUser, "Target Person", "target@example.test");
  await confirmCurrent(browserUser);
  await waitFor(() => expect(release).toBeDefined());
  const link = screen.getByRole("link", { name: "Sign-in log" });
  act(() => link.focus());

  await act(async () => release(Response.json({ users: withoutTarget })));
  await waitFor(() => expect(screen.queryByText("Target Person")).toBeNull());
  await settle();
  expect(document.activeElement).toBe(link);
});

test("the refresh after a delete is a new read", async () => {
  const browserUser = userEvent.setup();
  let resolveBackground!: (response: Response) => void;
  const background = new Promise<Response>((resolve) => {
    resolveBackground = resolve;
  });
  let directoryReads = 0;
  const calls = installFetch((request) => {
    if (request.path === "/api/admin/users") {
      directoryReads += 1;
      return directoryReads === 2
        ? background
        : Response.json({ users });
    }
    if (
      request.path === "/api/admin/users/target-1" &&
      request.method === "DELETE"
    ) {
      return Response.json(
        { error: { code: "server_error", message: "ignored" } },
        { status: 500 },
      );
    }
    return undefined;
  });
  const { queryClient } = mountAdmin();
  await screen.findByText("Target Person");
  await browserUser.click(
    screen.getByRole("button", { name: "Delete account for Target Person" }),
  );
  const deletion = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );

  const backgroundRead = queryClient.refetchQueries({
    queryKey: ["admin", "users"],
  });
  await waitFor(() => expect(directoryReads).toBe(2));
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Delete account" }),
  );
  await confirmCurrent(browserUser);

  await waitFor(() => expect(directoryReads).toBe(4));
  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/admin/users/target-1" && method === "DELETE",
    ),
  ).toHaveLength(1);
  resolveBackground(Response.json({ users }));
  await backgroundRead;
});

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

const rowButtons = [
  "Make Target Person an Admin",
  "Reset sign-in for Target Person",
  "Delete account for Target Person",
  "Stop Admin Two being an Admin",
];

test("a directory refresh keeps the buttons, which send nothing until it's done", async () => {
  const browserUser = userEvent.setup();
  let holding = false;
  let release!: (response: Response) => void;
  const held = new Promise<Response>((resolve) => {
    release = resolve;
  });
  const calls = installFetch((request) =>
    holding && request.path === "/api/admin/users" ? held : undefined,
  );
  const { queryClient } = mountAdmin();
  await screen.findByText("Target Person");
  const kept = ["Invite Admin", ...rowButtons].map(button);
  act(() => kept[1].focus());

  holding = true;
  await renderDirectoryRefresh(queryClient);
  expect(document.activeElement).toBe(kept[1]);
  for (const each of kept) {
    expect(each.isConnected).toBe(true);
    expect(each.getAttribute("aria-disabled")).toBe("true");
    await browserUser.click(each);
  }
  await settle();

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByRole("heading", { name: "Invite an Admin" })).toBeNull();
  expect(writes(calls)).toEqual([]);
  await act(async () => release(Response.json({ users })));
  await settle();
  expect(kept.map((each) => each.getAttribute("aria-disabled"))).toEqual(Array(5).fill("false"));
});

test("an Admin invite sends nothing while the directory refreshes", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetchHoldingRefresh();
  const { queryClient } = mountAdmin();
  await browserUser.click(await screen.findByRole("button", { name: "Invite Admin" }));
  await browserUser.type(screen.getByLabelText("Admin email"), "new@example.test");

  await renderDirectoryRefresh(queryClient);
  await browserUser.click(button("Create Admin invite"));
  await settle();

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(writes(calls)).toEqual([]);
});

test("a form's button looks off while another action is under way", async () => {
  const browserUser = userEvent.setup();
  let release!: (response: Response) => void;
  const held = new Promise<Response>((resolve) => {
    release = resolve;
  });
  installFetch((request) => (request.method === "PATCH" ? held : undefined));
  mountAdmin();
  await browserUser.click(await screen.findByRole("button", { name: "Invite Admin" }));
  const submit = button("Create Admin invite");

  await browserUser.click(button("Make Target Person an Admin"));
  await confirmCurrent(browserUser);
  expect(submit.getAttribute("aria-disabled")).toBe("true");

  await act(async () => release(new Response(null, { status: 204 })));
  await waitFor(() => expect(submit.getAttribute("aria-disabled")).toBe("false"));
});

test("Create Admin invite looks off while the list refreshes", async () => {
  const browserUser = userEvent.setup();
  let holding = false;
  let release!: (response: Response) => void;
  const held = new Promise<Response>((resolve) => {
    release = resolve;
  });
  installFetch((request) =>
    holding && request.path === "/api/admin/users" ? held : undefined,
  );
  const { queryClient } = mountAdmin();
  await browserUser.click(await screen.findByRole("button", { name: "Invite Admin" }));
  const submit = button("Create Admin invite");

  holding = true;
  await renderDirectoryRefresh(queryClient);
  expect(submit.getAttribute("aria-disabled")).toBe("true");

  await act(async () => release(Response.json({ users })));
  await waitFor(() => expect(submit.getAttribute("aria-disabled")).toBe("false"));
});

// Leaves every change to an account unanswered.
function unansweredChanges() {
  return installFetch((request) =>
    request.method !== "GET" && request.path.startsWith("/api/admin/")
      ? new Promise<Response>(() => undefined)
      : undefined,
  );
}

test.each([
  ["changing an Admin", "Make Target Person an Admin"],
  ["resetting a sign-in", "Reset sign-in for Target Person"],
  ["inviting an Admin", "Create Admin invite"],
])("a second click while busy sends nothing (%s)", async (_action, asks) => {
  const browserUser = userEvent.setup();
  const calls = unansweredChanges();
  mountAdmin();
  await screen.findByText("Target Person");
  const rows = rowButtons.map(button);
  if (asks === "Create Admin invite") {
    await browserUser.click(button("Invite Admin"));
    await browserUser.type(screen.getByLabelText("Admin email"), "new@example.test");
  }
  const asked = button(asks);
  await browserUser.click(asked);
  await confirmCurrent(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(document.activeElement).toBe(asked);

  for (const busy of [asked, ...rows]) {
    expect(busy.isConnected).toBe(true);
    expect(busy.getAttribute("aria-disabled")).toBe("true");
    await browserUser.click(busy);
  }
  await settle();

  expect(writes(calls)).toHaveLength(1);
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("an Admin invite's email keeps the cursor and can't be changed while it's sent", async () => {
  const browserUser = userEvent.setup();
  const calls = unansweredChanges();
  mountAdmin();
  await browserUser.click(await screen.findByRole("button", { name: "Invite Admin" }));
  const email = screen.getByLabelText<HTMLInputElement>("Admin email");
  await browserUser.type(email, "new@example.test{Enter}");
  await confirmCurrent(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  expect(document.activeElement).toBe(email);

  await browserUser.type(email, "x{Enter}");
  await settle();

  expect(email.readOnly).toBe(true);
  expect(email.value).toBe("new@example.test");
  expect(writes(calls)).toHaveLength(1);
  expect(screen.queryByRole("dialog")).toBeNull();
});

test.each(
  [
    "Make Target Person an Admin",
    "Stop Admin Two being an Admin",
    "Reset sign-in for Target Person",
    "Create Admin invite",
    "Create Admin invite, by Enter",
  ].flatMap((asked) => [
    [asked, "Cancel"],
    [asked, "Escape"],
  ]),
)(
  "cancelling the confirmation returns the cursor to the button that asked (%s, %s)",
  async (asked, way) => {
    const browserUser = userEvent.setup();
    const calls = installFetch();
    mountAdmin();
    await screen.findByText("Target Person");
    const byEnter = asked.endsWith("by Enter");
    let back: HTMLElement;
    if (asked.startsWith("Create Admin invite")) {
      await browserUser.click(button("Invite Admin"));
      await browserUser.type(screen.getByLabelText("Admin email"), "new@example.test");
      back = byEnter ? screen.getByLabelText("Admin email") : button("Create Admin invite");
    } else {
      back = button(asked);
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

test.each([
  "Make Target Person an Admin",
  "Reset sign-in for Target Person",
  "Create Admin invite",
])("cancelling the confirmation shows no error (%s)", async (asked) => {
  const browserUser = userEvent.setup();
  installFetch();
  mountAdmin();
  await screen.findByText("Target Person");
  if (asked === "Create Admin invite") {
    await browserUser.click(button("Invite Admin"));
    await browserUser.type(screen.getByLabelText("Admin email"), "new@example.test");
  }
  await browserUser.click(button(asked));
  const confirmation = await screen.findByRole("dialog", { name: "Confirm it's you" });

  await browserUser.click(within(confirmation).getByRole("button", { name: "Cancel" }));
  await settle();

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

async function rawNeededTo() {
  const dialog = await screen.findByRole("dialog", { name: "Confirm it's you" });
  return within(dialog).getByText(/^This is needed to/).textContent;
}

// Without the invisible marks around each name.
async function neededTo() {
  return (await rawNeededTo())?.replace(/[\u2068\u2069]/g, "");
}

async function askToInvite(browserUser: ReturnType<typeof userEvent.setup>, email: string) {
  await browserUser.click(button("Invite Admin"));
  await browserUser.type(screen.getByLabelText("Admin email"), email);
  await browserUser.click(button("Create Admin invite"));
}

async function askToDelete(
  browserUser: ReturnType<typeof userEvent.setup>,
  name: string,
  email: string,
) {
  await browserUser.click(button(`Delete account for ${name}`));
  const deletion = screen.getByRole("dialog");
  await browserUser.type(within(deletion).getByLabelText("Type the account email"), email);
  await browserUser.keyboard("{Enter}");
}

const confirmations = [
  {
    action: "making an Admin",
    ask: (browserUser: ReturnType<typeof userEvent.setup>) =>
      browserUser.click(button("Make Target Person an Admin")),
    line: "This is needed to make target@example.test (Target Person) an Admin, who can open every household on this server.",
  },
  {
    action: "stopping an Admin",
    ask: (browserUser: ReturnType<typeof userEvent.setup>) =>
      browserUser.click(button("Stop Admin Two being an Admin")),
    line: "This is needed to stop admin-two@example.test (Admin Two) being an Admin.",
  },
  {
    action: "inviting an Admin",
    ask: (browserUser: ReturnType<typeof userEvent.setup>) =>
      askToInvite(browserUser, "new@example.test"),
    line: "This is needed to invite new@example.test as an Admin, who can open every household on this server.",
  },
  {
    action: "resetting a sign-in",
    ask: (browserUser: ReturnType<typeof userEvent.setup>) =>
      browserUser.click(button("Reset sign-in for Target Person")),
    line: "This is needed to make a link that resets sign-in for target@example.test (Target Person).",
  },
  {
    action: "deleting an account",
    ask: (browserUser: ReturnType<typeof userEvent.setup>) =>
      askToDelete(browserUser, "Target Person", "target@example.test"),
    line: "This is needed to delete the account for target@example.test (Target Person).",
  },
];

test.each(confirmations)("the confirmation says what it's for ($action)", async ({ ask, line }) => {
  const browserUser = userEvent.setup();
  installFetch();
  mountAdmin();
  await screen.findByText("Target Person");

  await ask(browserUser);

  expect(await neededTo()).toBe(line);
});

test.each(confirmations)("a second confirmation says the same ($action)", async ({ ask, line }) => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) =>
    writes([request]).length > 0
      ? Response.json({ error: { code: "confirm_required", message: "ignored" } }, { status: 403 })
      : undefined,
  );
  mountAdmin();
  await screen.findByText("Target Person");

  await ask(browserUser);
  await confirmCurrent(browserUser);
  await waitFor(() => expect(writes(calls)).toHaveLength(1));
  await settle();

  expect(await neededTo()).toBe(line);
});

test("two people with the same name show their own emails", async () => {
  const browserUser = userEvent.setup();
  const pats = ["pat@example.test", "pat-two@example.test"];
  installFetch((request) =>
    request.path === "/api/admin/users"
      ? Response.json({
          users: [
            users[0],
            ...pats.map((email) => ({
              id: email,
              email,
              display_name: "Pat",
              is_admin: false,
              households: [],
            })),
          ],
        })
      : undefined,
  );
  mountAdmin();

  for (const [row, email] of pats.entries()) {
    const makes = await screen.findAllByRole("button", { name: "Make Pat an Admin" });
    await browserUser.click(makes[row]);
    expect(await neededTo()).toBe(
      `This is needed to make ${email} (Pat) an Admin, who can open every household on this server.`,
    );
    await browserUser.click(button("Cancel"));
    await settle();
  }
});

test("a name that looks like another person's email comes after the real one, each on its own", async () => {
  const browserUser = userEvent.setup();
  const name = "pat@example.test (\u05d3\u05e0\u05d4\u2028\u2069";
  installFetch((request) =>
    request.path === "/api/admin/users"
      ? Response.json({
          users: users.map((each) =>
            each.id === "target-1" ? { ...each, display_name: name } : each,
          ),
        })
      : undefined,
  );
  mountAdmin();
  const row = (await screen.findByText("target@example.test")).closest("li")!;

  await browserUser.click(within(row).getByRole("button", { name: /^Reset sign-in/ }));

  expect(await rawNeededTo()).toBe(
    "This is needed to make a link that resets sign-in for \u2068target@example.test\u2069 (\u2068pat@example.test (\u05d3\u05e0\u05d4 \u2069).",
  );
});

// The words are read once: what's sent is what they said, whatever happens on the page behind.
test("the confirmation still names what it sends after a list refresh and a second click", async () => {
  const browserUser = userEvent.setup();
  let directory = users;
  const calls = installFetch((request) => {
    if (request.path === "/api/admin/users") return Response.json({ users: directory });
    if (request.method === "PATCH") return new Response(null, { status: 204 });
    return undefined;
  });
  const { queryClient } = mountAdmin();
  await screen.findByText("Target Person");
  const other = button("Stop Admin Two being an Admin");
  await browserUser.click(button("Make Target Person an Admin"));
  const line =
    "This is needed to make target@example.test (Target Person) an Admin, who can open every household on this server.";
  expect(await neededTo()).toBe(line);

  // Someone else makes them an Admin meanwhile, under another name.
  directory = users.map((each) =>
    each.id === "target-1" ? { ...each, display_name: "Renamed", is_admin: true } : each,
  );
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["admin", "users"] });
  });
  await screen.findByText("Renamed");
  fireEvent.click(other);
  expect(await neededTo()).toBe(line);

  await confirmCurrent(browserUser);
  await waitFor(() =>
    expect(writes(calls)).toEqual([
      { path: "/api/admin/users/target-1", method: "PATCH", body: { admin: true } },
    ]),
  );
});

test("an uncertain delete reports a refresh failure instead of calling it current", async () => {
  const browserUser = userEvent.setup();
  let directoryReads = 0;
  installFetch((request) => {
    if (request.path === "/api/admin/users") {
      directoryReads += 1;
      if (directoryReads >= 3) {
        return Response.json(
          { error: { code: "household_unavailable", message: "ignored" } },
          { status: 503 },
        );
      }
      return Response.json({ users });
    }
    if (
      request.path === "/api/admin/users/target-1" &&
      request.method === "DELETE"
    ) {
      return Response.json(
        { error: { code: "server_error", message: "ignored" } },
        { status: 500 },
      );
    }
    return undefined;
  });
  mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", {
      name: "Delete account for Target Person",
    }),
  );
  const deletion = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Delete account" }),
  );
  await confirmCurrent(browserUser);

  expect(
    await screen.findByText(
      "Duckets couldn't finish deleting this account. It may have been removed from some households. The list couldn't be refreshed.",
      {},
      { timeout: 3_000 },
    ),
  ).not.toBeNull();
});

test("offline after a lost delete response, the page doesn't call the list current", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (
      request.path === "/api/admin/users/target-1" &&
      request.method === "DELETE"
    ) {
      onlineManager.setOnline(false);
      throw new TypeError("connection lost");
    }
    return undefined;
  });
  mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", {
      name: "Delete account for Target Person",
    }),
  );
  const deletion = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Delete account" }),
  );
  await confirmCurrent(browserUser);

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets couldn't finish deleting this account. It may have been removed from some households. The list couldn't be refreshed.",
  );
  // The first read and the check before the delete; nothing after it.
  expect(calls.filter(({ path }) => path === "/api/admin/users")).toHaveLength(2);
});

test("a pending delete keeps focus in its dialog", async () => {
  const browserUser = userEvent.setup();
  let resolveDelete!: (response: Response) => void;
  const deletionWrite = new Promise<Response>((resolve) => {
    resolveDelete = resolve;
  });
  const calls = installFetch((request) => {
    if (
      request.path === "/api/admin/users/target-1" &&
      request.method === "DELETE"
    ) {
      return deletionWrite;
    }
    return undefined;
  });
  mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", {
      name: "Delete account for Target Person",
    }),
  );
  const deletion = await screen.findByRole("dialog", { name: "Delete account for Target Person?" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Delete account" }),
  );
  await confirmCurrent(browserUser);
  await waitFor(() =>
    expect(
      calls.filter(
        ({ path, method }) =>
          path === "/api/admin/users/target-1" && method === "DELETE",
      ),
    ).toHaveLength(1),
  );

  await waitFor(() => expect(document.activeElement).toBe(deletion));
  await browserUser.tab();
  expect(document.activeElement).toBe(deletion);
  await browserUser.tab({ shift: true });
  expect(document.activeElement).toBe(deletion);

  resolveDelete(new Response(null, { status: 204 }));
});

test("an Admin invite link stays local and clears on close", async () => {
  const browserUser = userEvent.setup();
  const token = "admin-invite-token";
  vi.stubGlobal("navigator", { clipboard: { writeText: vi.fn(async () => undefined) } });
  const calls = installFetch((request) => {
    if (request.path === "/api/admin/invites" && request.method === "POST") {
      return Response.json(
        {
          id: "admin-invite-1",
          link: `/invite/admin.${token}`,
          expires_at: "2026-12-22T17:00:00+00:00",
        },
        { status: 201 },
      );
    }
    return undefined;
  });
  const { queryClient } = mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", { name: "Invite Admin" }),
  );
  await browserUser.type(screen.getByLabelText("Admin email"), "new-admin@example.test");
  await browserUser.click(screen.getByRole("button", { name: "Create Admin invite" }));
  await confirmCurrent(browserUser);

  const dialog = await screen.findByRole("dialog", { name: "Admin invite ready" });
  expect((within(dialog).getByLabelText("Admin invite link") as HTMLInputElement).value).toContain(
    token,
  );
  expect(
    JSON.stringify(
      queryClient.getQueryCache().getAll().map(({ queryKey, state }) => ({
        queryKey,
        data: state.data,
      })),
    ),
  ).not.toContain(token);
  expect(JSON.stringify(localStorage)).not.toContain(token);
  expect(JSON.stringify(sessionStorage)).not.toContain(token);

  await browserUser.click(within(dialog).getByRole("button", { name: "Close invite" }));
  expect(screen.queryByRole("dialog", { name: "Admin invite ready" })).toBeNull();
  expect(
    calls.filter(
      ({ path, method }) => path === "/api/admin/invites" && method === "POST",
    ),
  ).toHaveLength(1);
});

test("a reset link survives a same-account recheck and copies only on request", async () => {
  const browserUser = userEvent.setup();
  const token = "admin-reset-token";
  const writeText = vi.fn(async () => undefined);
  vi.stubGlobal("navigator", { clipboard: { writeText } });
  installFetch((request) => {
    if (
      request.path === "/api/admin/users/target-1/reset" &&
      request.method === "POST"
    ) {
      return Response.json(
        {
          link: `/reset/${token}`,
          expires_at: "2026-12-22T17:00:00+00:00",
        },
        { status: 201 },
      );
    }
    return undefined;
  });
  const { queryClient } = mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", {
      name: "Reset sign-in for Target Person",
    }),
  );
  await confirmCurrent(browserUser);
  const dialog = await screen.findByRole("dialog", { name: "Reset link ready" });
  const input = within(dialog).getByLabelText("Reset link") as HTMLInputElement;
  expect(document.activeElement).toBe(input);
  expect(input.value).toContain(token);
  expect(writeText).not.toHaveBeenCalled();
  // On the page before it says anything, so a screen reader reads out what it then says.
  const copied = within(dialog).getByRole("status");
  expect(copied.textContent).toBe("");

  await browserUser.click(within(dialog).getByRole("button", { name: "Copy" }));
  expect(writeText).toHaveBeenCalledWith(input.value);
  await waitFor(() => expect(copied.textContent).toBe("Link copied."));

  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] });
  });
  expect(screen.getByRole("dialog", { name: "Reset link ready" })).not.toBeNull();

  input.focus();
  await browserUser.tab({ shift: true });
  expect(document.activeElement).toBe(
    screen.getByRole("button", { name: "Close reset link" }),
  );
  await browserUser.tab();
  expect(document.activeElement).toBe(input);
  await browserUser.keyboard("{Escape}");
  expect(screen.queryByRole("dialog", { name: "Reset link ready" })).toBeNull();
  expect(document.activeElement).toBe(
    screen.getByRole("button", { name: "Reset sign-in for Target Person" }),
  );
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
  installFetch((request) =>
    request.path.endsWith("/reset")
      ? Response.json(
          {
            link: `/reset/for-${request.path.split("/").at(-2)}`,
            expires_at: "2026-12-22T17:00:00+00:00",
          },
          { status: 201 },
        )
      : undefined,
  );
  mountAdmin();
  await screen.findByText("Target Person");
  const reset = async (name: string) => {
    await browserUser.click(button(`Reset sign-in for ${name}`));
    await confirmCurrent(browserUser);
    return screen.findByRole("dialog", { name: "Reset link ready" });
  };

  const first = await reset("Target Person");
  const link = within(first).getByLabelText<HTMLInputElement>("Reset link");
  await browserUser.click(within(first).getByRole("button", { name: "Copy" }));
  expect(button("Copying…").disabled).toBe(true);
  // The cursor is on the link, all of it selected.
  expect(document.activeElement).toBe(link);
  expect([link.disabled, link.selectionStart, link.selectionEnd]).toEqual([
    false,
    0,
    link.value.length,
  ]);
  await browserUser.click(button("Close reset link"));
  await browserUser.keyboard("{Escape}");
  await settle();

  expect(screen.getAllByRole("dialog")).toEqual([first]);
  expect(button("Close reset link").disabled).toBe(true);
  expect(link.value).toContain("for-target-1");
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
  else await browserUser.click(button("Close reset link"));
  expect(screen.queryByRole("dialog")).toBeNull();

  // The next link's box says nothing about the last one.
  const next = await reset("Admin Two");
  expect(within(next).getByLabelText<HTMLInputElement>("Reset link").value).toContain(
    "for-admin-2",
  );
  expect(within(next).getByRole("status").textContent).toBe("");
  expect(button("Copy").disabled).toBe(false);
});

test("a copy that fails says how to copy the link", async () => {
  const browserUser = userEvent.setup();
  vi.stubGlobal("navigator", {
    clipboard: { writeText: () => Promise.reject(new Error("not allowed")) },
  });
  installFetch((request) =>
    request.path.endsWith("/reset")
      ? Response.json(
          { link: "/reset/made-up", expires_at: "2026-12-22T17:00:00+00:00" },
          { status: 201 },
        )
      : undefined,
  );
  mountAdmin();
  await browserUser.click(
    await screen.findByRole("button", { name: "Reset sign-in for Target Person" }),
  );
  await confirmCurrent(browserUser);
  const dialog = await screen.findByRole("dialog", { name: "Reset link ready" });

  await browserUser.click(within(dialog).getByRole("button", { name: "Copy" }));

  await waitFor(() =>
    expect(within(dialog).getByRole("status").textContent).toBe(
      "Couldn't copy. Select the link and copy it.",
    ),
  );
  expect(within(dialog).getByRole<HTMLButtonElement>("button", { name: "Copy" }).disabled).toBe(
    false,
  );
});

test("a late reset-link response after unmount does not refetch or navigate", async () => {
  const browserUser = userEvent.setup();
  let resolveWrite!: (response: Response) => void;
  const write = new Promise<Response>((resolve) => {
    resolveWrite = resolve;
  });
  const calls = installFetch((request) => {
    if (
      request.path === "/api/admin/users/target-1/reset" &&
      request.method === "POST"
    ) {
      return write;
    }
    return undefined;
  });
  const { view } = mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", {
      name: "Reset sign-in for Target Person",
    }),
  );
  await confirmCurrent(browserUser);
  await waitFor(() =>
    expect(
      calls.filter(
        ({ path, method }) =>
          path === "/api/admin/users/target-1/reset" && method === "POST",
      ),
    ).toHaveLength(1),
  );
  const listReads = calls.filter(
    ({ path, method }) => path === "/api/admin/users" && method === "GET",
  ).length;

  view.unmount();
  await act(async () => {
    resolveWrite(
      Response.json(
        { link: "/reset/late-reset-token", expires_at: "2026-12-22T17:00:00+00:00" },
        { status: 201 },
      ),
    );
    await Promise.resolve();
  });

  expect(
    calls.filter(
      ({ path, method }) => path === "/api/admin/users" && method === "GET",
    ).length,
  ).toBe(listReads);
  expect(screen.queryByText("late-reset-token")).toBeNull();
});

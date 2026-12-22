import { onlineManager, QueryClient } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { authChangeStorageKey, pageNavigation } from "../api/client";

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
    const deletion = await screen.findByRole("dialog", { name: "Delete account" });
    expect(
      within(deletion).getByRole("button", { name: "Confirm deletion" }),
    ).toHaveProperty("disabled", true);
    await browserUser.type(
      within(deletion).getByLabelText("Type the account email"),
      "target@example.test",
    );
    await browserUser.click(
      within(deletion).getByRole("button", { name: "Confirm deletion" }),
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
    const deletion = await screen.findByRole("dialog", { name: "Delete account" });
    await browserUser.type(
      within(deletion).getByLabelText("Type the account email"),
      "target@example.test",
    );
    await browserUser.click(
      within(deletion).getByRole("button", { name: "Confirm deletion" }),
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
  [
    "households_locked",
    409,
    "Unlock every household before making a Duckets Admin.",
  ],
  ["household_busy", 503, "Duckets is busy. Try again later."],
  ["last_admin", 409, "Keep at least one Duckets Admin."],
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
        name: "Make Target Person a Duckets Admin",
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

test.each([
  [
    "Stop Admin Two being a Duckets Admin",
    "Unlock every household before removing a Duckets Admin.",
  ],
  [
    "Stop being a Duckets Admin",
    "Unlock every household before you stop being a Duckets Admin.",
  ],
])(
  "%s is refused while households are locked",
  async (actionName, expected) => {
    const browserUser = userEvent.setup();
    const calls = installFetch((request) => {
      if (
        request.path.startsWith("/api/admin/users/") &&
        request.method === "PATCH"
      ) {
        return Response.json(
          { error: { code: "households_locked", message: "ignored" } },
          { status: 409 },
        );
      }
      return undefined;
    });
    mountAdmin();

    await browserUser.click(
      await screen.findByRole("button", { name: actionName }),
    );
    await confirmCurrent(browserUser);

    expect((await screen.findByRole("alert")).textContent).toBe(expected);
    const write = calls.find(
      ({ path, method }) =>
        path.startsWith("/api/admin/users/") && method === "PATCH",
    );
    expect(write?.body).toEqual({ admin: false });
  },
);

test("the signed-in Admin can step down after the last-Admin check", async () => {
  const browserUser = userEvent.setup();
  const calls = installFetch((request) => {
    if (
      request.path === "/api/admin/users/user-1" &&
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
    await screen.findByRole("button", { name: "Stop being a Duckets Admin" }),
  );
  await confirmCurrent(browserUser);

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Keep at least one Duckets Admin.",
  );
  expect(
    calls.filter(
      ({ path, method }) =>
        path === "/api/admin/users/user-1" && method === "PATCH",
    ),
  ).toHaveLength(1);
});

test("a successful step-down clears Admin UI after a same-account refresh", async () => {
  const browserUser = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  let isAdmin = true;
  const calls = installFetch((request) => {
    if (request.path === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: isAdmin,
        has_password: true,
        totp_on: false,
      });
    }
    if (
      request.path === "/api/admin/users/user-1" &&
      request.method === "PATCH"
    ) {
      isAdmin = false;
      return new Response(null, { status: 204 });
    }
    return undefined;
  });
  mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", { name: "Stop being a Duckets Admin" }),
  );
  await confirmCurrent(browserUser);

  await waitFor(() => expect(assign).toHaveBeenCalledWith("/me/security"));
  expect(screen.queryByText("target@example.test")).toBeNull();
  expect(calls.filter(({ path }) => path === "/api/auth/me")).toHaveLength(2);
});

test.each(["online", "offline", "after leaving for another page"] as const)(
  "stepping down loads My security even when the refresh fails (%s)",
  async (when) => {
    const browserUser = userEvent.setup();
    const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
    const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
    const failures: Array<(error: unknown) => void> = [];
    let steppedDown = false;
    installFetch((request) => {
      if (request.path === "/api/admin/users/user-1" && request.method === "PATCH") {
        steppedDown = true;
        if (when === "offline") onlineManager.setOnline(false);
        return new Response(null, { status: 204 });
      }
      if (request.path === "/api/auth/state" && steppedDown) {
        return new Promise<Response>((_resolve, reject) => failures.push(reject));
      }
      return undefined;
    });
    window.history.replaceState({}, "", "/households/new");
    window.history.pushState({}, "", "/admin/users");
    mountAdmin();

    await browserUser.click(
      await screen.findByRole("button", { name: "Stop being a Duckets Admin" }),
    );
    await confirmCurrent(browserUser);
    await waitFor(() => expect(failures).toHaveLength(1));
    if (when === "after leaving for another page") {
      await act(async () => {
        const popped = new Promise((resolve) =>
          window.addEventListener("popstate", resolve, { once: true }),
        );
        window.history.back();
        await popped;
      });
      await screen.findByLabelText("Name");
    }
    expect(localStorage.getItem(authChangeStorageKey)).toBeNull();
    failures[0]!(new TypeError("Failed to fetch"));

    if (when === "after leaving for another page") {
      await waitFor(() => expect(reload).toHaveBeenCalledOnce());
      expect(assign).not.toHaveBeenCalled();
    } else {
      await waitFor(() => expect(assign).toHaveBeenCalledExactlyOnceWith("/me/security"));
      expect(reload).not.toHaveBeenCalled();
    }
    expect(localStorage.getItem(authChangeStorageKey)).not.toBeNull();
    expect(screen.queryByText("target@example.test")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  },
);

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
  const deletion = await screen.findByRole("dialog", { name: "Delete account" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Confirm deletion" }),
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
  const deletion = await screen.findByRole("dialog", { name: "Delete account" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Confirm deletion" }),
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

test("losing Duckets Admin access loads My security", async () => {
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
  const dialog = await screen.findByRole("dialog", { name: "Delete account" });
  const input = within(dialog).getByLabelText("Type the account email");
  expect(document.activeElement).toBe(input);
  await browserUser.tab({ shift: true });
  expect(document.activeElement).toBe(
    within(dialog).getByRole("button", { name: "Cancel" }),
  );
  await browserUser.tab();
  expect(document.activeElement).toBe(input);
  await browserUser.keyboard("{Escape}");

  expect(screen.queryByRole("dialog", { name: "Delete account" })).toBeNull();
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
    const deletion = await screen.findByRole("dialog", { name: "Delete account" });
    const input = within(deletion).getByLabelText("Type the account email");
    await browserUser.type(input, "target@example.test");
    const confirmDeletion = within(deletion).getByRole("button", { name: "Confirm deletion" });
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
  const deletion = await screen.findByRole("dialog", { name: "Delete account" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Confirm deletion" }),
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
  expect(screen.getByRole("button", { name: "Invite Duckets Admin" })).not.toBeNull();
  act(() => {
    void queryClient.refetchQueries({ queryKey: ["admin", "users"] });
  });
  // The page has rendered the read once the invite button is gone.
  await waitFor(() =>
    expect(screen.queryByRole("button", { name: "Invite Duckets Admin" })).toBeNull(),
  );
}

test("a directory refresh leaves the cursor in the confirmation", async () => {
  const browserUser = userEvent.setup();
  installFetchHoldingRefresh();
  const { queryClient } = mountAdmin();

  await browserUser.click(
    await screen.findByRole("button", { name: "Delete account for Target Person" }),
  );
  const deletion = await screen.findByRole("dialog", { name: "Delete account" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(within(deletion).getByRole("button", { name: "Confirm deletion" }));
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
  const deletion = await screen.findByRole("dialog", { name: "Delete account" });
  await browserUser.tab({ shift: true });
  const cancel = within(deletion).getByRole("button", { name: "Cancel" });
  expect(document.activeElement).toBe(cancel);

  await renderDirectoryRefresh(queryClient);

  expect(document.activeElement).toBe(cancel);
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
  const deletion = await screen.findByRole("dialog", { name: "Delete account" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );

  const backgroundRead = queryClient.refetchQueries({
    queryKey: ["admin", "users"],
  });
  await waitFor(() => expect(directoryReads).toBe(2));
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Confirm deletion" }),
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
  const deletion = await screen.findByRole("dialog", { name: "Delete account" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Confirm deletion" }),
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
  const deletion = await screen.findByRole("dialog", { name: "Delete account" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Confirm deletion" }),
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
  const deletion = await screen.findByRole("dialog", { name: "Delete account" });
  await browserUser.type(
    within(deletion).getByLabelText("Type the account email"),
    "target@example.test",
  );
  await browserUser.click(
    within(deletion).getByRole("button", { name: "Confirm deletion" }),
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
    await screen.findByRole("button", { name: "Invite Duckets Admin" }),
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

  await browserUser.click(within(dialog).getByRole("button", { name: "Copy" }));
  expect(writeText).toHaveBeenCalledWith(input.value);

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

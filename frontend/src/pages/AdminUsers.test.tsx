import { QueryClient } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";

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
  [409, "last_admin", "Keep at least one Duckets Admin. Nothing was deleted."],
  [
    409,
    "cannot_delete_self",
    "You can't delete the account you're signed in with. Nothing was deleted.",
  ],
  [
    503,
    "household_busy",
    "Duckets is busy. Try again later. Nothing was deleted.",
  ],
  [
    503,
    "household_unavailable",
    "This household can't be opened. Try again later. Nothing was deleted.",
  ],
])(
  "a delete refusal %s/%s is fixed, refreshed and not repeated",
  async (status, code, expected) => {
    const browserUser = userEvent.setup();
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
    expect(calls.filter(({ path }) => path === "/api/admin/users")).toHaveLength(2);
    expect(window.location.pathname).toBe("/admin/users");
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
  expect(input.value).toContain(token);
  expect(writeText).not.toHaveBeenCalled();

  await browserUser.click(within(dialog).getByRole("button", { name: "Copy" }));
  expect(writeText).toHaveBeenCalledWith(input.value);

  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ["auth", "snapshot"] });
  });
  expect(screen.getByRole("dialog", { name: "Reset link ready" })).not.toBeNull();

  await browserUser.click(
    screen.getByRole("button", { name: "Close reset link" }),
  );
  expect(screen.queryByRole("dialog", { name: "Reset link ready" })).toBeNull();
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

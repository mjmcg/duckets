import {
  focusManager,
  onlineManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { api, pageNavigation, requestConfirmation } from "../api/client";
import { AuthGate, type AuthUser, refreshAuth, useAuth } from "./AuthGate";

function Account() {
  const { user } = useAuth();
  return <h1>{user?.id}</h1>;
}

function RefreshAccount() {
  const { refresh, user } = useAuth();
  return (
    <>
      <h1>{user?.id}</h1>
      <button type="button" onClick={() => void refresh().catch(() => undefined)}>
        Refresh account
      </button>
    </>
  );
}

function DraftWork() {
  const { user } = useAuth();
  const [draft, setDraft] = useState("");
  return (
    <>
      <h1>{user?.id}</h1>
      <label htmlFor="draft-work">Draft work</label>
      <input
        id="draft-work"
        value={draft}
        onChange={(event) => setDraft(event.target.value)}
      />
      <button
        type="button"
        onClick={() => void requestConfirmation().catch(() => undefined)}
      >
        Open confirmation
      </button>
    </>
  );
}

beforeEach(() => {
  window.history.replaceState({}, "", "/h/known");
});

afterEach(() => {
  vi.useRealTimers();
  focusManager.setFocused(undefined);
  onlineManager.setOnline(true);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
});

test("an account switch clears data and loads the current page", async () => {
  let userId = "user-1";
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: userId,
        email: `${userId}@example.test`,
        display_name: userId,
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <RefreshAccount />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("heading", { name: "user-1" })).not.toBeNull();
  queryClient.setQueryData(["household", "known", "old-account"], "stale");
  userId = "user-2";
  await userEvent.click(screen.getByRole("button", { name: "Refresh account" }));

  await waitFor(() => expect(reload).toHaveBeenCalledOnce());
  expect(screen.queryByRole("heading", { name: "user-2" })).toBeNull();
  expect(queryClient.getQueryData(["household", "known", "old-account"])).toBeUndefined();
});

test("an account switch discards an open confirmation", async () => {
  let userId = "user-1";
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: userId,
        email: `${userId}@example.test`,
        display_name: userId,
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    if (input === "/api/protected") {
      return Response.json(
        { error: { code: "confirm_required", message: "ignored" } },
        { status: 403 },
      );
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <RefreshAccount />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });

  const action = api.send("POST", "/api/protected", { value: 1 });
  const rejected = expect(action).rejects.toMatchObject({ code: "confirm_required" });
  await screen.findByRole("dialog", { name: "Confirm it's you" });
  userId = "user-2";
  await userEvent.click(screen.getByRole("button", { name: "Refresh account" }));

  await rejected;
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(reload).toHaveBeenCalledOnce();
});

// Another person has signed in from another tab, and this one hasn't noticed yet.
test("a press on a page loaded for someone else does nothing, and loads the page again", async () => {
  let userId = "user-1";
  let done = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: userId,
        email: `${userId}@example.test`,
        display_name: userId,
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    if (input === "/api/protected") {
      if (new Headers(init?.headers).get("X-Duckets-Person") !== userId) {
        return Response.json(
          { error: { code: "person_changed", message: "ignored" } },
          { status: 409 },
        );
      }
      done += 1;
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <Account />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });
  await api.send("POST", "/api/protected");
  expect(done).toBe(1);

  userId = "user-2";
  await act(async () => {
    await expect(api.send("POST", "/api/protected")).rejects.toMatchObject({
      code: "person_changed",
    });
  });

  expect(done).toBe(1);
  expect(reload).toHaveBeenCalledOnce();
  expect(screen.queryByRole("heading")).toBeNull();
  expect(localStorage.length).toBe(0); // the new person's own tabs aren't told to load again
});

test("a late signed_out answer cannot clear a newer identity", async () => {
  let resolveLate!: (response: Response) => void;
  const late = new Promise<Response>((resolve) => {
    resolveLate = resolve;
  });
  let userId = "user-1";
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: userId,
        email: `${userId}@example.test`,
        display_name: userId,
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    if (input === "/api/auth/late") return late;
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <RefreshAccount />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });

  const answer = api.get("/api/auth/late");
  const rejected = expect(answer).rejects.toBeTruthy();
  userId = "user-2";
  await userEvent.click(screen.getByRole("button", { name: "Refresh account" }));
  await waitFor(() => expect(reload).toHaveBeenCalledOnce());
  resolveLate(
    Response.json(
      { error: { code: "signed_out", message: "ignored" } },
      { status: 401 },
    ),
  );

  await rejected;
  expect(screen.queryByRole("heading", { name: "Sign in" })).toBeNull();
});

test("a late confirm_required answer cannot open a dialog for a newer identity", async () => {
  let resolveLate!: (response: Response) => void;
  const late = new Promise<Response>((resolve) => {
    resolveLate = resolve;
  });
  let userId = "user-1";
  const onConfirmation = vi.fn((event: Event) => {
    const detail = (event as CustomEvent<{ handled: boolean; reject: (error: unknown) => void }>)
      .detail;
    detail.handled = true;
    detail.reject(new Error("late confirmation"));
  });
  window.addEventListener("duckets:confirm-required", onConfirmation);
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: userId,
        email: `${userId}@example.test`,
        display_name: userId,
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    if (input === "/api/auth/late") return late;
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <RefreshAccount />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });

  const answer = api.send("POST", "/api/auth/late", { value: 1 });
  const rejected = expect(answer).rejects.toBeTruthy();
  userId = "user-2";
  await userEvent.click(screen.getByRole("button", { name: "Refresh account" }));
  await waitFor(() => expect(reload).toHaveBeenCalledOnce());
  resolveLate(
    Response.json(
      { error: { code: "confirm_required", message: "ignored" } },
      { status: 403 },
    ),
  );

  await rejected;
  expect(onConfirmation).not.toHaveBeenCalled();
  window.removeEventListener("duckets:confirm-required", onConfirmation);
});

test("an older auth refresh cannot overwrite a newer refresh", async () => {
  let resolveOldState!: (response: Response) => void;
  const oldState = new Promise<Response>((resolve) => {
    resolveOldState = resolve;
  });
  let stateCalls = 0;
  let userId = "user-1";
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      stateCalls += 1;
      if (stateCalls === 2) return oldState;
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: userId,
        email: `${userId}@example.test`,
        display_name: userId,
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <Account />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });

  const older = refreshAuth(queryClient);
  userId = "user-2";
  await act(() => refreshAuth(queryClient));
  resolveOldState(Response.json({ setup_needed: false, signed_in: false }));

  await expect(older).resolves.toBeNull();
  expect(queryClient.getQueryData<AuthUser>(["auth", "me"])?.id).toBe("user-2");
});

const noticeText = "Can't check sign-in. Duckets will keep trying.";

type Answer = () => Response | Promise<Response>;

const unavailable: Answer = () =>
  Response.json(
    { error: { code: "household_unavailable", message: "ignored" } },
    { status: 503 },
  );

const unreachable: Answer = () => Promise.reject(new TypeError("Failed to fetch"));

// A gate around a page with a field. The test changes the server's answers as it goes.
function renderDraft({
  path = "/h/known",
  ...first
}: { path?: string; signedIn?: boolean; state?: Answer; me?: Answer } = {}) {
  const account = { id: "user-1", is_admin: true };
  const server: { signedIn: boolean; state?: Answer; me?: Answer } = {
    signedIn: true,
    ...first,
  };
  let checks = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      checks += 1;
      return server.state?.() ??
        Response.json({ setup_needed: false, signed_in: server.signedIn });
    }
    if (input === "/api/auth/me") {
      return server.me?.() ??
        Response.json({
          ...account,
          email: `${account.id}@example.test`,
          display_name: account.id,
          has_password: true,
          totp_on: false,
        });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[path]}>
        <AuthGate>
          <DraftWork />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { account, server, checks: () => checks };
}

function returnToWindow() {
  act(() => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
  });
}

async function settle() {
  await act(() => new Promise<void>((resolve) => setTimeout(resolve, 10)));
}

async function typeDraft() {
  const draft = await screen.findByLabelText("Draft work") as HTMLInputElement;
  await userEvent.type(draft, "Half-filled");
  return draft;
}

function expectSameDraft(draft: HTMLInputElement) {
  expect(screen.getByLabelText("Draft work")).toBe(draft);
  expect(draft.value).toBe("Half-filled");
}

test.each([
  ["/state answers 503", { state: unavailable }],
  ["/state can't be reached", { state: unreachable }],
  ["/me answers 503", { me: unavailable }],
])(
  "a failed recheck keeps the page, what's typed and an open confirmation (%s)",
  async (_name, failure) => {
    const { server } = renderDraft();
    const draft = await typeDraft();
    await userEvent.click(screen.getByRole("button", { name: "Open confirmation" }));
    await screen.findByRole("dialog", { name: "Confirm it's you" });

    Object.assign(server, failure);
    returnToWindow();

    expect((await screen.findByText(noticeText)).closest("[role=status]")).not.toBeNull();
    expectSameDraft(draft);
    expect(screen.getByRole("dialog", { name: "Confirm it's you" })).not.toBeNull();

    Object.assign(server, { state: undefined, me: undefined });
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));

    await waitFor(() => expect(screen.queryByText(noticeText)).toBeNull());
    expect(screen.getByRole("status").textContent).toBe("");
    expectSameDraft(draft);
    expect(screen.getByRole("dialog", { name: "Confirm it's you" })).not.toBeNull();
  },
);

test("a failed recheck tries again every 30 seconds until it gets an answer", async () => {
  vi.useFakeTimers();
  const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
  const { server, checks } = renderDraft();
  await pass(0);
  expect(screen.getByRole("heading", { name: "user-1" })).not.toBeNull();
  await pass(120_000);
  expect(checks()).toBe(1);

  server.state = unavailable;
  returnToWindow();
  await pass(0);
  expect(checks()).toBe(2);
  await pass(29_000);
  expect(checks()).toBe(2);
  await pass(1_000);
  expect(checks()).toBe(3);

  act(() => focusManager.setFocused(false));
  await pass(120_000);
  expect(checks()).toBe(3);

  act(() => focusManager.setFocused(true));
  await pass(0);
  expect(checks()).toBe(4);
  server.state = undefined;
  await pass(30_000);
  expect(checks()).toBe(5);
  await pass(1);
  expect(screen.queryByText(noticeText)).toBeNull();
  await pass(120_000);
  expect(checks()).toBe(5);
});

test("an automatic check that fails again changes the button, not what's read out", async () => {
  vi.useFakeTimers();
  const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
  const { server, checks } = renderDraft();
  await pass(0);
  // There before the notice, so a screen reader reads out what it then says.
  const region = screen.getByRole("status");
  expect(region.textContent).toBe("");

  server.state = unavailable;
  returnToWindow();
  await pass(0);
  expect(screen.getByRole("status")).toBe(region);
  expect(region.textContent).toBe(noticeText);
  const retry = screen.getByRole("button", { name: "Try again" });
  expect(region.contains(retry)).toBe(false);
  const changed = vi.fn();
  const watch = new MutationObserver(changed);
  watch.observe(region, { attributes: true, characterData: true, childList: true, subtree: true });

  let answer!: () => void;
  server.state = () =>
    new Promise((resolve) => {
      answer = () => resolve(unavailable());
    });
  await pass(30_000);
  expect(checks()).toBe(3);
  await pass(1);
  expect(retry.textContent).toBe("Trying again…");
  expect(region.textContent).toBe(noticeText);

  answer();
  await pass(1);
  expect(retry.textContent).toBe("Try again");
  expect(region.textContent).toBe(noticeText);
  expect(changed).not.toHaveBeenCalled();
  watch.disconnect();
});

test.each<[string, (gate: ReturnType<typeof renderDraft>) => void, string]>([
  [
    "signed out",
    ({ server }) => {
      server.signedIn = false;
    },
    "/sign-in?next=%2Fh%2Fknown",
  ],
  [
    "signed out part way through",
    ({ server }) => {
      server.me = () =>
        Response.json(
          { error: { code: "sign_in_required", message: "ignored" } },
          { status: 401 },
        );
    },
    "/sign-in?next=%2Fh%2Fknown",
  ],
  [
    "someone else",
    ({ account }) => {
      account.id = "user-2";
    },
    "/h/known",
  ],
  [
    "no longer an Admin",
    ({ account }) => {
      account.is_admin = false;
    },
    "/h/known",
  ],
])("after a failed recheck, an answer of %s takes the page away", async (_name, change, loaded) => {
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  const gate = renderDraft();
  const draft = await typeDraft();
  gate.server.state = unavailable;
  returnToWindow();
  await screen.findByText(noticeText);
  expect(load).not.toHaveBeenCalled();

  gate.server.state = undefined;
  change(gate);
  await userEvent.click(screen.getByRole("button", { name: "Try again" }));

  await waitFor(() => expect(load).toHaveBeenCalledWith(loaded));
  expect(draft.isConnected).toBe(false);
  expect(screen.queryByDisplayValue("Half-filled")).toBeNull();
  expect(screen.queryByRole("heading", { name: /^user-/ })).toBeNull();
});

test("a failed recheck while offline shows the notice, and Try again asks again", async () => {
  const { server, checks } = renderDraft();
  const draft = await typeDraft();
  server.state = unreachable;
  act(() => onlineManager.setOnline(false));
  returnToWindow();

  await screen.findByText(noticeText);
  expect(checks()).toBe(2);
  await userEvent.click(screen.getByRole("button", { name: "Try again" }));

  await waitFor(() => expect(checks()).toBe(3));
  await settle();
  expect(screen.getByText(noticeText)).not.toBeNull();
  expectSameDraft(draft);
});

test.each([
  [
    "the notice",
    async () => {
      const { server } = renderDraft();
      await typeDraft();
      server.state = unavailable;
      returnToWindow();
      await screen.findByText(noticeText);
      return server;
    },
  ],
  [
    "Can't read your account",
    async () => {
      const { server } = renderDraft({
        me: () => Promise.resolve(new Response(null, { status: 204 })),
      });
      await screen.findByRole("heading", { name: "Can't read your account" });
      return server;
    },
  ],
])("Try again on %s says it's working until the answer comes", async (_name, open) => {
  const server = await open();
  const retry = await screen.findByRole("button", { name: "Try again" });
  expect(retry.querySelector("svg")).toBeNull();

  let answer!: () => void;
  server.state = () =>
    new Promise((resolve) => {
      answer = () => resolve(Response.json({ setup_needed: false, signed_in: true }));
    });
  await userEvent.click(retry);

  expect(retry.isConnected).toBe(true);
  expect(retry.textContent).toBe("Trying again…");
  expect(retry.querySelector("svg")).not.toBeNull();
  // As before: it can still be pressed, and keeps the cursor.
  expect(retry).toHaveProperty("disabled", false);
  expect(document.activeElement).toBe(retry);

  Object.assign(server, { state: undefined, me: undefined });
  await act(async () => answer());
  await waitFor(() => expect(retry.isConnected).toBe(false));
  expect(screen.getByLabelText("Draft work")).not.toBeNull();
});

test("reconnecting checks at once", async () => {
  const { server, checks } = renderDraft();
  const draft = await typeDraft();
  server.state = unreachable;
  act(() => onlineManager.setOnline(false));
  returnToWindow();
  await screen.findByText(noticeText);

  server.state = undefined;
  act(() => onlineManager.setOnline(true));

  await waitFor(() => expect(screen.queryByText(noticeText)).toBeNull());
  expect(checks()).toBe(3);
  expectSameDraft(draft);
});

test("signing in doesn't remount the page", async () => {
  const { server } = renderDraft({ path: "/reset/made-up-token", signedIn: false });
  const draft = await typeDraft();

  server.signedIn = true;
  returnToWindow();

  await screen.findByRole("heading", { name: "user-1" });
  expectSameDraft(draft);
});

test("the first check failing shows the retry screen", async () => {
  const { server } = renderDraft({ state: unavailable });

  expect(await screen.findByRole("heading", { name: "Can't check sign-in" })).not.toBeNull();
  expect(screen.queryByText(noticeText)).toBeNull();
  expect(screen.queryByLabelText("Draft work")).toBeNull();

  server.state = undefined;
  await userEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(await screen.findByLabelText("Draft work")).not.toBeNull();
});

test("a public page shows no notice", async () => {
  const { server, checks } = renderDraft({ path: "/reset/made-up-token", signedIn: false });
  const draft = await typeDraft();
  server.state = unavailable;
  returnToWindow();
  await waitFor(() => expect(checks()).toBe(2));
  await settle();

  expect(screen.getByRole("status").textContent).toBe("");
  expectSameDraft(draft);
});

test("after another tab signs out, no protected content renders before the reload", async () => {
  let stateCalls = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      stateCalls += 1;
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "user-1@example.test",
        display_name: "user-1",
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <Account />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });
  queryClient.setQueryData(["household", "known", "private"], "private data");

  act(() => {
    window.dispatchEvent(new StorageEvent("storage", {
      key: "duckets.authChange",
      newValue: "another-tab",
      storageArea: localStorage,
    }));
  });

  expect(queryClient.getQueryData(["household", "known", "private"])).toBeUndefined();
  expect(reload).toHaveBeenCalledOnce();
  expect(stateCalls).toBe(1);
  expect(screen.queryByRole("heading", { name: "user-1" })).toBeNull();
  expect(screen.queryByText("Checking sign-in…")).toBeNull();
});

test("another account in /me loads the current page", async () => {
  let userId = "user-1";
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: userId,
        email: `${userId}@example.test`,
        display_name: userId,
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <RefreshAccount />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });
  userId = "user-2";

  await userEvent.click(screen.getByRole("button", { name: "Refresh account" }));

  await waitFor(() => expect(reload).toHaveBeenCalledOnce());
  expect(queryClient.getQueryData(["auth", "state"])).toEqual({
    setup_needed: false,
    signed_in: true,
  });
});

test("an ordinary recheck does not discard a successful write", async () => {
  let resolveWrite!: (response: Response) => void;
  const write = new Promise<Response>((resolve) => {
    resolveWrite = resolve;
  });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "user-1@example.test",
        display_name: "user-1",
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    if (input === "/api/auth/write") return write;
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <Account />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });

  const saved = api.send("POST", "/api/auth/write", { value: 1 });
  await act(() => refreshAuth(queryClient));
  resolveWrite(Response.json({ saved: true }));

  await expect(saved).resolves.toEqual({ saved: true });
});

test("returning to the tab rechecks auth state and /me", async () => {
  let stateCalls = 0;
  let meCalls = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      stateCalls += 1;
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      meCalls += 1;
      return Response.json({
        id: "user-1",
        email: "user-1@example.test",
        display_name: `user-1-${meCalls}`,
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <Account />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });

  focusManager.setFocused(false);
  act(() => focusManager.setFocused(true));

  await waitFor(() => {
    expect(stateCalls).toBe(2);
    expect(meCalls).toBe(2);
  });
  expect(reload).not.toHaveBeenCalled();
  expect(assign).not.toHaveBeenCalled();
});

test("returning to the tab keeps a half-filled form and an open confirmation", async () => {
  let stateCalls = 0;
  let meCalls = 0;
  let resolveRecheck!: (response: Response) => void;
  const recheck = new Promise<Response>((resolve) => {
    resolveRecheck = resolve;
  });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      stateCalls += 1;
      if (stateCalls === 2) return recheck;
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      meCalls += 1;
      return Response.json({
        id: "user-1",
        email: "user-1@example.test",
        display_name: "user-1",
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <DraftWork />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Draft work"), "Half-filled");
  await user.click(screen.getByRole("button", { name: "Open confirmation" }));
  await screen.findByRole("dialog", { name: "Confirm it's you" });

  focusManager.setFocused(false);
  act(() => focusManager.setFocused(true));
  await waitFor(() => expect(stateCalls).toBe(2));

  expect((screen.getByLabelText("Draft work") as HTMLInputElement).value).toBe("Half-filled");
  expect(screen.getByRole("dialog", { name: "Confirm it's you" })).not.toBeNull();
  expect(screen.queryByText("Checking sign-in…")).toBeNull();

  resolveRecheck(Response.json({ setup_needed: false, signed_in: true }));
  await waitFor(() => expect(meCalls).toBe(2));
  expect((screen.getByLabelText("Draft work") as HTMLInputElement).value).toBe("Half-filled");
  expect(screen.getByRole("dialog", { name: "Confirm it's you" })).not.toBeNull();
});

test("returning to the tab rechecks and loads sign-in after expiry", async () => {
  let signedIn = true;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: signedIn });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "user-1@example.test",
        display_name: "user-1",
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <Account />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });
  signedIn = false;

  focusManager.setFocused(false);
  act(() => focusManager.setFocused(true));

  await waitFor(() => {
    expect(assign).toHaveBeenCalledWith("/sign-in?next=%2Fh%2Fknown");
  });
});

test("a page restored from the page cache reloads", async () => {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "user-1@example.test",
        display_name: "user-1",
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <Account />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });
  pageNavigation.load("/h/elsewhere");
  reload.mockClear();
  const event = new Event("pageshow");
  Object.defineProperty(event, "persisted", { value: true });

  act(() => window.dispatchEvent(event));

  expect(reload).toHaveBeenCalledOnce();
});

test("a restored page renders nothing protected before the reload", async () => {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "user-1@example.test",
        display_name: "user-1",
        is_admin: false,
        has_password: true,
        totp_on: false,
      });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const reload = vi.spyOn(pageNavigation, "reload").mockImplementation(() => undefined);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <AuthGate>
          <Account />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByRole("heading", { name: "user-1" });
  const event = new Event("pageshow");
  Object.defineProperty(event, "persisted", { value: true });

  act(() => window.dispatchEvent(event));

  expect(reload).toHaveBeenCalledOnce();
  expect(screen.queryByRole("heading", { name: "user-1" })).toBeNull();
  expect(screen.queryByText("Checking sign-in…")).toBeNull();
});

function RoleAccount() {
  const { refresh, user } = useAuth();
  return (
    <>
      <h1>{user?.is_admin ? "Duckets Admin" : "Account"}</h1>
      <button type="button" onClick={() => void refresh().catch(() => undefined)}>
        Check again
      </button>
    </>
  );
}

function renderRoleGate(path: string, account: { isAdmin: boolean }) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/state") {
      return Response.json({ setup_needed: false, signed_in: true });
    }
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "user-1@example.test",
        display_name: "user-1",
        is_admin: account.isAdmin,
        has_password: true,
        totp_on: false,
      });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  const load = vi.spyOn(pageNavigation, "load").mockImplementation(() => undefined);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>
        <AuthGate>
          <RoleAccount />
        </AuthGate>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { load, queryClient };
}

async function checkAgain() {
  await userEvent.click(screen.getByRole("button", { name: "Check again" }));
}

test("losing Duckets Admin on another page loads it again without the directory", async () => {
  const account = { isAdmin: true };
  const { load, queryClient } = renderRoleGate("/h/known", account);
  await screen.findByRole("heading", { name: "Duckets Admin" });
  queryClient.setQueryData(["admin", "users"], {
    users: [{ email: "target@example.test" }],
  });
  account.isAdmin = false;

  await checkAgain();

  await waitFor(() => expect(load).toHaveBeenCalledExactlyOnceWith("/h/known"));
  expect(queryClient.getQueryData(["admin", "users"])).toBeUndefined();
  expect(screen.queryByRole("heading")).toBeNull();
});

test("losing Duckets Admin under /admin loads My security", async () => {
  const account = { isAdmin: true };
  const { load } = renderRoleGate("/admin/users", account);
  await screen.findByRole("heading", { name: "Duckets Admin" });
  account.isAdmin = false;

  await checkAgain();

  await waitFor(() => expect(load).toHaveBeenCalledExactlyOnceWith("/me/security"));
});

test("becoming a Duckets Admin doesn't load", async () => {
  const account = { isAdmin: false };
  const { load } = renderRoleGate("/h/known", account);
  await screen.findByRole("heading", { name: "Account" });
  account.isAdmin = true;

  await checkAgain();

  await screen.findByRole("heading", { name: "Duckets Admin" });
  expect(load).not.toHaveBeenCalled();
});

test("someone promoted and then demoted loads once", async () => {
  const account = { isAdmin: false };
  const { load } = renderRoleGate("/h/known", account);
  await screen.findByRole("heading", { name: "Account" });
  account.isAdmin = true;
  await checkAgain();
  await screen.findByRole("heading", { name: "Duckets Admin" });
  account.isAdmin = false;

  await checkAgain();

  await waitFor(() => expect(load).toHaveBeenCalledExactlyOnceWith("/h/known"));
});

test("losing Duckets Admin after signing in again in the same tab loads once", async () => {
  const account = { isAdmin: true };
  const { load } = renderRoleGate("/h/known", account);
  await screen.findByRole("heading", { name: "Duckets Admin" });
  act(() => {
    window.dispatchEvent(new CustomEvent("duckets:signed-out"));
  });
  await screen.findByRole("heading", { name: "Account" });
  await checkAgain();
  await screen.findByRole("heading", { name: "Duckets Admin" });
  account.isAdmin = false;

  await checkAgain();

  await waitFor(() => expect(load).toHaveBeenCalledOnce());
});

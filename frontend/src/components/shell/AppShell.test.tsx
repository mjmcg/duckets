import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { api, pageNavigation } from "../../api/client";
import { AppShell } from "./AppShell";
import { usePanel, type PanelSection } from "./PanelContext";

function Page() {
  const [detail, setDetail] = useState("Page detail");
  usePanel([{ title: "Page notes", content: <p>{detail}</p> }]);
  return <button onClick={() => setDetail("Updated detail")}>Update page</button>;
}

function renderShell(page = <Page />, initialEntry = "/h/known") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  queryClient.setQueryData(["auth", "me"], {
    id: "user-1",
    email: "alex@example.test",
    display_name: "Alex",
    is_admin: true,
    has_password: true,
    totp_on: false,
  });

  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/h/:householdId" element={<AppShell />}>
            <Route index element={page} />
            <Route path="accounts" element={<h1>Accounts &amp; Imports</h1>} />
            <Route path="settings/people" element={<h1>People &amp; roles</h1>} />
          </Route>
          <Route path="/sign-in" element={<h1>Sign in</h1>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return queryClient;
}

beforeEach(() => {
  localStorage.clear();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: true,
        has_password: true,
        totp_on: false,
      });
    }
    if (input === "/api/households") {
      return Response.json({ households: [{ id: "known", name: "Known household" }] });
    }
    if (input === "/api/auth/sign-out" && init?.method === "POST") {
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
});

afterEach(() => vi.unstubAllGlobals());

test("links to the available household and account screens and disables later screens", () => {
  renderShell();
  const nav = within(screen.getByRole("navigation"));

  expect(nav.getAllByRole("link")).toHaveLength(6);
  expect(nav.getByRole("link", { name: "Where You Stand" }).getAttribute("href")).toBe("/h/known");
  expect(nav.getByRole("link", { name: "Accounts & Imports" }).getAttribute("href")).toBe(
    "/h/known/accounts",
  );
  expect(nav.getByRole("link", { name: "Settings" }).getAttribute("href")).toBe(
    "/h/known/settings",
  );
  expect(nav.getByRole("link", { name: "People & roles" }).getAttribute("href")).toBe(
    "/h/known/settings/people",
  );
  expect(nav.getByRole("link", { name: "My security" }).getAttribute("href")).toBe(
    "/me/security",
  );
  expect(nav.getByRole("link", { name: "Duckets Admin" }).getAttribute("href")).toBe(
    "/admin/users",
  );
  for (const name of ["Portfolio", "Plan", "Reports"]) {
    const item = nav.getByRole("button", { name });
    expect(item).toHaveProperty("disabled", true);
    expect(item.getAttribute("title")).toBe("Coming later");
  }
});

test("renders the same shell outside a household without a household switcher", () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  queryClient.setQueryData(["auth", "me"], {
    id: "user-1",
    email: "alex@example.test",
    display_name: "Alex",
    is_admin: true,
    has_password: true,
    totp_on: false,
  });

  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/me/security"]}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/me/security" element={<h1>My security</h1>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );

  const nav = within(screen.getByRole("navigation"));
  expect(screen.getByRole("heading", { name: "My security" })).not.toBeNull();
  expect(nav.getByRole("link", { name: "My security" })).not.toBeNull();
  expect(nav.getByRole("link", { name: "Duckets Admin" })).not.toBeNull();
  expect(nav.queryByRole("link", { name: "Where You Stand" })).toBeNull();
  expect(screen.queryByLabelText("Household")).toBeNull();
});

// The menu knows only whether someone is an Admin, so an Editor's and a Viewer's are the same.
test("an Editor or a Viewer sees no People & roles or Duckets Admin", () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  queryClient.setQueryData(["auth", "me"], { id: "user-1", is_admin: false });

  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/h/known"]}>
        <Routes>
          <Route path="/h/:householdId" element={<AppShell />}>
            <Route index element={<h1>Where You Stand</h1>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );

  const nav = within(screen.getByRole("navigation"));
  expect(nav.getAllByRole("link").map(({ textContent }) => textContent)).toEqual([
    "Where You Stand",
    "Accounts & Imports",
    "Settings",
    "My security",
  ]);
});

test("hides the global Admin link for a non-Admin", () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  queryClient.setQueryData(["auth", "me"], {
    id: "user-1",
    email: "alex@example.test",
    display_name: "Alex",
    is_admin: false,
    has_password: true,
    totp_on: false,
  });

  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/me/security"]}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/me/security" element={<h1>My security</h1>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );

  const nav = within(screen.getByRole("navigation"));
  expect(nav.getByRole("link", { name: "My security" })).not.toBeNull();
  expect(nav.queryByRole("link", { name: "Duckets Admin" })).toBeNull();
});

test("marks only the exact household page active", async () => {
  renderShell(<h1>People &amp; roles</h1>, "/h/known/settings/people");
  const nav = within(screen.getByRole("navigation"));

  expect(
    nav.getByRole("link", { name: "People & roles" }).getAttribute("aria-current"),
  ).toBe("page");
  expect(
    nav.getByRole("link", { name: "Settings" }).getAttribute("aria-current"),
  ).toBeNull();
});

test("shows, updates, and clears the active page's panel sections", async () => {
  const user = userEvent.setup();
  renderShell();
  const panel = within(screen.getByRole("complementary", { name: "Details" }));

  expect(panel.getByRole("heading", { name: "Page notes" })).not.toBeNull();
  expect(panel.getByText("Page detail")).not.toBeNull();
  await user.click(screen.getByRole("button", { name: "Update page" }));
  expect(panel.getByText("Updated detail")).not.toBeNull();
  await user.click(screen.getByRole("link", { name: "Accounts & Imports" }));
  expect(screen.getByRole("heading", { name: "Accounts & Imports" })).not.toBeNull();
  expect(panel.queryByRole("heading", { name: "Page notes" })).toBeNull();
});

test("unmounting an older panel publisher does not clear newer sections", async () => {
  const previous = [{ title: "Previous detail", content: "Previous content" }];
  const active = [{ title: "Active detail", content: "Active content" }];

  function Publish({ sections }: { sections: PanelSection[] }) {
    usePanel(sections);
    return null;
  }

  function OverlappingPublishers() {
    const [showPrevious, setShowPrevious] = useState(true);
    return (
      <>
        {showPrevious && <Publish sections={previous} />}
        <Publish sections={active} />
        <button onClick={() => setShowPrevious(false)}>Dismiss previous publisher</button>
      </>
    );
  }

  renderShell(<OverlappingPublishers />);
  const panel = within(screen.getByRole("complementary", { name: "Details" }));
  expect(panel.getByRole("heading", { name: "Active detail" })).not.toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Dismiss previous publisher" }));
  expect(panel.getByRole("heading", { name: "Active detail" })).not.toBeNull();
});

test("shows the signed-in person's name", async () => {
  renderShell();

  expect(await screen.findByText("Alex")).not.toBeNull();
  expect(screen.getByText("alex@example.test")).not.toBeNull();
});

test("signing out clears cached data and leaves protected routes", async () => {
  const user = userEvent.setup();
  const assign = vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const queryClient = renderShell();
  queryClient.setQueryData(["old-account", "balances"], { secret: "stale" });
  localStorage.setItem("duckets.lastHousehold", "known");

  await user.click(screen.getByRole("button", { name: "Sign out" }));

  expect(assign).toHaveBeenCalledWith("/sign-in?next=%2Fh%2Fknown");
  expect(queryClient.getQueryData(["old-account", "balances"])).toBeUndefined();
  expect(localStorage.getItem("duckets.lastHousehold")).toBe("known");
  const requestCount = vi.mocked(fetch).mock.calls.length;

  await expect(api.get("/api/auth/next-step")).rejects.toThrow("Page is leaving");
  expect(fetch).toHaveBeenCalledTimes(requestCount);
  expect(fetch).toHaveBeenCalledWith(
    "/api/auth/sign-out",
    expect.objectContaining({ method: "POST" }),
  );
});

test("a sign-out failure uses fixed local text and stays in the shell", async () => {
  const user = userEvent.setup();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (input === "/api/auth/me") {
      return Response.json({
        id: "user-1",
        email: "alex@example.test",
        display_name: "Alex",
        is_admin: true,
        has_password: true,
        totp_on: false,
      });
    }
    if (input === "/api/households") {
      return Response.json({ households: [{ id: "known", name: "Known household" }] });
    }
    if (input === "/api/auth/sign-out") {
      return Response.json(
        { error: { code: "busy_try_again", message: "<strong>server text</strong>" } },
        { status: 503 },
      );
    }
    throw new Error(`Unexpected fetch: ${String(input)}`);
  }));
  renderShell();

  await user.click(screen.getByRole("button", { name: "Sign out" }));

  expect((await screen.findByRole("alert")).textContent).toBe(
    "Duckets is busy. Try again later.",
  );
  expect(window.location.pathname).not.toBe("/sign-in");
});

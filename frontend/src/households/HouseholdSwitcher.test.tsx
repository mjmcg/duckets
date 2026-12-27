import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState, type ReactNode } from "react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
} from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { api } from "../api/client";
import {
  HouseholdLayout,
  householdKey,
  useHouseholdId,
} from "./HouseholdContext";
import { HouseholdSwitcher } from "./HouseholdSwitcher";

type Household = { id: string; name: string };

const alpha = { id: "a", name: "Alpha" };
const beta = { id: "b", name: "Beta" };

function householdResponse(households: Household[]) {
  return Response.json({ households });
}

function stubHouseholds(...households: Household[]) {
  vi.stubGlobal("fetch", vi.fn(async () => householdResponse(households)));
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((complete) => {
    resolve = complete;
  });
  return { promise, resolve };
}

function renderHousehold(path: string, page: ReactNode = <h1>Household page</h1>) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/h/:householdId" element={<HouseholdLayout />}>
            <Route
              path="settings/*"
              element={
                <>
                  <HouseholdSwitcher />
                  {page}
                </>
              }
            />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const householdButton = (name: string) =>
  screen.findByRole("button", { name: `Household: ${name}. Switch household` });
const list = () => screen.queryByRole("group", { name: "Households" });

async function choose(from: string, to: string) {
  await userEvent.click(await householdButton(from));
  await userEvent.click(screen.getByRole("link", { name: to }));
}

function LocationPage() {
  const location = useLocation();
  return <p>{`${location.pathname}${location.search}${location.hash}`}</p>;
}

function ProbePage() {
  const householdId = useHouseholdId();
  const query = useQuery({
    queryKey: householdKey(householdId, "probe"),
    queryFn: () => api.household(householdId).get<{ label: string }>("/probe"),
  });
  return <p>{query.data?.label ?? "Loading probe"}</p>;
}

function StatefulPage() {
  const [label, setLabel] = useState("Original state");
  return (
    <>
      <p>{label}</p>
      <button type="button" onClick={() => setLabel("Changed state")}>
        Change state
      </button>
    </>
  );
}

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

test("shows the open household, and lists them by name with that one checked", async () => {
  stubHouseholds(alpha, beta);
  renderHousehold("/h/a/settings");

  const button = await householdButton("Alpha");
  expect(button.textContent).toBe("Alpha");
  expect(screen.getByText("Household")).not.toBeNull();
  await userEvent.click(button);
  const links = within(list()!).getAllByRole("link");
  expect(links.map((link) => link.textContent)).toEqual(["Alpha", "Beta"]);
  expect(links.map((link) => link.getAttribute("aria-current"))).toEqual(["true", null]);
  expect(links.map((link) => link.querySelector("svg") !== null)).toEqual([true, false]);
});

test("isn't there for someone with one household", async () => {
  stubHouseholds(alpha);
  renderHousehold("/h/a/settings");

  expect(await screen.findByRole("heading", { name: "Household page" })).not.toBeNull();
  expect(screen.queryByText("Household")).toBeNull();
  expect(screen.queryByRole("button")).toBeNull();
});

test("choosing another household opens its Household page", async () => {
  stubHouseholds({ id: "a/b", name: "Alpha" }, beta);
  renderHousehold("/h/a%2Fb/settings/not-built-yet?x=1#fragment", <LocationPage />);

  await choose("Alpha", "Beta");

  await waitFor(() => expect(screen.getByText("/h/b/settings/household")).not.toBeNull());
});

test("the cursor is on the household button of the page drawn afresh", async () => {
  stubHouseholds(alpha, beta);
  renderHousehold("/h/a/settings");
  const previous = await householdButton("Alpha");
  expect(document.activeElement).toBe(document.body);

  await choose("Alpha", "Beta");

  const next = await householdButton("Beta");
  expect(next).not.toBe(previous);
  expect(document.activeElement).toBe(next);
  expect(list()).toBeNull();
});

test("choosing the open one only closes the list", async () => {
  stubHouseholds(alpha, beta);
  renderHousehold("/h/a/settings/not-built-yet?x=1", <LocationPage />);

  await choose("Alpha", "Alpha");

  expect(list()).toBeNull();
  expect(document.activeElement).toBe(await householdButton("Alpha"));
  expect(screen.getByText("/h/a/settings/not-built-yet?x=1")).not.toBeNull();
});

test("query keys carry the household id", async () => {
  const heldProbe = deferred<Response>();
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path === "/api/households") return householdResponse([alpha, beta]);
    if (path === "/api/households/a/probe") {
      return Response.json({ label: "First household data" });
    }
    if (path === "/api/households/b/probe") return heldProbe.promise;
    throw new Error(`Unexpected request: ${path}`);
  });
  vi.stubGlobal("fetch", fetch);

  renderHousehold("/h/a/settings", <ProbePage />);

  expect(await screen.findByText("First household data")).not.toBeNull();
  await choose("Alpha", "Beta");

  await waitFor(() =>
    expect(fetch.mock.calls.some(([path]) => path === "/api/households/b/probe")).toBe(true),
  );
  expect(screen.queryByText("First household data")).toBeNull();
  expect(screen.getByText("Loading probe")).not.toBeNull();
});

test("switching households resets a page's local state", async () => {
  const user = userEvent.setup();
  stubHouseholds(alpha, beta);
  renderHousehold("/h/a/settings", <StatefulPage />);

  await user.click(await screen.findByRole("button", { name: "Change state" }));
  expect(screen.getByText("Changed state")).not.toBeNull();
  await choose("Alpha", "Beta");

  await waitFor(() => expect(screen.getByText("Original state")).not.toBeNull());
});

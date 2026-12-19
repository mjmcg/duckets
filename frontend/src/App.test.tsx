import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "./App";

type Household = { id: string; name: string };

function stubHouseholds(households: Household[]) {
  const fetch = vi.fn(async () => Response.json({ households }));
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

test("/ goes to the last household", async () => {
  localStorage.setItem("duckets.lastHousehold", "b");
  window.history.replaceState({}, "", "/");
  stubHouseholds([
    { id: "a", name: "First" },
    { id: "b", name: "Last opened" },
  ]);

  render(<App />);

  expect(await screen.findByRole("heading", { name: "Where You Stand" })).not.toBeNull();
  expect(window.location.pathname).toBe("/h/b");
});

test("/ goes to the first household when none was stored", async () => {
  window.history.replaceState({}, "", "/");
  stubHouseholds([
    { id: "a", name: "First" },
    { id: "b", name: "Second" },
  ]);

  render(<App />);

  expect(await screen.findByRole("heading", { name: "Where You Stand" })).not.toBeNull();
  expect(window.location.pathname).toBe("/h/a");
});

test("/ goes to create when there are no households", async () => {
  window.history.replaceState({}, "", "/");
  stubHouseholds([]);

  render(<App />);

  expect(await screen.findByRole("heading", { name: "Create a household" })).not.toBeNull();
  expect(window.location.pathname).toBe("/households/new");
});

test("a stored household that is not listed is ignored", async () => {
  localStorage.setItem("duckets.lastHousehold", "removed");
  window.history.replaceState({}, "", "/");
  stubHouseholds([{ id: "current", name: "Current" }]);

  render(<App />);

  expect(await screen.findByRole("heading", { name: "Where You Stand" })).not.toBeNull();
  expect(window.location.pathname).toBe("/h/current");
});

test("an unknown path goes to / and chooses a household", async () => {
  window.history.replaceState({}, "", "/not-a-route");
  stubHouseholds([{ id: "first", name: "First" }]);

  render(<App />);

  await waitFor(() => expect(window.location.pathname).toBe("/h/first"));
  expect(screen.getByRole("heading", { name: "Where You Stand" })).not.toBeNull();
});

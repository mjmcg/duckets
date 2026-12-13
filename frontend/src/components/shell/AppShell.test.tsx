import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { MemoryRouter, Route, Routes } from "react-router";
import { beforeEach, expect, test } from "vitest";
import { AppShell } from "./AppShell";
import { usePanel } from "./PanelContext";

function Page() {
  const [detail, setDetail] = useState("Page detail");
  usePanel([{ title: "Page notes", content: <p>{detail}</p> }]);
  return <button onClick={() => setDetail("Updated detail")}>Update page</button>;
}

function renderShell() {
  render(
    <MemoryRouter>
      <Routes>
        <Route element={<AppShell />}>
          <Route index element={<Page />} />
          <Route path="accounts" element={<h1>Accounts &amp; Imports</h1>} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => localStorage.clear());

test("links to the three available screens and disables later screens", () => {
  renderShell();
  const nav = within(screen.getByRole("navigation"));

  expect(nav.getAllByRole("link")).toHaveLength(3);
  expect(nav.getByRole("link", { name: "Where You Stand" }).getAttribute("href")).toBe("/");
  expect(nav.getByRole("link", { name: "Accounts & Imports" }).getAttribute("href")).toBe("/accounts");
  expect(nav.getByRole("link", { name: "Settings" }).getAttribute("href")).toBe("/settings");
  for (const name of ["Portfolio", "Plan", "Reports"]) {
    const item = nav.getByRole("button", { name });
    expect(item).toHaveProperty("disabled", true);
    expect(item.getAttribute("title")).toBe("Coming later");
  }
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

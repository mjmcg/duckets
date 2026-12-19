import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { SidePanel } from "./SidePanel";

const sections = [
  { title: "Coming up", content: <p>Sample event</p> },
  { title: "Watch", content: <p>Sample alert</p> },
];

beforeEach(() => localStorage.clear());
afterEach(() => vi.restoreAllMocks());

test("renders the supplied section titles", () => {
  render(<SidePanel sections={sections} />);

  expect(screen.getByRole("heading", { name: "Coming up" })).not.toBeNull();
  expect(screen.getByRole("heading", { name: "Watch" })).not.toBeNull();
});

test("remembers collapse and expand across remounts", async () => {
  const user = userEvent.setup();
  const panel = render(<SidePanel sections={sections} />);

  await user.click(screen.getByRole("button", { name: "Collapse side panel" }));
  expect(localStorage.getItem("duckets.panel.collapsed")).toBe("true");
  panel.unmount();

  const collapsed = render(<SidePanel sections={sections} />);
  const expand = screen.getByRole("button", { name: "Expand side panel" });
  expect(expand.getAttribute("aria-expanded")).toBe("false");
  expect(screen.queryByRole("heading", { name: "Coming up" })).toBeNull();
  await user.click(expand);
  collapsed.unmount();

  render(<SidePanel sections={sections} />);
  expect(screen.getByRole("heading", { name: "Coming up" })).not.toBeNull();
});

test("storage refusal leaves the panel usable", async () => {
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
    throw new DOMException("Blocked", "SecurityError");
  });
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new DOMException("Blocked", "SecurityError");
  });
  const user = userEvent.setup();

  render(<SidePanel sections={sections} />);

  expect(screen.getByRole("heading", { name: "Coming up" })).not.toBeNull();
  await user.click(screen.getByRole("button", { name: "Collapse side panel" }));
  expect(screen.queryByRole("heading", { name: "Coming up" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Expand side panel" }));
  expect(screen.getByRole("heading", { name: "Coming up" })).not.toBeNull();
});

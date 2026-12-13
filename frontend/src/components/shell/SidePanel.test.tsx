import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test } from "vitest";
import { SidePanel } from "./SidePanel";

const sections = [
  { title: "Coming up", content: <p>Sample event</p> },
  { title: "Watch", content: <p>Sample alert</p> },
];

beforeEach(() => localStorage.clear());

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

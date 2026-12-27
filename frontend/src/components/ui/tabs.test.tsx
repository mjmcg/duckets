import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { Link, MemoryRouter } from "react-router";
import { expect, test } from "vitest";
import { Tabs, useTab } from "./tabs";

const fruit = [
  { value: "apple", label: "Apple" },
  { value: "pear", label: "Pear" },
  { value: "plum", label: "Plum" },
] as const;

function Message() {
  const [said, setSaid] = useState(false);
  return said ? <p>Saved.</p> : <button onClick={() => setSaid(true)}>Save</button>;
}

function Page() {
  const [open, setOpen] = useTab(["apple", "pear", "plum"], "pear");
  return (
    <>
      <Link to="/fruit">The page</Link>
      <Link to="/fruit?tab=plum">Its plums</Link>
      <Tabs name="Fruit" open={open} tabs={fruit} onOpen={setOpen}>
        <p>About {open}</p>
        <Message />
      </Tabs>
    </>
  );
}

function show(address = "/fruit") {
  render(
    <MemoryRouter initialEntries={[address]}>
      <Page />
    </MemoryRouter>,
  );
  return userEvent.setup();
}

const tab = (name: string) => screen.getByRole("tab", { name });
const openTab = () => screen.getByRole("tab", { selected: true }).textContent;

test("the tab list has a name, and the panel has its tab's", () => {
  show();

  expect(screen.getByRole("tablist", { name: "Fruit" })).not.toBeNull();
  const panel = screen.getByRole("tabpanel", { name: "Pear" });
  expect(panel.textContent).toContain("About pear");
  expect(tab("Pear").getAttribute("aria-controls")).toBe(panel.id);
  // The others' panels aren't in the page.
  expect(tab("Apple").getAttribute("aria-controls")).toBeNull();
  expect(tab("Plum").getAttribute("aria-controls")).toBeNull();
  expect(screen.getAllByRole("tab").map(({ textContent }) => textContent)).toEqual([
    "Apple",
    "Pear",
    "Plum",
  ]);
});

test("a press opens a tab", async () => {
  const user = show();

  await user.click(tab("Plum"));

  expect(openTab()).toBe("Plum");
  expect(screen.getByRole("tabpanel", { name: "Plum" }).textContent).toContain("About plum");
});

test.each([
  ["{ArrowRight}", "Plum"],
  ["{ArrowLeft}", "Apple"],
  ["{ArrowRight}{ArrowRight}", "Apple"],
  ["{ArrowLeft}{ArrowLeft}", "Plum"],
  ["{Home}", "Apple"],
  ["{End}", "Plum"],
])("%s moves to a tab and opens it", async (keys, name) => {
  const user = show();
  tab("Pear").focus();

  await user.keyboard(keys);

  expect(document.activeElement).toBe(tab(name));
  expect(openTab()).toBe(name);
  expect(screen.getByRole("tabpanel", { name })).not.toBeNull();
});

test("another key, or one pressed with Alt or Command, is the browser's", async () => {
  const user = show();
  tab("Pear").focus();

  await user.keyboard("{ArrowDown}x{Alt>}{ArrowLeft}{/Alt}{Meta>}{ArrowRight}{/Meta}");

  expect(openTab()).toBe("Pear");
});

test("Tab goes to the open tab, its panel and what's in it", async () => {
  const user = show();
  screen.getByRole("link", { name: "Its plums" }).focus();

  await user.tab();
  expect(document.activeElement).toBe(tab("Pear"));
  await user.tab();
  const panel = screen.getByRole("tabpanel");
  expect(document.activeElement).toBe(panel);
  expect(panel.className).not.toContain("outline-none");
  await user.tab();
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Save" }));
});

test("a panel with nothing to press in it is reached with Tab", async () => {
  const user = show();
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(within(screen.getByRole("tabpanel")).queryByRole("button")).toBeNull();
  tab("Pear").focus();

  await user.tab();

  expect(document.activeElement).toBe(screen.getByRole("tabpanel", { name: "Pear" }));
});

test.each([
  ["/fruit", "Pear"],
  ["/fruit?tab=plum", "Plum"],
  ["/fruit?tab=apple", "Apple"],
  ["/fruit?tab=stone", "Pear"],
  ["/fruit?tab=", "Pear"],
  ["/fruit?tab=PLUM", "Pear"],
])("%s opens on %s", (address, name) => {
  show(address);

  expect(openTab()).toBe(name);
});

test.each([
  ["The page", "Pear"],
  ["Its plums", "Plum"],
])("a link to the page while it's open sets the tab, the second time too: %s", async (link, name) => {
  const user = show();

  for (const _time of [1, 2]) {
    await user.click(tab("Apple"));
    expect(openTab()).toBe("Apple");
    await user.click(screen.getByRole("link", { name: link }));
    expect(openTab()).toBe(name);
  }
});

test("going to another tab takes away what the first one said", async () => {
  const user = show();
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(screen.getByText("Saved.")).not.toBeNull();

  await user.click(tab("Plum"));
  expect(screen.queryByText("Saved.")).toBeNull();
  await user.click(tab("Pear"));
  expect(screen.queryByText("Saved.")).toBeNull();
});

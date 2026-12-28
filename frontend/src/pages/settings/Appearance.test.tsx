import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import script from "../../../../assets/appearance.js?raw";
import { Appearance } from "./Appearance";

const MODE = "duckets.appearance.mode";
const SIZE = "duckets.appearance.textSize";
const root = document.documentElement;

const group = (name: string) => within(screen.getByRole("radiogroup", { name }));
// Its label's words, after its picture.
const nameOf = (radio: Element | null) =>
  (radio as HTMLInputElement).labels![0].lastChild!.textContent;
const chosen = (name: string) =>
  group(name)
    .getAllByRole("radio")
    .filter((radio) => (radio as HTMLInputElement).checked)
    .map(nameOf);
const look = () => [chosen("Light or dark"), chosen("Text size")].flat();
const pick = (group_: string, name: string) =>
  userEvent.click(group(group_).getByRole("radio", { name }));

beforeEach(() => {
  localStorage.clear();
  new Function(script)(); // as index.html loads it, before the page
});

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
  window.dispatchEvent(new StorageEvent("storage", { key: null }));
});

test("offers light, dark or auto, and four text sizes, for this device only", () => {
  render(<Appearance />);

  expect(screen.getByRole("heading", { level: 2, name: "Appearance" })).not.toBeNull();
  expect(
    screen.getByText("These change this device only. Your other devices keep their own."),
  ).not.toBeNull();
  const names = (of: string) => group(of).getAllByRole("radio").map(nameOf);
  expect(names("Light or dark")).toEqual(["Light", "Dark", "Auto"]);
  expect(names("Text size")).toEqual(["Small", "Default", "Large", "Extra large"]);
  expect(look()).toEqual(["Auto", "Default"]);
  expect(screen.queryByRole("button")).toBeNull();
});

test("a choice shows at once and is kept", async () => {
  const { unmount } = render(<Appearance />);

  await pick("Light or dark", "Dark");
  expect(root.dataset.mode).toBe("dark");
  expect(localStorage.getItem(MODE)).toBe("dark");
  await pick("Text size", "Extra large");
  expect(root.dataset.textSize).toBe("xl");
  expect(localStorage.getItem(SIZE)).toBe("xl");
  expect(root.dataset.mode).toBe("dark");

  unmount();
  render(<Appearance />);
  expect(look()).toEqual(["Dark", "Extra large"]);
});

test("Auto and Default keep nothing", async () => {
  localStorage.setItem(MODE, "dark");
  localStorage.setItem(SIZE, "sm");
  render(<Appearance />);
  expect(look()).toEqual(["Dark", "Small"]);

  await pick("Light or dark", "Auto");
  await pick("Text size", "Default");

  expect(localStorage.length).toBe(0);
  expect([root.dataset.mode, root.dataset.textSize]).toEqual(["light", undefined]);
  expect(look()).toEqual(["Auto", "Default"]);
});

test("anything else kept counts as not set", () => {
  localStorage.setItem(MODE, "auto");
  localStorage.setItem(SIZE, "md");
  render(<Appearance />);
  expect(look()).toEqual(["Auto", "Default"]);
});

test("with storage blocked a choice still works, and the page still shows it", async () => {
  for (const method of ["getItem", "setItem", "removeItem"] as const) {
    vi.spyOn(Storage.prototype, method).mockImplementation(() => {
      throw new Error("blocked");
    });
  }
  const { unmount } = render(<Appearance />);
  await pick("Light or dark", "Dark");
  await pick("Text size", "Large");
  expect([root.dataset.mode, root.dataset.textSize]).toEqual(["dark", "lg"]);

  unmount();
  render(<Appearance />);
  expect(look()).toEqual(["Dark", "Large"]);
});

test("follows a choice made in another tab", () => {
  render(<Appearance />);
  localStorage.setItem(MODE, "dark");
  localStorage.setItem(SIZE, "sm");
  act(() => void window.dispatchEvent(new StorageEvent("storage", { key: SIZE })));
  expect(look()).toEqual(["Dark", "Small"]);
});

test("each choice can be reached and changed from the keyboard", async () => {
  const user = userEvent.setup();
  render(<Appearance />);
  await user.tab();
  expect(nameOf(document.activeElement)).toBe("Auto");
  await user.keyboard("{ArrowUp}");
  expect(root.dataset.mode).toBe("dark");
  await user.tab();
  expect(nameOf(document.activeElement)).toBe("Default");
});

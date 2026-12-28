import { afterEach, beforeEach, expect, it, vi } from "vitest";
import page from "../../index.html?raw";
import script from "../../../assets/appearance.js?raw";

const root = document.documentElement;

// Runs the script as the page does, and returns a way to switch the computer between light and dark.
function open(computer: "light" | "dark", storage: () => ReturnType<typeof reading>) {
  const query = Object.assign(new EventTarget(), { matches: computer === "dark" });
  vi.stubGlobal("matchMedia", (text: string) => {
    expect(text).toBe("(prefers-color-scheme: dark)");
    return query;
  });
  Object.defineProperty(globalThis, "localStorage", { configurable: true, get: storage });
  new Function(script)();
  return (next: "light" | "dark") => {
    query.matches = next === "dark";
    query.dispatchEvent(new Event("change"));
  };
}

// The script only reads. Every write is recorded, as its own try could hide one that threw.
const write = vi.fn();
const reading = (getItem: Storage["getItem"]) => ({
  getItem,
  setItem: write,
  removeItem: write,
  clear: write,
});
const stored = (mode: string | null) => () =>
  reading((key) => (key === "duckets.appearance.mode" ? mode : null));

beforeEach(() => {
  delete root.dataset.theme;
  delete root.dataset.mode;
  delete root.dataset.textSize;
  write.mockClear();
});

afterEach(() => {
  expect(write).not.toHaveBeenCalled();
});

it.each([
  ["light", "dark", "light"],
  ["dark", "light", "dark"],
  [null, "light", "light"],
  [null, "dark", "dark"],
  ["auto", "dark", "dark"],
  ["purple", "light", "light"],
  ["purple", "dark", "dark"],
] as const)("with %s stored on a %s computer, shows %s", (mode, computer, shown) => {
  open(computer, stored(mode));
  expect(root.dataset.theme).toBe("duckets");
  expect(root.dataset.mode).toBe(shown);
});

const blocked = () => {
  throw new Error("blocked");
};

it.each([
  ["reading it throws", () => reading(blocked)],
  ["the browser blocks it", blocked],
])("follows the computer when storage fails: %s", (_, storage) => {
  open("dark", storage);
  expect(root.dataset.theme).toBe("duckets");
  expect(root.dataset.mode).toBe("dark");
});

it("keeps following the computer while auto", () => {
  const change = open("light", stored(null));
  change("dark");
  expect(root.dataset.mode).toBe("dark");
  change("light");
  expect(root.dataset.mode).toBe("light");
});

it("keeps a stored dark when the computer changes", () => {
  const change = open("dark", stored("dark"));
  change("light");
  expect(root.dataset.mode).toBe("dark");
});

const storedSize = (size: string | null) => () =>
  reading((key) => (key === "duckets.appearance.textSize" ? size : null));

it.each([
  ["sm", "sm"],
  ["lg", "lg"],
  ["xl", "xl"],
  [null, undefined],
  ["md", undefined],
  ["huge", undefined],
])("with %s stored as the text size, sets %s", (size, shown) => {
  root.dataset.textSize = "xl"; // left over
  open("light", storedSize(size));
  expect(root.dataset.textSize).toBe(shown);
});

const choose = (detail: unknown) =>
  window.dispatchEvent(new CustomEvent("duckets:appearance", { detail }));

it.each([
  ["storage is blocked", blocked],
  ["what's stored is older", stored("light")],
])("takes the page's choice at once when %s, and keeps it", (_, storage) => {
  const change = open("light", storage);
  choose({ mode: "dark", textSize: "xl" });
  expect([root.dataset.mode, root.dataset.textSize]).toEqual(["dark", "xl"]);
  change("dark");
  change("light");
  expect([root.dataset.mode, root.dataset.textSize]).toEqual(["dark", "xl"]);

  choose({ mode: null, textSize: null });
  expect([root.dataset.mode, root.dataset.textSize]).toEqual(["light", undefined]);
  change("dark");
  expect(root.dataset.mode).toBe("dark");
});

it("shows only what it knows, whatever the page's event carries", () => {
  open("dark", blocked);
  for (const detail of [{ mode: "purple", textSize: "huge" }, {}, null]) {
    choose(detail);
    expect([root.dataset.mode, root.dataset.textSize]).toEqual(["dark", undefined]);
  }
});

it.each([
  ["duckets.appearance.mode", true],
  ["duckets.appearance.textSize", true],
  [null, true], // everything was cleared
  ["duckets.menu", false],
])("a change to %s in another tab is followed: %s", (key, followed) => {
  let mode: string | null = "light";
  let size: string | null = null;
  open("light", () => reading((asked) => (asked === "duckets.appearance.mode" ? mode : size)));
  choose({ mode: "light", textSize: "sm" }); // chosen here before
  mode = "dark";
  size = "lg";
  window.dispatchEvent(new StorageEvent("storage", { key }));
  expect([root.dataset.mode, root.dataset.textSize]).toEqual(
    followed ? ["dark", "lg"] : ["light", "sm"],
  );
});

it("is loaded before the app, from a file: the server's policy blocks a script in the page", () => {
  const { head, scripts } = new DOMParser().parseFromString(page, "text/html");
  expect([...scripts].map((tag) => tag.getAttribute("src"))).toEqual([
    "/appearance.js",
    "/src/main.tsx",
  ]);
  const first = head.querySelector("script");
  expect(first?.outerHTML).toBe('<script src="/appearance.js"></script>');
});

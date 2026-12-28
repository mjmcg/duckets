import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { Button } from "./button";

afterEach(() => {
  vi.restoreAllMocks();
});

const classes = (name: string) => screen.getByRole("button", { name }).className.split(/\s+/);

test.each([
  ["main", ["bg-accent", "text-accent-ink", "shadow-btn-main"]],
  ["standard", ["bg-card", "border-btn-edge", "text-ink", "shadow-btn"]],
  ["quiet", ["border-transparent", "text-link"]],
  ["remove", ["bg-card", "border-btn-edge", "text-danger", "shadow-btn"]],
  ["danger", ["bg-danger", "text-danger-ink"]],
] as const)("a %s button has its own colors, in both sizes", (kind, expected) => {
  render(
    <>
      <Button kind={kind}>Normal</Button>
      <Button kind={kind} size="small">
        Small
      </Button>
    </>,
  );

  expect(classes("Normal")).toEqual(expect.arrayContaining([...expected, "min-h-control"]));
  expect(classes("Small")).toEqual(
    expect.arrayContaining([...expected, "min-h-control-sm", "text-small"]),
  );
  expect(classes("Small")).not.toContain("min-h-control");
});

// jsdom draws nothing: the width itself is checked in a browser.
test("a long name wraps inside its button, which is never wider than its row", () => {
  render(
    <>
      <Button>Normal</Button>
      <Button size="small" kind="remove" className="mt-2">
        Small
      </Button>
    </>,
  );

  for (const name of ["Normal", "Small"]) {
    expect(classes(name)).toEqual(expect.arrayContaining(["max-w-full", "wrap-anywhere"]));
  }
});

test("a button is standard, and sends no form, unless it says so", async () => {
  const submit = vi.fn((event: React.FormEvent) => event.preventDefault());
  const user = userEvent.setup();
  render(
    <form onSubmit={submit}>
      <Button>Plain</Button>
      <Button type="submit">Send</Button>
    </form>,
  );

  expect(classes("Plain")).toContain("bg-card");
  await user.click(screen.getByRole("button", { name: "Plain" }));
  expect(submit).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Send" }));
  expect(submit).toHaveBeenCalledOnce();
});

test.each([
  ["disabled", { disabled: true }],
  ["aria-disabled", { "aria-disabled": true }],
  ["aria-disabled as a word", { "aria-disabled": "true" }],
] as const)("a button that's not available (%s) is gray, never faded", (_name, off) => {
  render(
    <>
      <Button kind="main" {...off}>
        Off
      </Button>
      <Button kind="main" aria-disabled={false}>
        On
      </Button>
    </>,
  );

  expect(classes("Off")).toEqual(expect.arrayContaining(["bg-sunk", "text-ink-muted"]));
  expect(classes("Off")).not.toContain("bg-accent");
  expect(classes("Off").filter((name) => /opacity|hover:|active:/.test(name))).toEqual([]);
  expect(classes("On")).toContain("bg-accent");
});

test("a working button keeps its colors and its name, and shows a spinner", () => {
  render(
    <Button kind="main" working disabled>
      Saving…
    </Button>,
  );

  const button = screen.getByRole("button", { name: "Saving…" });
  expect(button.textContent).toBe("Saving…");
  expect(classes("Saving…")).toEqual(expect.arrayContaining(["bg-accent", "text-accent-ink"]));
  expect(classes("Saving…").filter((name) => /opacity|hover:|active:/.test(name))).toEqual([]);
  expect(button.querySelector("svg")?.getAttribute("aria-hidden")).toBe("true");
});

test("only a working button has a spinner", () => {
  render(<Button>Save</Button>);
  expect(screen.getByRole("button", { name: "Save" }).querySelector("svg")).toBeNull();
});

// Each screen chooses: `disabled` loses the cursor, `aria-disabled` keeps it.
test("looking busy or off never decides whether a press counts", async () => {
  const press = vi.fn();
  const user = userEvent.setup();
  render(
    <>
      <Button working onClick={press}>
        Busy
      </Button>
      <Button aria-disabled onClick={press}>
        Off
      </Button>
      <Button disabled onClick={press}>
        Disabled
      </Button>
    </>,
  );

  expect(screen.getByRole("button", { name: "Busy" })).toHaveProperty("disabled", false);
  expect(screen.getByRole("button", { name: "Off" })).toHaveProperty("disabled", false);
  expect(screen.getByRole("button", { name: "Disabled" }).getAttribute("aria-disabled")).toBeNull();
  await user.click(screen.getByRole("button", { name: "Busy" }));
  await user.click(screen.getByRole("button", { name: "Off" }));
  await user.click(screen.getByRole("button", { name: "Disabled" }));
  expect(press).toHaveBeenCalledTimes(2);
});

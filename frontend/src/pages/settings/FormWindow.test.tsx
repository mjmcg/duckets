import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { type ComponentProps, useState } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { pageNavigation, resetPageNavigationForTests } from "../../api/client";
import { TextField } from "../../components/ui/field";
import { FormWindow } from "./FormWindow";

const UNSAVED = "You typed a color and haven't saved it.";
const onSave = vi.fn();

afterEach(() => {
  onSave.mockReset();
  resetPageNavigationForTests();
});

function Page(given: Partial<ComponentProps<typeof FormWindow>>) {
  const [open, setOpen] = useState(false);
  const [color, setColor] = useState("");
  return (
    <>
      <button
        onClick={() => {
          setColor("");
          setOpen(true);
        }}
      >
        Paint
      </button>
      {open ? (
        <FormWindow
          changed={color !== ""}
          title="Paint the door"
          unsaved={UNSAVED}
          onClose={() => setOpen(false)}
          onDiscard={() => setColor("")}
          onSave={() => onSave(color)}
          {...given}
        >
          <TextField
            data-dialog-initial-focus
            id="color"
            label="Color"
            value={color}
            onChange={(event) => setColor(event.target.value)}
          />
        </FormWindow>
      ) : null}
    </>
  );
}

async function show(given: Partial<ComponentProps<typeof FormWindow>> = {}) {
  const user = userEvent.setup();
  const page = render(<Page {...given} />);
  await user.click(screen.getByRole("button", { name: "Paint" }));
  return { user, change: (more: typeof given) => page.rerender(<Page {...given} {...more} />) };
}

const windowOpen = () => screen.queryByRole("dialog", { name: "Paint the door" });
const question = () => screen.queryByRole("dialog", { name: "Save your changes?" });
const button = (name: string) => screen.getByRole("button", { name });
const color = () => screen.getByLabelText<HTMLInputElement>("Color");
const isOff = (name: string) => button(name).getAttribute("aria-disabled") === "true";

test("Save is off until something's typed, and Discard empties the form again", async () => {
  const { user } = await show();
  expect(isOff("Save")).toBe(true);
  expect(screen.queryByRole("button", { name: "Discard" })).toBeNull();

  await user.type(color(), "Red");
  expect(isOff("Save")).toBe(false);
  await user.click(button("Discard"));

  expect(color().value).toBe("");
  expect(isOff("Save")).toBe(true);
  expect(document.activeElement).toBe(color());
  await user.keyboard("{Enter}");
  await user.click(button("Save"));
  expect(onSave).not.toHaveBeenCalled();
});

test.each(["Save", "Enter"])("%s saves", async (way) => {
  const { user } = await show();
  await user.type(color(), "Red");

  if (way === "Enter") await user.keyboard("{Enter}");
  else await user.click(button("Save"));

  expect(onSave).toHaveBeenCalledExactlyOnceWith("Red");
  expect(windowOpen()).not.toBeNull();
});

test.each(["Close", "Escape"])("%s with nothing typed closes, with the cursor back", async (way) => {
  const { user } = await show();

  if (way === "Escape") await user.keyboard("{Escape}");
  else await user.click(button("Close"));

  expect(windowOpen()).toBeNull();
  expect(document.activeElement).toBe(button("Paint"));
});

test("the cursor goes where it's told when the window closes", async () => {
  const ref = { current: null as HTMLElement | null };
  const { user } = await show({ returnFocusRef: ref });
  const place = document.body.appendChild(document.createElement("button"));
  ref.current = place;

  await user.keyboard("{Escape}");

  expect(document.activeElement).toBe(place);
  place.remove();
});

test.each(["Close", "Escape"])("%s with something typed asks first", async (way) => {
  const { user } = await show();
  await user.type(color(), "Red");

  const leave = () => (way === "Escape" ? user.keyboard("{Escape}") : user.click(button("Close")));
  await leave();
  expect(within(question()!).getByText(UNSAVED)).not.toBeNull();
  expect(within(question()!).getAllByRole("button").map((each) => each.textContent)).toEqual([
    "Save",
    "Discard",
    "Cancel",
  ]);
  await user.keyboard("{Escape}"); // only the question
  expect(question()).toBeNull();
  expect(color().value).toBe("Red");

  await leave();
  await user.click(within(question()!).getByRole("button", { name: "Save" }));
  expect(onSave).toHaveBeenCalledExactlyOnceWith("Red");
  expect(question()).toBeNull();
  expect(windowOpen()).not.toBeNull();

  await leave();
  await user.click(within(question()!).getByRole("button", { name: "Discard" }));
  expect(windowOpen()).toBeNull();
  expect(onSave).toHaveBeenCalledTimes(1);
  await user.click(button("Paint"));
  expect(color().value).toBe("");
});

test.each([
  ["off", { off: true }],
  ["waiting", { waiting: true }],
])("while the window's Save is %s, the question's is too, and it stays open", async (_why, given) => {
  const { user, change } = await show();
  await user.type(color(), "Red");
  await user.click(button("Close"));
  const save = within(question()!).getByRole("button", { name: "Save" });
  expect(save.getAttribute("aria-disabled")).toBe("false");

  change(given);
  expect(save.getAttribute("aria-disabled")).toBe("true");
  await user.click(save);
  expect(onSave).not.toHaveBeenCalled();
  expect(question()).not.toBeNull();

  await user.click(within(question()!).getByRole("button", { name: "Cancel" }));
  expect(question()).toBeNull();
  expect(color().value).toBe("Red");

  change({ off: false, waiting: false });
  await user.click(button("Close"));
  change(given);
  await user.click(within(question()!).getByRole("button", { name: "Discard" }));
  expect(windowOpen()).toBeNull();
  expect(onSave).not.toHaveBeenCalled();
});

test("what's lost is looked at as it closes", async () => {
  const { user } = await show({ wouldLose: () => true });

  await user.click(button("Close"));

  expect(question()).not.toBeNull();
});

test("a window that makes or checks something just closes, and has no Discard", async () => {
  const { user } = await show({ unsaved: undefined });
  await user.type(color(), "Red");
  expect(screen.queryByRole("button", { name: "Discard" })).toBeNull();
  expect(leavesPage()).toBe(true);

  await user.keyboard("{Escape}");

  expect(question()).toBeNull();
  expect(windowOpen()).toBeNull();
});

test("while it waits it can't be closed, saved again or discarded", async () => {
  const { user, change } = await show();
  await user.type(color(), "Red");
  change({ waiting: true, working: "Saving…" });

  expect(button("Saving…").querySelector("svg")).not.toBeNull();
  for (const name of ["Saving…", "Discard", "Close"]) {
    expect(isOff(name)).toBe(true);
    await user.click(button(name));
  }
  await user.type(color(), "{Enter}{Escape}");

  expect(onSave).not.toHaveBeenCalled();
  expect(question()).toBeNull();
  expect(windowOpen()).not.toBeNull();
  expect(color().value).toBe("Red");
});

test("an answer that's late is said, and the window can be closed without being asked", async () => {
  const { user, change } = await show();
  await user.type(color(), "Red");
  const status = within(windowOpen()!).getByRole("status");
  expect(status.textContent).toBe("");
  change({ waiting: true, late: true });

  expect(status.textContent).toBe("Duckets hasn't answered yet. This may still be saved.");
  await user.keyboard("{Escape}");

  expect(question()).toBeNull();
  expect(windowOpen()).toBeNull();
});

test("off, nothing can be saved, but it can be closed", async () => {
  const { user, change } = await show({ unsaved: undefined });
  await user.type(color(), "Red");
  change({ off: true });

  expect(isOff("Save")).toBe(true);
  await user.keyboard("{Enter}");
  expect(onSave).not.toHaveBeenCalled();
  await user.click(button("Close"));
  expect(windowOpen()).toBeNull();
});

test("a refusal is above the buttons", async () => {
  await show({ failure: "The door is locked.", saveLabel: "Paint it" });

  const alert = within(windowOpen()!).getByRole("alert");
  expect(alert.textContent).toBe("The door is locked.");
  expect(
    alert.compareDocumentPosition(button("Paint it")) & Node.DOCUMENT_POSITION_FOLLOWING,
  ).toBeTruthy();
});

// Whether the browser would leave the page without asking.
function leavesPage() {
  return window.dispatchEvent(new Event("beforeunload", { cancelable: true }));
}

test("the browser asks about closing the tab only with something typed, and not when Duckets is leaving", async () => {
  vi.spyOn(pageNavigation, "assign").mockImplementation(() => undefined);
  const { user } = await show();
  expect(leavesPage()).toBe(true);
  await user.type(color(), "Red");
  expect(leavesPage()).toBe(false);

  act(() => pageNavigation.load("/somewhere"));
  expect(leavesPage()).toBe(true);
  act(() => resetPageNavigationForTests());
  await user.click(button("Discard"));
  await waitFor(() => expect(leavesPage()).toBe(true));
});

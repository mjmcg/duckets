import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createRef, type ReactNode, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { expect, test, vi } from "vitest";
import { Question } from "./question";

const focused = () => (document.activeElement as HTMLElement).textContent;

function Page({ start }: { start?: boolean }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button onClick={() => setOpen(true)}>Open</button>
      {open && (
        <Question title="Delete the plan?" onClose={() => setOpen(false)}>
          <button onClick={() => setOpen(false)}>Keep</button>
          <button data-dialog-initial-focus={start}>Delete</button>
        </Question>
      )}
    </>
  );
}

test("a question is a dialog named by its title", () => {
  render(
    <Question title="Delete the plan?" onClose={() => undefined}>
      <button>Keep</button>
    </Question>,
  );

  const dialog = screen.getByRole("dialog", { name: "Delete the plan?" });
  expect(dialog.getAttribute("aria-modal")).toBe("true");
  expect(dialog.getAttribute("aria-describedby")).toBeNull();
  expect(screen.getByRole("heading", { name: "Delete the plan?" })).not.toBeNull();
});

test("a question given a description is read out with it", () => {
  render(
    <Question describedBy="about" title="Delete the plan?" onClose={() => undefined}>
      <p id="about">It can't be undone.</p>
    </Question>,
  );

  expect(screen.getByRole("dialog", { description: "It can't be undone." })).not.toBeNull();
});

test("the cursor starts on the first control, or on the one that asks for it", async () => {
  const user = userEvent.setup();
  const { unmount } = render(<Page />);
  await user.click(screen.getByRole("button", { name: "Open" }));
  expect(focused()).toBe("Keep");
  unmount();

  render(<Page start />);
  await user.click(screen.getByRole("button", { name: "Open" }));
  expect(focused()).toBe("Delete");
});

test("Tab goes around inside the question, both ways", async () => {
  const user = userEvent.setup();
  render(<Page />);
  await user.click(screen.getByRole("button", { name: "Open" }));

  await user.tab();
  expect(focused()).toBe("Delete");
  await user.tab();
  expect(focused()).toBe("Keep");
  await user.tab({ shift: true });
  expect(focused()).toBe("Delete");
});

// A date's month, day and year are one field to the page, and the browser goes through them.
test("Tab is left to the browser except at the first and last control", () => {
  render(
    <Question title="Add member" onClose={() => undefined}>
      <button>First</button>
      <input aria-label="Birth date" type="date" />
      <button aria-disabled>Save</button>
    </Question>,
  );
  const press = (shiftKey: boolean) =>
    fireEvent.keyDown(document.activeElement!, { key: "Tab", shiftKey }); // false: it was stopped
  const date = screen.getByLabelText("Birth date");

  expect(press(false)).toBe(true);
  date.focus();
  expect(press(false)).toBe(true);
  expect(press(true)).toBe(true);
  expect(document.activeElement).toBe(date);

  screen.getByRole("button", { name: "Save" }).focus();
  expect(press(true)).toBe(true);
  expect(press(false)).toBe(false);
  expect(focused()).toBe("First");
  expect(press(true)).toBe(false);
  expect(focused()).toBe("Save");
});

// A browser draws a change made on leaving a field before the next one has the cursor.
test("drawn while the cursor is between two fields, it doesn't take the cursor", () => {
  function Form() {
    const [left, setLeft] = useState(false);
    return (
      <Question title="Add member" onClose={() => undefined}>
        <input aria-label="Name" data-dialog-initial-focus />
        <input aria-label="Ticker" onBlur={() => flushSync(() => setLeft(true))} />
        <button>{left ? "Left" : "Save"}</button>
      </Question>
    );
  }
  render(<Form />);
  const name = screen.getByLabelText("Name");
  const taken = vi.fn();
  screen.getByLabelText("Ticker").focus();
  name.addEventListener("focus", taken);
  act(() => screen.getByRole("button", { name: "Save" }).focus());
  expect(focused()).toBe("Left");
  expect(taken).not.toHaveBeenCalled();
});

test("a cursor put behind the question comes back to where it was in it", () => {
  const page = (open: boolean) => (
    <>
      <a href="/">Home</a>
      {open && (
        <Question title="Add member" onClose={() => undefined}>
          <button>First</button>
          <input aria-label="Name" />
        </Question>
      )}
    </>
  );
  const { rerender } = render(page(true));
  screen.getByLabelText("Name").focus();
  screen.getByRole("link", { name: "Home" }).focus();
  expect(document.activeElement).toBe(screen.getByLabelText("Name"));

  rerender(page(false));
  screen.getByRole("link", { name: "Home" }).focus();
  expect(focused()).toBe("Home");
});

test("with two open, a cursor put in the one under comes back to the top one", () => {
  render(
    <>
      <Question title="Under" onClose={() => undefined}>
        <button>Under one</button>
      </Question>
      <Question title="Top" onClose={() => undefined}>
        <button>Top one</button>
      </Question>
    </>,
  );
  screen.getByRole("button", { name: "Under one" }).focus();
  expect(focused()).toBe("Top one");
});

test("a window has Close beside its title, which isn't where the cursor starts", async () => {
  const close = vi.fn();
  const user = userEvent.setup();
  const page = (pending: boolean) => (
    <Question closeButton pending={pending} title="Add member" onClose={close}>
      <input aria-label="Name" data-dialog-initial-focus />
    </Question>
  );
  const { rerender } = render(page(true));
  expect(document.activeElement).toBe(screen.getByLabelText("Name"));

  const x = screen.getByRole("button", { name: "Close" });
  await user.click(x);
  expect(close).not.toHaveBeenCalled();
  rerender(page(false));
  await user.click(x);
  expect(close).toHaveBeenCalledOnce();
  // The press leaves the cursor, so leaving a field can't move the button from under it.
  expect(document.activeElement).toBe(screen.getByLabelText("Name"));
});

test("a plain question has no Close of its own", () => {
  render(
    <Question title="Delete the plan?" onClose={() => undefined}>
      <button>Keep</button>
    </Question>,
  );
  expect(screen.queryByRole("button", { name: "Close" })).toBeNull();
});

test("Escape closes it and the cursor goes back where it was", async () => {
  const user = userEvent.setup();
  render(<Page />);
  await user.click(screen.getByRole("button", { name: "Open" }));
  await user.keyboard("{Escape}");

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(focused()).toBe("Open");
});

test("the cursor goes back to the control it's told to", async () => {
  function Told() {
    const back = useRef<HTMLButtonElement>(null);
    const [open, setOpen] = useState(false);
    return (
      <>
        <button ref={back}>Invite</button>
        <button onClick={() => setOpen(true)}>Open</button>
        {open && (
          <Question title="Ready" returnFocusRef={back} onClose={() => setOpen(false)}>
            <button>Close</button>
          </Question>
        )}
      </>
    );
  }
  const user = userEvent.setup();
  render(<Told />);
  await user.click(screen.getByRole("button", { name: "Open" }));
  await user.keyboard("{Escape}");

  expect(focused()).toBe("Invite");
});

// As the frame does: the page can be out of reach behind the phone's menu, a question never is.
function Frame({ behind, children }: { behind: boolean; children: ReactNode }) {
  return (
    <>
      <button>In the menu</button>
      <div inert={behind}>{children}</div>
      <div id="questions" />
      <section aria-modal="true" role="dialog" aria-label="Confirm it's you" />
    </>
  );
}

test("it's drawn in the frame's place for questions, before what confirms it's you", () => {
  const page = (open: boolean) => (
    <Frame behind>
      {open && (
        <Question title="Delete the plan?" onClose={() => undefined}>
          <button>Keep</button>
        </Question>
      )}
    </Frame>
  );
  const { rerender } = render(page(false));
  rerender(page(true));

  const question = screen.getByRole("dialog", { name: "Delete the plan?" });
  expect(question.closest("[inert]")).toBeNull();
  expect(screen.getAllByRole("dialog").at(-1)).toBe(
    screen.getByRole("dialog", { name: "Confirm it's you" }),
  );
});

test("the cursor goes back where it was when the control it's told to is out of reach", () => {
  const back = createRef<HTMLButtonElement>();
  const page = (open: boolean, behind = true) => (
    <Frame behind={behind}>
      <button ref={back}>Invite</button>
      {open && (
        <Question title="Ready" returnFocusRef={back} onClose={() => undefined}>
          <button>Close</button>
        </Question>
      )}
    </Frame>
  );
  const { rerender } = render(page(false));
  screen.getByRole("button", { name: "In the menu" }).focus();
  rerender(page(true));
  expect(focused()).toBe("Close");
  rerender(page(false));
  expect(focused()).toBe("In the menu");

  rerender(page(true));
  rerender(page(true, false));
  rerender(page(false, false));
  expect(focused()).toBe("Invite");
});

test("Escape does nothing while the answer is being sent", async () => {
  const close = vi.fn();
  const user = userEvent.setup();
  render(
    <Question pending title="Delete the plan?" onClose={close}>
      <button>Keep</button>
    </Question>,
  );

  await user.keyboard("{Escape}");
  expect(close).not.toHaveBeenCalled();
});

test("the cursor stays inside when the control it was on turns off", () => {
  const question = (off: boolean) => (
    <>
      <button>Outside</button>
      <Question title="Delete the plan?" pending={off} onClose={() => undefined}>
        <input aria-label="Email" data-dialog-initial-focus disabled={off} />
        <button disabled={off}>Keep</button>
      </Question>
    </>
  );
  const { rerender } = render(question(false));
  expect(document.activeElement).toBe(screen.getByLabelText("Email"));

  // jsdom leaves the cursor on a control that turns off; a browser drops it.
  screen.getByLabelText("Email").blur();
  rerender(question(true));
  expect(document.activeElement).toBe(screen.getByRole("dialog"));

  rerender(question(false));
  expect(document.activeElement).toBe(screen.getByLabelText("Email"));
});

test("with two open, only the top one answers the keyboard", async () => {
  const closeUnder = vi.fn();
  const closeTop = vi.fn();
  const user = userEvent.setup();
  const boxes = (top: boolean) => (
    <>
      <Question title="Under" onClose={closeUnder}>
        <button>Under one</button>
        <button>Under two</button>
      </Question>
      {top && (
        <Question title="Top" onClose={closeTop}>
          <button>Top one</button>
          <button>Top two</button>
        </Question>
      )}
    </>
  );
  const { rerender } = render(boxes(false));
  expect(focused()).toBe("Under one");
  rerender(boxes(true));
  expect(focused()).toBe("Top one");

  await user.tab();
  expect(focused()).toBe("Top two");
  await user.tab();
  expect(focused()).toBe("Top one");
  await user.keyboard("{Escape}");
  expect(closeTop).toHaveBeenCalledOnce();
  expect(closeUnder).not.toHaveBeenCalled();

  rerender(boxes(false));
  expect(focused()).toBe("Under one");
  await user.keyboard("{Escape}");
  expect(closeUnder).toHaveBeenCalledOnce();
});

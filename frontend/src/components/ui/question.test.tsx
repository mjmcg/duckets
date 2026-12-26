import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useRef, useState } from "react";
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
  expect(screen.getByRole("heading", { name: "Delete the plan?" })).not.toBeNull();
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

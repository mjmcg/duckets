import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useRef, useState } from "react";
import { expect, test, vi } from "vitest";
import { Popup } from "./popup";

function Example({ busy = false, onKeyDown }: { busy?: boolean; onKeyDown?: () => void }) {
  const [open, setOpen] = useState(false);
  const buttonRef = useRef<HTMLButtonElement>(null);
  return (
    <div onKeyDown={onKeyDown}>
      <button>Before</button>
      <Popup
        button={{ children: "Alex", className: "row" }}
        buttonRef={buttonRef}
        busy={busy}
        label="You"
        open={open}
        place="top-full left-0"
        onOpenChange={setOpen}
      >
        <p>alex@example.test</p>
        <button>Inside</button>
      </Popup>
      <button>After</button>
    </div>
  );
}

const opener = () => screen.getByRole("button", { name: "Alex" });
const isOpen = () => {
  const open = screen.queryByRole("group", { name: "You" }) !== null;
  expect(opener().getAttribute("aria-expanded")).toBe(String(open));
  return open;
};

test("its button opens and closes it, and says which", async () => {
  const user = userEvent.setup();
  render(<Example />);
  expect(isOpen()).toBe(false);
  expect(screen.queryByRole("button", { name: "Inside" })).toBeNull();

  await user.click(opener());
  expect(isOpen()).toBe(true);
  expect(screen.getByRole("button", { name: "Inside" })).not.toBeNull();

  await user.click(opener());
  expect(isOpen()).toBe(false);
});

test("Escape closes it, returns the cursor and closes nothing around it", async () => {
  const user = userEvent.setup();
  const around = vi.fn();
  render(<Example onKeyDown={around} />);
  await user.click(opener());
  await user.click(screen.getByRole("button", { name: "Inside" }));
  around.mockClear();

  await user.keyboard("{Escape}");

  expect(isOpen()).toBe(false);
  expect(document.activeElement).toBe(opener());
  expect(around).not.toHaveBeenCalled();

  // Closed, it leaves Escape to what's around it.
  await user.keyboard("{Escape}");
  expect(around).toHaveBeenCalledTimes(1);
});

test("Escape still works after a click on its words", async () => {
  const user = userEvent.setup();
  render(<Example />);
  await user.click(opener());
  await user.click(screen.getByText("alex@example.test"));
  expect(isOpen()).toBe(true);

  await user.keyboard("{Escape}");

  expect(isOpen()).toBe(false);
  expect(document.activeElement).toBe(opener());
});

test("a press outside closes it", async () => {
  const user = userEvent.setup();
  render(<Example />);
  await user.click(opener());

  await user.pointer({ keys: "[MouseLeft]", target: document.body });

  expect(isOpen()).toBe(false);
});

test.each([
  ["forward", false, "After"],
  ["back", true, "Before"],
])("the cursor leaving it %s closes it", async (_name, shift, lands) => {
  const user = userEvent.setup();
  render(<Example />);
  await user.click(opener());
  if (!shift) {
    await user.tab();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Inside" }));
    expect(isOpen()).toBe(true);
  }

  await user.tab({ shift });

  expect(document.activeElement).toBe(screen.getByRole("button", { name: lands }));
  expect(isOpen()).toBe(false);
});

test("a question asked over it doesn't close it, so the cursor can come back", async () => {
  const user = userEvent.setup();
  render(
    <>
      <Example />
      <section aria-modal="true" role="dialog">
        <button>Answer</button>
      </section>
    </>,
  );
  await user.click(opener());
  screen.getByRole("button", { name: "Inside" }).focus();

  await user.click(screen.getByRole("button", { name: "Answer" }));

  expect(isOpen()).toBe(true);
});

test("inside a dialog, leaving it for the dialog's own controls closes it", async () => {
  const user = userEvent.setup();
  render(
    <section aria-modal="true" role="dialog">
      <Example />
    </section>,
  );
  await user.click(opener());

  await user.click(screen.getByRole("button", { name: "After" }));

  expect(isOpen()).toBe(false);
});

test("while what's in it is working, it opens, and then nothing closes it", async () => {
  const user = userEvent.setup();
  const { rerender } = render(<Example busy />);
  await user.click(opener());
  expect(isOpen()).toBe(true);

  await user.keyboard("{Escape}");
  expect(isOpen()).toBe(true);
  await user.click(opener());
  expect(isOpen()).toBe(true);
  await user.pointer({ keys: "[MouseLeft]", target: document.body });
  expect(isOpen()).toBe(true);
  await user.click(screen.getByRole("button", { name: "After" }));
  expect(isOpen()).toBe(true);

  rerender(<Example />);
  await user.click(opener());
  expect(isOpen()).toBe(false);
});

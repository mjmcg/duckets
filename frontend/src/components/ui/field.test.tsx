import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createRef, useState } from "react";
import { expect, test, vi } from "vitest";
import { ApiError } from "../../api/client";
import { ErrorMessage, isNewPasswordError, ListField, TextField } from "./field";

function described(field: HTMLElement) {
  return (field.getAttribute("aria-describedby") ?? "")
    .split(" ")
    .filter(Boolean)
    .map((id) => document.getElementById(id)?.textContent);
}

test("a text field is found by its name and passes on what it's given", async () => {
  const change = vi.fn();
  const ref = createRef<HTMLInputElement>();
  const user = userEvent.setup();
  render(
    <TextField
      ref={ref}
      id="made-up"
      label="Email"
      type="email"
      required
      autoComplete="email"
      data-dialog-initial-focus
      onChange={(event) => change(event.target.value)}
    />,
  );

  const field = screen.getByLabelText("Email");
  expect(ref.current).toBe(field);
  expect(field).toMatchObject({ id: "made-up", type: "email", required: true });
  expect(field.hasAttribute("data-dialog-initial-focus")).toBe(true);
  expect(field.getAttribute("aria-describedby")).toBeNull();
  expect(field.getAttribute("aria-invalid")).toBeNull();
  await user.type(field, "a");
  expect(change).toHaveBeenCalledWith("a");
});

test("a list is found by its name and keeps its choices", async () => {
  const change = vi.fn();
  const user = userEvent.setup();
  render(
    <ListField
      id="made-up"
      label="Role"
      value="member"
      onChange={(event) => change(event.target.value)}
    >
      <option value="member">Member</option>
      <option value="owner">Owner</option>
    </ListField>,
  );

  expect(screen.getByLabelText("Role")).toHaveProperty("value", "member");
  await user.selectOptions(screen.getByLabelText("Role"), "owner");
  expect(change).toHaveBeenCalledWith("owner");
});

test("a list can keep its name for a screen reader without showing it", () => {
  const { rerender } = render(<ListField id="made-up" label="How Fund is taxed" labelHidden />);
  expect(screen.getByRole("combobox", { name: "How Fund is taxed" })).not.toBeNull();
  expect(screen.getByText("How Fund is taxed").className).toBe("sr-only");
  rerender(<ListField id="made-up" label="How Fund is taxed" />);
  expect(screen.getByText("How Fund is taxed").className).not.toContain("sr-only");
});

test("a field that can be left empty says so in its name", () => {
  render(<TextField id="made-up" label="Stock ticker" optional />);
  expect(screen.getByRole("textbox", { name: "Stock ticker (optional)" })).not.toBeNull();
});

// jsdom draws nothing: the width itself is checked in a browser.
test("a long name in a field's label wraps", () => {
  render(<TextField id="made-up" label="New name for Desk key" />);
  expect(screen.getByText("New name for Desk key").className.split(/\s+/)).toContain(
    "wrap-anywhere",
  );
});

test.each([
  ["text field", TextField],
  ["list", ListField],
] as const)("a %s's help and message are tied to it, in that order", (_name, Field) => {
  const { rerender } = render(<Field id="made-up" label="Code" help="Six digits." />);
  const field = screen.getByLabelText("Code");
  expect(described(field)).toEqual(["Six digits."]);
  expect(screen.queryByRole("alert")).toBeNull();

  rerender(
    <Field
      id="made-up"
      label="Code"
      help="Six digits."
      error="That code isn't correct."
      clearError={() => undefined}
    />,
  );
  expect(screen.getByLabelText("Code")).toBe(field);
  expect(described(field)).toEqual(["Six digits.", "That code isn't correct."]);
  expect(field.getAttribute("aria-invalid")).toBe("true");
  expect(screen.getByRole("alert").textContent).toBe("That code isn't correct.");

  rerender(<Field id="made-up" label="Code" help="Six digits." error={null} />);
  expect(described(field)).toEqual(["Six digits."]);
  expect(field.getAttribute("aria-invalid")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

test("fields that share one message are each marked and tied to it, after their own help", () => {
  const fields = (errorId?: string) => (
    <>
      <TextField errorId={errorId} help="In percent." id="one" label="One" />
      <TextField errorId={errorId} id="two" label="Two" />
      <ErrorMessage id="shared">They need to add up to 100%.</ErrorMessage>
    </>
  );
  const { rerender } = render(fields("shared"));
  const [one, two] = [screen.getByLabelText("One"), screen.getByLabelText("Two")];
  expect(described(one)).toEqual(["In percent.", "They need to add up to 100%."]);
  expect(described(two)).toEqual(["They need to add up to 100%."]);
  expect([one, two].map((each) => each.getAttribute("aria-invalid"))).toEqual(["true", "true"]);
  expect(screen.getAllByRole("alert")).toHaveLength(1);

  rerender(fields());
  expect(described(one)).toEqual(["In percent."]);
  expect(described(two)).toEqual([]);
  expect([one, two].map((each) => each.getAttribute("aria-invalid"))).toEqual([null, null]);
});

test("a list keeps a description it's given, after its own, and isn't marked wrong for it", () => {
  const list = (help?: string) => (
    <>
      <ListField aria-describedby="row" help={help} id="made-up" label="Role" />
      <ErrorMessage id="row">That didn't save.</ErrorMessage>
    </>
  );
  const { rerender } = render(list("Pick one."));
  const field = screen.getByLabelText("Role");
  expect(described(field)).toEqual(["Pick one.", "That didn't save."]);
  expect(field.getAttribute("aria-invalid")).toBeNull();
  rerender(list());
  expect(described(field)).toEqual(["That didn't save."]);
});

test("a text field drops its message as soon as someone types, and keeps what they typed", async () => {
  const user = userEvent.setup();
  const clear = vi.fn();
  function Screen() {
    const [value, setValue] = useState("000000");
    const [error, setError] = useState<string | null>("That code isn't correct.");
    return (
      <TextField
        id="made-up"
        label="Code"
        help="Six digits."
        error={error}
        clearError={() => {
          clear();
          setError(null);
        }}
        value={value}
        onChange={(event) => setValue(event.target.value)}
      />
    );
  }
  render(<Screen />);
  const field = screen.getByLabelText<HTMLInputElement>("Code");
  await user.click(field);
  expect(screen.getByRole("alert").textContent).toBe("That code isn't correct.");

  await user.keyboard("12");

  expect(field.value).toBe("00000012");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(field.getAttribute("aria-invalid")).toBeNull();
  expect(described(field)).toEqual(["Six digits."]);
  expect(clear).toHaveBeenCalledTimes(1);
});

test("a list drops its message as soon as someone chooses", async () => {
  const user = userEvent.setup();
  const clear = vi.fn();
  const change = vi.fn();
  render(
    <ListField
      id="made-up"
      label="Role"
      error="Choose another role."
      clearError={clear}
      value="member"
      onChange={(event) => change(event.target.value)}
    >
      <option value="member">Member</option>
      <option value="owner">Owner</option>
    </ListField>,
  );

  await user.selectOptions(screen.getByLabelText("Role"), "owner");

  expect(clear).toHaveBeenCalledTimes(1);
  expect(change).toHaveBeenCalledWith("owner");
});

// Never drawn: the typecheck fails if a message can be given without a way to drop it.
void (() => {
  const error = "That code isn't correct." as string | null;
  // @ts-expect-error no clearError
  void (<TextField id="made-up" label="Code" error={error} />);
});

test("a message is red, with an icon a screen reader skips", () => {
  render(<ErrorMessage>Something went wrong. Try again.</ErrorMessage>);

  const message = screen.getByRole("alert");
  expect(message.textContent).toBe("Something went wrong. Try again.");
  expect(message.className.split(/\s+/)).toContain("text-danger");
  expect(message.querySelector("svg")?.getAttribute("aria-hidden")).toBe("true");
});

test.each([
  ["too_short", true],
  ["too_long", true],
  ["too_common", true],
  ["confirm_failed", false],
  ["busy_try_again", false],
])("%s is about the new password: %s", (code, expected) => {
  expect(isNewPasswordError(new ApiError(400, code, "ignored"))).toBe(expected);
});

test("a lost connection isn't about the new password", () => {
  expect(isNewPasswordError(new TypeError("Failed to fetch"))).toBe(false);
});

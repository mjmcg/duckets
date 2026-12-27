import { CircleAlert } from "lucide-react";
import type { ComponentProps, ReactNode } from "react";
import { ApiError } from "../../api/client";

type FrameProps = {
  id: string;
  label: string;
  optional?: boolean; // says so after the label
  help?: ReactNode;
  error?: string | null;
};

// A message is about the value that was sent, so it goes at the first change: the field calls
// `clearError`, which every field with an `error` must have.
type FieldProps = FrameProps &
  ({ error?: null; clearError?: undefined } | { clearError: () => void });

// 16px at least: a phone zooms the page into a field with smaller words.
const look =
  "block min-h-field w-full min-w-0 rounded-control border border-field-line bg-card px-3 text-[length:max(1rem,16px)] text-ink " +
  "focus:border-focus-ring focus:outline-1 focus:outline-offset-0 focus:outline-focus-ring " +
  "aria-invalid:border-danger aria-invalid:outline-1 aria-invalid:outline-offset-0 aria-invalid:outline-danger aria-invalid:focus:outline-2 " +
  "disabled:bg-sunk disabled:text-ink-muted aria-disabled:bg-sunk aria-disabled:text-ink-muted";

function describe({ id, help, error }: FrameProps, errorId?: string, given?: string) {
  return {
    "aria-invalid": error || errorId ? true : undefined,
    "aria-describedby":
      [help && `${id}-help`, error && `${id}-error`, errorId, given].filter(Boolean).join(" ") ||
      undefined,
  };
}

function Frame({
  id,
  label,
  labelHidden,
  optional,
  help,
  error,
  children,
}: FrameProps & { labelHidden?: boolean; children: ReactNode }) {
  return (
    <div className="min-w-0 space-y-1">
      <label
        className={labelHidden ? "sr-only" : "block text-small font-semibold wrap-anywhere"}
        htmlFor={id}
      >
        {label}
        {optional && (
          <>
            {" "}
            <span className="font-normal text-ink-muted">(optional)</span>
          </>
        )}
      </label>
      {children}
      {help && (
        <p className="text-small text-ink-muted" id={`${id}-help`}>
          {help}
        </p>
      )}
      {error && <ErrorMessage id={`${id}-error`}>{error}</ErrorMessage>}
    </div>
  );
}

export function TextField({
  label,
  optional,
  help,
  error,
  errorId,
  clearError,
  onChange,
  ...input
}: Omit<ComponentProps<"input">, "className"> &
  FieldProps & {
    errorId?: string; // of a message this one shares with other fields, shown beside them
  }) {
  const field = { id: input.id, label, optional, help, error };
  return (
    <Frame {...field}>
      <input
        {...input}
        {...describe(field, errorId)}
        className={look}
        onChange={(event) => {
          if (error) clearError?.();
          onChange?.(event);
        }}
      />
    </Frame>
  );
}

export function ListField({
  label,
  labelHidden,
  optional,
  help,
  error,
  clearError,
  onChange,
  ...select
}: Omit<ComponentProps<"select">, "className"> &
  FieldProps & {
    labelHidden?: boolean; // only for a screen reader, where what's beside the list names it
  }) {
  const field = { id: select.id, label, optional, help, error };
  return (
    <Frame {...field} labelHidden={labelHidden}>
      <select
        {...select}
        {...describe(field, undefined, select["aria-describedby"])}
        className={look}
        onChange={(event) => {
          if (error) clearError?.();
          onChange?.(event);
        }}
      />
    </Frame>
  );
}

// What went wrong: under its field, or on its own where it's about more than one.
export function ErrorMessage({ id, children }: { id?: string; children: ReactNode }) {
  return (
    <p className="flex gap-1.5 text-small font-semibold text-danger" id={id} role="alert">
      <CircleAlert aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
      <span className="min-w-0 wrap-anywhere">{children}</span>
    </p>
  );
}

// The server's codes for a new password it won't take: the message goes under that field.
export function isNewPasswordError(error: unknown) {
  return (
    error instanceof ApiError && ["too_short", "too_long", "too_common"].includes(error.code)
  );
}

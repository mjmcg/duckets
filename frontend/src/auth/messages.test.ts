import { expect, test } from "vitest";
import { ApiError } from "../api/client";
import { authErrorMessage } from "./messages";

test.each([
  ["sign_in_failed", "That email and password don't match."],
  ["passkey_failed", "That passkey isn't recognised."],
  ["setup_failed", "The setup code isn't correct."],
  ["confirm_failed", "That password doesn't match."],
  ["https_required", "Use the HTTPS address."],
  ["request_timeout", "The request timed out. Try again."],
  ["body_too_large", "The request was too large."],
  ["busy_try_again", "Duckets is busy. Try again later."],
  ["household_busy", "Duckets is busy. Try again later."],
  ["household_unavailable", "This household can't be opened. Try again later."],
  ["invalid_number", "Check the request and try again."],
  ["invalid", "Check the request and try again."],
  ["invite_invalid", "That invite is no longer valid."],
  [
    "passkeys_need_a_name",
    "Passkeys need a supported name and port. You can still use a password.",
  ],
  ["confirm_required", "Confirm your identity to continue."],
  ["sign_in_first", "Sign in as the invited email, then reopen this invite link."],
  ["http_500", "Something went wrong. Try again."],
])("maps %s to fixed local text", (code, expected) => {
  const error = new ApiError(400, code, "<img src=x onerror=alert(1)>");

  expect(authErrorMessage(error)).toBe(expected);
});

test("rate-limit text uses the parsed wait", () => {
  expect(
    authErrorMessage(
      new ApiError(429, "too_many_attempts", "ignored server text", 17),
    ),
  ).toBe("Too many attempts. Try again in 17 seconds.");
  expect(
    authErrorMessage(
      new ApiError(429, "too_many_attempts", "ignored server text", 1),
    ),
  ).toBe("Too many attempts. Try again in 1 second.");
});

test("non-API failures never expose a detail or field from the server", () => {
  expect(authErrorMessage(new Error("library detail"))).toBe(
    "Something went wrong. Try again.",
  );
});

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
  ["reset_invalid", "That reset link is no longer valid."],
  ["last_sign_in", "Keep a password or a usable passkey so you can sign in."],
  ["last_admin", "Keep at least one Admin."],
  ["access_changed", "This person's role or last day has changed. Nothing was saved."],
  ["cannot_delete_self", "You can't delete the account you're signed in with."],
  ["cannot_demote_self", "Only another Admin can stop you being one."],
  ["unknown_user", "That person no longer exists."],
  ["password_needed", "Add a password before turning on authenticator codes."],
  ["code_failed", "That authenticator code isn't correct."],
  ["not_allowed", "You can't do that here."],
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

test.each([
  [1, "1 second"],
  [17, "17 seconds"],
  [59, "59 seconds"],
  [60, "1 minute"],
  [61, "2 minutes"],
  [299, "5 minutes"],
  [300, "5 minutes"],
])("rate-limit text uses the parsed wait: %i", (retryAfter, wait) => {
  expect(
    authErrorMessage(
      new ApiError(429, "too_many_attempts", "ignored server text", retryAfter),
    ),
  ).toBe(`Too many attempts. Try again in ${wait}.`);
});

test("non-API failures never expose a detail or field from the server", () => {
  expect(authErrorMessage(new Error("library detail"))).toBe(
    "Something went wrong. Try again.",
  );
});

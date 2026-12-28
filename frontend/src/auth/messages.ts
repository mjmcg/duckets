import { ApiError } from "../api/client";

const genericMessage = "Something went wrong. Try again.";

const messages: Record<string, string> = {
  signed_out: "Please sign in again.",
  sign_in_failed: "That email and password don't match.",
  passkey_failed: "That passkey isn't recognised.",
  setup_failed: "The setup code isn't correct.",
  confirm_failed: "That password doesn't match.",
  code_needed: "Enter the six-digit authenticator code.",
  busy_try_again: "Duckets is busy. Try again later.",
  household_busy: "Duckets is busy. Try again later.",
  household_unavailable: "This household can't be opened. Try again later.",
  https_required: "Use the HTTPS address.",
  request_timeout: "The request timed out. Try again.",
  body_too_large: "The request was too large.",
  invalid_number: "Check the request and try again.",
  invalid: "Check the request and try again.",
  confirm_required: "Confirm your identity to continue.",
  invite_invalid: "That invite is no longer valid.",
  reset_invalid: "That reset link is no longer valid.",
  last_sign_in: "Keep a password or a usable passkey so you can sign in.",
  last_admin: "Keep at least one Admin.",
  access_changed: "This person's role or last day has changed. Nothing was saved.",
  cannot_delete_self: "You can't delete the account you're signed in with.",
  cannot_demote_self: "Only another Admin can stop you being one.",
  unknown_user: "That person no longer exists.",
  password_needed: "Add a password before turning on authenticator codes.",
  code_failed: "That authenticator code isn't correct.",
  not_allowed: "You can't do that here.",
  passkeys_need_a_name:
    "Passkeys need a supported name and port. You can still use a password.",
  passkey_needed: "Add a passkey before using one.",
  sign_in_first: "Sign in as the invited email, then reopen this invite link.",
  already_in_household: "This person already belongs to that household.",
  too_short: "Use at least 12 characters.",
  too_long: "Use no more than 1024 characters.",
  too_common: "Choose a less common password.",
};

export function authErrorMessage(error: unknown): string {
  if (!(error instanceof ApiError)) return genericMessage;
  if (error.code === "too_many_attempts") {
    if (error.retryAfter === null) return "Too many attempts. Try again later.";
    const inMinutes = error.retryAfter >= 60;
    const wait = inMinutes ? Math.ceil(error.retryAfter / 60) : error.retryAfter;
    const unit = inMinutes ? "minute" : "second";
    return `Too many attempts. Try again in ${wait} ${unit}${wait === 1 ? "" : "s"}.`;
  }
  return messages[error.code] ?? genericMessage;
}

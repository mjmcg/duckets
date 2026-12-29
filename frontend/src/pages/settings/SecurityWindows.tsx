import { type ReactNode, type RefObject, useEffect, useId, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { api, ApiError } from "../../api/client";
import { useAuth } from "../../auth/AuthGate";
import { needed, notConfirmed } from "../../auth/ConfirmDialog";
import { authErrorMessage } from "../../auth/messages";
import { createPasskey } from "../../auth/webauthn";
import { Button, linkClasses } from "../../components/ui/button";
import { isNewPasswordError, TextField } from "../../components/ui/field";
import { Question } from "../../components/ui/question";
import { formatDateTime } from "../../lib/format";
import { FormWindow } from "./FormWindow";
import type { SecurityChanges, SecurityFailure } from "./useSecurityChange";

export type Passkey = {
  id: string;
  name: string;
  created_at: string;
  last_used_at: string | null;
};

export type TotpEnrollment = {
  secret: string;
  otpauth_uri: string;
};

// What's typed lives in its window, and goes with it.
type WindowProps = {
  changes: SecurityChanges;
  returnFocusRef: RefObject<HTMLElement | null>;
  onClose: () => void;
};

export function securityErrorMessage({ error, unsure }: SecurityFailure): string {
  // A browser gives this one answer for a passkey prompt that's cancelled, refused or timed out.
  if (error instanceof DOMException && error.name === "NotAllowedError") {
    return "No passkey was added.";
  }
  const words = authErrorMessage(error);
  // The words for "no reason given" say to try again, which could do it twice.
  return unsure && words === authErrorMessage(null)
    ? "Duckets didn't get an answer, so this may have been done. Check what's shown here before you try again."
    : words;
}

export function PasswordWindow({ changes, returnFocusRef, onClose }: WindowProps) {
  const { user } = useAuth();
  const hasPassword = user?.has_password === true;
  const [current, setCurrent] = useState("");
  const [fresh, setFresh] = useState("");
  const [missing, setMissing] = useState<"current" | "fresh" | null>(null);
  const [asking, setAsking] = useState(false); // before removing it
  const currentRef = useRef<HTMLInputElement>(null);
  const freshRef = useRef<HTMLInputElement>(null);
  const { busy, changing, failure, forget, run } = changes;
  const changed = current !== "" || fresh !== "";
  const message = failure ? securityErrorMessage(failure) : null;
  const aboutFresh = isNewPasswordError(failure?.error);
  // Setting a first password can be refused this way too, with no such field to say it at.
  const aboutCurrent =
    hasPassword && failure?.error instanceof ApiError && failure.error.code === "sign_in_failed";

  // It can go while this is open: from another device, or by a removal nobody saw the answer to.
  useEffect(() => {
    if (!hasPassword) setCurrent("");
  }, [hasPassword]);

  function empty() {
    setCurrent("");
    setFresh("");
  }

  function save() {
    const first = hasPassword && !current ? "current" : !fresh ? "fresh" : null;
    setMissing(first);
    if (first) {
      forget();
      (first === "current" ? currentRef : freshRef).current?.focus();
      return;
    }
    void run({
      name: "save",
      send: () =>
        hasPassword
          ? api.send("POST", "/api/auth/password", { current, new: fresh })
          : api.send("POST", "/api/auth/password", { new: fresh }, needed`set a password`),
      said: hasPassword ? "Password changed." : "Password set.",
      done: onClose,
      unsure: empty,
      read: ["account", "sessions"],
    });
  }

  function remove() {
    void run({
      name: "remove",
      send: () =>
        api.send("DELETE", "/api/auth/password", undefined, needed`remove your password`),
      said: "Password removed.",
      done: onClose,
      read: ["account", "sessions", "passkeys"],
    });
  }

  return (
    <>
      <FormWindow
        changed={changed}
        extra={
          hasPassword && !changed ? (
            <Button
              aria-disabled={changing}
              className="ml-auto"
              kind="remove"
              working={busy === "remove"}
              onClick={() => {
                if (!changing) setAsking(true);
              }}
            >
              {busy === "remove" ? "Removing…" : "Remove password"}
            </Button>
          ) : null
        }
        failure={aboutFresh || aboutCurrent ? null : message}
        off={changing}
        returnFocusRef={returnFocusRef}
        title={hasPassword ? "Change password" : "Set a password"}
        unsaved="You haven't saved your password change."
        waiting={busy !== null}
        working={busy === "save" && "Saving…"}
        onClose={onClose}
        onDiscard={() => {
          empty();
          setMissing(null);
          forget();
        }}
        onSave={save}
      >
        {hasPassword ? (
          <TextField
            autoComplete="current-password"
            clearError={() => {
              setMissing(null);
              forget();
            }}
            data-dialog-initial-focus
            error={
              missing === "current"
                ? "Enter your current password."
                : aboutCurrent
                  ? "That isn't your current password."
                  : null
            }
            id="security-current-password"
            label="Current password"
            readOnly={busy !== null}
            ref={currentRef}
            type="password"
            value={current}
            onChange={(event) => setCurrent(event.target.value)}
          />
        ) : null}
        <TextField
          autoComplete="new-password"
          clearError={() => {
            setMissing(null);
            forget();
          }}
          data-dialog-initial-focus
          error={missing === "fresh" ? "Enter a new password." : aboutFresh ? message : null}
          help="At least 12 characters. A few unrelated words work well."
          id="security-new-password"
          label="New password"
          readOnly={busy !== null}
          ref={freshRef}
          type="password"
          value={fresh}
          onChange={(event) => setFresh(event.target.value)}
        />
        {user?.totp_on ? (
          <p className="text-small text-ink-muted">
            Removing your password also turns off authenticator codes.
          </p>
        ) : null}
      </FormWindow>
      {asking ? (
        <RemoveQuestion
          answer="Remove"
          title="Remove your password?"
          onAnswer={remove}
          onClose={() => setAsking(false)}
        >
          You'd sign in with a passkey. Your other devices are signed out.
          {user?.totp_on ? " Authenticator codes turn off." : null}
        </RemoveQuestion>
      ) : null}
    </>
  );
}

// Asks before a way to sign in goes, with the cursor on Cancel: Enter pressed twice removes nothing.
// It's beside a window, not in it, and closes before anything is sent: "Confirm it's you" may be next.
export function RemoveQuestion({
  title,
  answer,
  returnFocusRef,
  onAnswer,
  onClose,
  children,
}: {
  title: string;
  answer: string;
  returnFocusRef?: RefObject<HTMLElement | null>;
  onAnswer: () => void;
  onClose: () => void;
  children: ReactNode;
}) {
  const about = useId();
  return (
    <Question describedBy={about} returnFocusRef={returnFocusRef} title={title} onClose={onClose}>
      <p className="mt-1.5 text-pretty" id={about}>
        {children}
      </p>
      <div className="mt-5 flex flex-wrap gap-2">
        <Button
          kind="danger"
          onClick={() => {
            flushSync(onClose);
            onAnswer();
          }}
        >
          {answer}
        </Button>
        <Button data-dialog-initial-focus onClick={onClose}>
          Cancel
        </Button>
      </div>
    </Question>
  );
}

// The last step of turning codes on. It makes nothing to save, so closing it doesn't ask.
export function CodesWindow({
  changes,
  enrollment,
  returnFocusRef,
  onClose,
}: WindowProps & { enrollment: TotpEnrollment }) {
  const [code, setCode] = useState("");
  const { busy, changing, failure, forget, run } = changes;
  const message = failure ? securityErrorMessage(failure) : null;
  const aboutCode = failure?.error instanceof ApiError && failure.error.code === "code_failed";

  return (
    <FormWindow
      changed={code !== ""}
      failure={aboutCode ? null : message}
      off={changing}
      returnFocusRef={returnFocusRef}
      saveLabel="Verify code"
      title="Turn on authenticator codes"
      waiting={busy !== null}
      working={busy === "verify" && "Verifying…"}
      onClose={onClose}
      onSave={() =>
        void run({
          name: "verify",
          send: () =>
            api.send(
              "POST",
              "/api/auth/totp/finish",
              { code },
              needed`turn on authenticator codes`,
            ),
          said: "Authenticator codes are on.",
          done: onClose,
          unsure: onClose,
          read: ["account", "sessions"],
        })
      }
    >
      <p>Add this secret to your authenticator app, then verify a code.</p>
      <div>
        <p className="rounded-control bg-sunk px-3 py-2 font-mono text-small break-all">
          {enrollment.secret}
        </p>
        <p className="mt-1.5 text-small text-ink-muted">
          If you close this before you enter a code, delete Duckets from your app and start again.
        </p>
        <a className={linkClasses} href={enrollment.otpauth_uri}>
          Open authenticator app
        </a>
      </div>
      <TextField
        autoComplete="one-time-code"
        clearError={forget}
        data-dialog-initial-focus
        error={aboutCode ? message : null}
        id="security-code"
        inputMode="numeric"
        label="Authenticator code"
        readOnly={busy !== null}
        value={code}
        onChange={(event) => setCode(event.target.value)}
      />
    </FormWindow>
  );
}

type PasskeyOptions = Record<string, unknown> & { challenge_id: string };

// Adds a passkey, or with one renames or removes it.
export function PasskeyWindow({
  addedRef,
  changes,
  passkey,
  returnFocusRef,
  onClose,
}: WindowProps & { addedRef: RefObject<{ id: string } | null>; passkey: Passkey | null }) {
  const [name, setName] = useState(passkey?.name ?? "");
  const [unnamed, setUnnamed] = useState(false);
  const [asking, setAsking] = useState(false); // before removing it
  const nameRef = useRef<HTMLInputElement>(null);
  const { busy, changing, failure, forget, here, run } = changes;
  const trimmed = name.trim(); // what's sent: the server refuses spaces at the ends
  const changed = passkey ? trimmed !== passkey.name : name !== "";
  const added = passkey ? formatDateTime(passkey.created_at) : "";
  const address = passkey ? `/api/auth/passkeys/${encodeURIComponent(passkey.id)}` : "";

  // Ends the browser's prompt when the page goes: Duckets wouldn't save a passkey made after that.
  const promptRef = useRef<AbortController | null>(null);
  useEffect(() => () => promptRef.current?.abort(), []);

  function save() {
    setUnnamed(!trimmed);
    if (!trimmed) {
      forget();
      nameRef.current?.focus();
    } else if (passkey) {
      void run({
        name: "save",
        send: () => api.send("PATCH", address, { name: trimmed }),
        said: "Name saved.",
        done: onClose,
        read: ["passkeys"],
      });
    } else add();
  }

  function add() {
    const read: "passkeys"[] = []; // only once a passkey has been sent
    const what = needed`add a passkey`;
    void run({
      name: "save",
      send: async () => {
        const options = await api.send<PasskeyOptions>(
          "POST",
          "/api/auth/passkeys/options",
          undefined,
          what,
        );
        if (!here.current) return;
        promptRef.current = new AbortController();
        const made = await createPasskey(options, promptRef.current.signal);
        if (!here.current) return;
        read.push("passkeys");
        try {
          addedRef.current = await api.send<{ id: string }>(
            "POST",
            "/api/auth/passkeys",
            { challenge_id: options.challenge_id, name: trimmed, passkey: made },
            what,
          );
        } catch (error) {
          if (!notConfirmed(error)) throw error;
          // The browser may have kept one that Duckets didn't: say so, as when its prompt is cancelled.
          read.pop();
          throw new DOMException("Not confirmed", "NotAllowedError");
        }
      },
      said: `Added ${trimmed}.`,
      done: onClose,
      read,
    });
  }

  function remove() {
    void run({
      name: "remove",
      // Two can have the same name.
      send: () =>
        api.send(
          "DELETE",
          address,
          undefined,
          needed`remove the passkey "${passkey!.name}", added ${added}`,
        ),
      said: `Removed ${passkey!.name}.`,
      done: onClose,
      read: ["sessions", "passkeys"],
    });
  }

  return (
    <>
      <FormWindow
        changed={changed}
        extra={
          passkey && !changed ? (
            <Button
              aria-disabled={changing}
              className="ml-auto"
              kind="remove"
              working={busy === "remove"}
              onClick={() => {
                if (!changing) setAsking(true);
              }}
            >
              {busy === "remove" ? "Removing…" : "Remove"}
            </Button>
          ) : null
        }
        failure={failure ? securityErrorMessage(failure) : null}
        off={changing}
        returnFocusRef={returnFocusRef}
        saveLabel={passkey ? "Save" : "Add passkey"}
        title={passkey ? "Edit passkey" : "Add a passkey"}
        // Adding one isn't a change to save, so closing that doesn't ask.
        unsaved={passkey ? `You renamed “${passkey.name}” and haven't saved it.` : undefined}
        waiting={busy !== null}
        working={busy === "save" && (passkey ? "Saving…" : "Adding…")}
        onClose={onClose}
        onDiscard={() => {
          setName(passkey?.name ?? "");
          setUnnamed(false);
          forget();
        }}
        onSave={save}
      >
        <TextField
          autoComplete="off"
          clearError={() => setUnnamed(false)}
          data-dialog-initial-focus
          error={unnamed ? "Give the passkey a name." : null}
          help={
            passkey
              ? `Added ${added}.`
              : "Something that tells you which device it's on. Your browser asks for the passkey next."
          }
          id="security-passkey-name"
          label="Name"
          readOnly={busy !== null}
          ref={nameRef}
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
      </FormWindow>
      {passkey && asking ? (
        <RemoveQuestion
          answer="Remove"
          title={`Remove the passkey "${passkey.name}"?`}
          onAnswer={remove}
          onClose={() => setAsking(false)}
        >
          Added {added}. Your other devices are signed out.
        </RemoveQuestion>
      ) : null}
    </>
  );
}

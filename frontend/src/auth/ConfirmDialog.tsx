import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { useLocation } from "react-router";
import { api, ApiError, requestConfirmation, type ConfirmationRequest } from "../api/client";
import type { AuthUser } from "./AuthGate";
import { authErrorMessage } from "./messages";
import { getPasskey } from "./webauthn";

type Props = {
  user: AuthUser;
};

type PasskeyOptions = Record<string, unknown> & { challenge_id: string };

function passkeysAvailable(): boolean {
  return (
    typeof window.PublicKeyCredential !== "undefined" &&
    typeof navigator.credentials?.get === "function"
  );
}

// `what` completes "This is needed to …". Read it once, from what `action` will send.
export async function confirmAction<T>(what: string, action: () => Promise<T>): Promise<T> {
  await requestConfirmation(what);
  return action();
}

export function ConfirmationProvider({ user }: Props) {
  const { pathname } = useLocation();
  const shownPath = useRef(pathname);
  const [request, setRequest] = useState<ConfirmationRequest | null>(null);
  const requestRef = useRef<ConfirmationRequest | null>(null);
  const dialogRef = useRef<HTMLElement | null>(null);
  const returnFocusRef = useRef<HTMLElement | null>(null);
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const inFlight = useRef<ConfirmationRequest | null>(null);
  // Ends the browser's passkey prompt, which would otherwise outlive the dialog.
  const passkeyPrompt = useRef<AbortController | null>(null);
  const pendingRef = useRef(false);
  pendingRef.current = pending;
  const canUsePasskey = passkeysAvailable();

  function discard() {
    requestRef.current?.reject(new Error("Confirmation discarded"));
    requestRef.current = null;
    passkeyPrompt.current?.abort();
    inFlight.current = null;
    setRequest(null);
    setPassword("");
    setError(null);
    setPending(false);
  }

  useEffect(() => {
    const open = (event: Event) => {
      const detail = (event as CustomEvent<ConfirmationRequest>).detail;
      detail.handled = true;
      requestRef.current = detail;
      returnFocusRef.current =
        document.activeElement instanceof HTMLElement ? document.activeElement : null;
      setPassword("");
      setError(null);
      setRequest(detail);
    };
    window.addEventListener("duckets:confirm-required", open);
    window.addEventListener("duckets:signed-out", discard);
    return () => {
      window.removeEventListener("duckets:confirm-required", open);
      window.removeEventListener("duckets:signed-out", discard);
      requestRef.current?.reject(new Error("Confirmation discarded"));
      requestRef.current = null;
      passkeyPrompt.current?.abort();
    };
  }, []);

  useLayoutEffect(() => {
    if (shownPath.current === pathname) return;
    shownPath.current = pathname;
    discard();
  }, [pathname]);

  useLayoutEffect(() => {
    if (!request) return;
    const dialog = dialogRef.current;
    if (!dialog) return;
    const controls = focusableControls(dialog);
    const initial =
      dialog.querySelector<HTMLElement>("[data-confirm-initial-focus]") ?? controls[0];
    initial?.focus();
    const containFocus = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape" && !pendingRef.current) {
        event.preventDefault();
        cancel();
        return;
      }
      if (event.key !== "Tab") return;
      const currentControls = focusableControls(dialog);
      event.preventDefault();
      if (currentControls.length === 0) {
        dialog.focus();
        return;
      }
      const activeIndex = currentControls.indexOf(document.activeElement as HTMLElement);
      const nextIndex = event.shiftKey
        ? activeIndex <= 0
          ? currentControls.length - 1
          : activeIndex - 1
        : activeIndex < 0 || activeIndex === currentControls.length - 1
          ? 0
          : activeIndex + 1;
      currentControls[nextIndex]?.focus();
    };
    document.addEventListener("keydown", containFocus, true);

    return () => {
      document.removeEventListener("keydown", containFocus, true);
      const target = returnFocusRef.current;
      returnFocusRef.current = null;
      if (target?.isConnected) target.focus();
    };
  }, [request]);

  function closeResolved() {
    requestRef.current?.resolve();
    requestRef.current = null;
    setRequest(null);
    setPassword("");
    setError(null);
  }

  function cancel() {
    requestRef.current?.reject(new Error("Confirmation cancelled"));
    requestRef.current = null;
    setRequest(null);
    setPassword("");
    setError(null);
  }

  async function confirm(action: (stillOpen: () => boolean) => Promise<void>) {
    const started = requestRef.current;
    if (!started || inFlight.current) return;
    // Leaving the page discards the request; its late answer must not settle a newer one.
    const stillOpen = () => requestRef.current === started;
    inFlight.current = started;
    setPending(true);
    setError(null);
    try {
      await action(stillOpen);
      if (stillOpen()) closeResolved();
    } catch (caught) {
      if (!stillOpen()) return;
      if (caught instanceof ApiError && caught.status === 401 && caught.code === "signed_out") {
        requestRef.current?.reject(caught);
        requestRef.current = null;
        setRequest(null);
      } else {
        setError(authErrorMessage(caught));
      }
    } finally {
      if (inFlight.current === started) {
        inFlight.current = null;
        setPending(false);
      }
    }
  }

  async function submitPassword(event: FormEvent) {
    event.preventDefault();
    await confirm(() => api.send("POST", "/api/auth/confirm", { password }));
  }

  async function confirmWithPasskey() {
    await confirm(async (stillOpen) => {
      const options = await api.send<PasskeyOptions>("POST", "/api/auth/confirm/options");
      if (!stillOpen()) return;
      passkeyPrompt.current = new AbortController();
      const passkey = await getPasskey(options, passkeyPrompt.current.signal);
      if (!stillOpen()) return;
      await api.send("POST", "/api/auth/confirm", {
        challenge_id: options.challenge_id,
        passkey,
      });
    });
  }

  return (
    <>
      {request ? (
        <div className="fixed inset-0 z-50 grid place-items-center bg-[rgb(var(--tint)/0.35)] p-6">
          <section
            aria-describedby="confirm-what"
            aria-labelledby="confirm-title"
            aria-modal="true"
            className="w-full max-w-sm rounded-card border border-line bg-card p-6 shadow-popover"
            ref={dialogRef}
            role="dialog"
            tabIndex={-1}
          >
            <h2 className="text-heading font-semibold" id="confirm-title">
              Confirm it's you
            </h2>
            <p className="mt-2" id="confirm-what">
              {`This is needed to ${request.what ?? "finish what you just started"}.`}
            </p>

            {user.has_password ? (
              <form className="mt-5 space-y-4" onSubmit={submitPassword}>
                <div>
                  <label className="block text-small font-medium" htmlFor="confirm-password">
                    Current password
                  </label>
                  <input
                    id="confirm-password"
                    className="mt-1 w-full rounded-lg border border-field-line bg-card px-3 py-2"
                    type="password"
                    autoComplete="current-password"
                    data-confirm-initial-focus
                    required
                    value={password}
                    onChange={(event) => setPassword(event.target.value)}
                  />
                </div>
                <button
                  className="w-full rounded-lg bg-accent px-4 py-2 font-medium text-accent-ink disabled:opacity-60"
                  disabled={pending}
                  type="submit"
                >
                  {pending ? "Confirming…" : "Confirm"}
                </button>
              </form>
            ) : (
              <p className="mt-5 text-small text-ink-muted">
                Confirm with a passkey for {user.email}.
              </p>
            )}

            {canUsePasskey ? (
              <button
                className="mt-3 w-full rounded-lg border border-line bg-card px-4 py-2 font-medium disabled:opacity-60"
                disabled={pending}
                data-confirm-initial-focus
                type="button"
                onClick={() => void confirmWithPasskey()}
              >
                {pending ? "Confirming…" : "Use a passkey"}
              </button>
            ) : null}

            {error ? (
              <p className="mt-4 text-small font-medium" role="alert">
                {error}
              </p>
            ) : null}
            <button
              className="mt-4 text-small font-medium text-ink-muted underline disabled:opacity-60"
              disabled={pending}
              type="button"
              onClick={cancel}
            >
              Cancel
            </button>
          </section>
        </div>
      ) : null}
    </>
  );
}

function focusableControls(dialog: HTMLElement): HTMLElement[] {
  return Array.from(
    dialog.querySelectorAll<HTMLElement>("button:not(:disabled), input:not(:disabled)"),
  );
}

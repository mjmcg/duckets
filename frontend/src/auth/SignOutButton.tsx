import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useLocation } from "react-router";
import { api, pageNavigation, publishAuthChange, watchPage } from "../api/client";
import { authErrorMessage } from "./messages";
import { isPublicAuthPath, signInPath } from "./navigation";

type Props = {
  className?: string;
  label?: string;
  // Loaded after signing out, in place of the sign-in page, if the person hasn't left.
  destination?: string;
  onPendingChange?: (pending: boolean) => void;
};

export function SignOutButton({
  className = "mt-2 text-small font-medium text-ink-muted underline disabled:opacity-60",
  label = "Sign out",
  destination,
  onPendingChange,
}: Props) {
  const queryClient = useQueryClient();
  const location = useLocation();
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function signOut() {
    if (pending) return;
    setPending(true);
    onPendingChange?.(true);
    setError(null);
    const stillThere = watchPage();
    try {
      await api.send<void>("POST", "/api/auth/sign-out");
      publishAuthChange();
      window.dispatchEvent(new CustomEvent("duckets:signed-out"));
      queryClient.clear();
      if (destination && stillThere()) {
        pageNavigation.load(destination);
        return;
      }
      // Someone who left the page that named a destination signs out from the one open now.
      const { pathname, search, hash } = destination ? window.location : location;
      const currentPath = `${pathname}${search}${hash}`;
      pageNavigation.load(
        isPublicAuthPath(pathname) ? currentPath : signInPath(currentPath, window.location.origin),
      );
    } catch (caught) {
      setError(authErrorMessage(caught));
    } finally {
      setPending(false);
      onPendingChange?.(false);
    }
  }

  return (
    <>
      <button
        className={className}
        disabled={pending}
        type="button"
        onClick={() => void signOut()}
      >
        {pending ? "Signing out…" : label}
      </button>
      {error ? (
        <p className="mt-2 text-micro font-medium" role="alert">
          {error}
        </p>
      ) : null}
    </>
  );
}

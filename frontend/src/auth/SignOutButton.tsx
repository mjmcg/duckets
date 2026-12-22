import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useLocation } from "react-router";
import { api, pageNavigation, publishAuthChange } from "../api/client";
import { authErrorMessage } from "./messages";
import { signInPath } from "./navigation";

type Props = {
  className?: string;
  label?: string;
  // Loaded after signing out, in place of the sign-in page.
  destination?: string;
  onPendingChange?: (pending: boolean) => void;
};

export function SignOutButton({
  className = "mt-2 text-sm font-medium text-muted underline disabled:opacity-60",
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
    try {
      await api.send<void>("POST", "/api/auth/sign-out");
      publishAuthChange();
      window.dispatchEvent(new CustomEvent("duckets:signed-out"));
      queryClient.clear();
      const currentPath = `${location.pathname}${location.search}${location.hash}`;
      pageNavigation.load(destination ?? signInPath(currentPath, window.location.origin));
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
        <p className="mt-2 text-xs font-medium" role="alert">
          {error}
        </p>
      ) : null}
    </>
  );
}

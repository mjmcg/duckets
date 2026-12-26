import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useLocation } from "react-router";
import { api, pageNavigation, publishAuthChange, watchPage } from "../api/client";
import { Button } from "../components/ui/button";
import { ErrorMessage } from "../components/ui/field";
import { authErrorMessage } from "./messages";
import { isPublicAuthPath, signInPath } from "./navigation";

type Props = {
  main?: boolean; // the page's main button, as wide as its card
  label?: string;
  // Loaded after signing out, in place of the sign-in page, if the person hasn't left.
  destination?: string;
  onPendingChange?: (pending: boolean) => void;
};

export function SignOutButton({
  main = false,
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
      <Button
        className={main ? "w-full" : "mt-2"}
        disabled={pending}
        kind={main ? "main" : "standard"}
        size={main ? "normal" : "small"}
        working={pending}
        onClick={() => void signOut()}
      >
        {pending ? "Signing out…" : label}
      </Button>
      {error ? (
        <div className="mt-2">
          <ErrorMessage>{error}</ErrorMessage>
        </div>
      ) : null}
    </>
  );
}

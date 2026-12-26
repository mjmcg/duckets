import { useQueryClient } from "@tanstack/react-query";
import {
  createContext,
  type ReactNode,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { useLocation, useNavigationType } from "react-router";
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

function useSigningOut({
  destination,
  onPendingChange,
}: Pick<Props, "destination" | "onPendingChange"> = {}) {
  const queryClient = useQueryClient();
  const location = useLocation();
  const here = useRef(location);
  here.current = location;
  const running = useRef(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function signOut() {
    if (running.current) return;
    running.current = true;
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
      const { pathname, search, hash } = destination ? window.location : here.current;
      const currentPath = `${pathname}${search}${hash}`;
      pageNavigation.load(
        isPublicAuthPath(pathname) ? currentPath : signInPath(currentPath, window.location.origin),
      );
    } catch (caught) {
      setError(authErrorMessage(caught));
    } finally {
      running.current = false;
      setPending(false);
      onPendingChange?.(false);
    }
  }

  return { error, pending, signOut, clearError: () => setError(null) };
}

type SigningOut = { error: string | null; pending: boolean; signOut: () => Promise<void> };

const SignOutContext = createContext<SigningOut | null>(null);

// For Sign out in the person's menu. The frame is drawn afresh for another household, so whether
// it's working or has failed is kept here, above every page, and so is the message.
export function SignOutProvider({ children }: { children: ReactNode }) {
  const { clearError, ...signingOut } = useSigningOut();
  const { error } = signingOut;
  const { pathname } = useLocation();
  const how = useNavigationType();
  const messageRef = useRef<HTMLDivElement>(null);

  // A redirect isn't the person going to another page.
  useLayoutEffect(() => {
    if (how !== "REPLACE") clearError();
  }, [pathname]);

  useEffect(() => {
    if (error) messageRef.current?.scrollIntoView?.({ block: "nearest" });
  }, [error]);

  return (
    <SignOutContext.Provider value={signingOut}>
      {error ? (
        <div className="border-b border-line bg-card px-4 py-3" ref={messageRef}>
          <ErrorMessage>{error}</ErrorMessage>
        </div>
      ) : null}
      {children}
    </SignOutContext.Provider>
  );
}

export function useSignOut(): SigningOut {
  const signingOut = useContext(SignOutContext);
  if (!signingOut) throw new Error("useSignOut requires SignOutProvider");
  return signingOut;
}

export function SignOutButton({
  main = false,
  label = "Sign out",
  destination,
  onPendingChange,
}: Props) {
  const { error, pending, signOut } = useSigningOut({ destination, onPendingChange });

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

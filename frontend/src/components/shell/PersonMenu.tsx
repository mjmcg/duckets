import { useQueryClient } from "@tanstack/react-query";
import { ChevronsUpDown, LoaderCircle, LogOut, Users } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { useSignOut } from "../../auth/SignOutButton";
import { Popup, popupRow } from "../ui/popup";
import { menuName, menuRow } from "./Nav";

export function PersonMenu({ icons }: { icons: boolean }) {
  const user = useQueryClient().getQueryData<{
    email: string;
    display_name: string;
    is_admin: boolean;
  }>(["auth", "me"]);
  const { error, pending, signOut } = useSignOut();
  const [open, setOpen] = useState(false);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const name = user?.display_name ?? "You";

  // A failed sign-out closes the menu, so the message at the top of the page is seen.
  useEffect(() => {
    if (!error) return;
    if (panelRef.current?.contains(document.activeElement)) buttonRef.current?.focus();
    setOpen(false);
  }, [error]);

  return (
    <Popup
      busy={pending}
      button={{
        "aria-label": `${name}: your menu`,
        className: menuRow(false),
        title: name,
        children: (
          <>
            {/* As wide as an icon and its room. */}
            <span
              aria-hidden="true"
              className="-mx-0.5 grid size-6 shrink-0 place-items-center rounded-full bg-nav-current text-micro font-bold text-on-ink"
            >
              {[...name][0]}
            </span>
            <span className={`text-ink ${menuName(icons)}`}>{name}</span>
            {icons ? null : <ChevronsUpDown aria-hidden="true" className="size-4 shrink-0" />}
          </>
        ),
      }}
      buttonRef={buttonRef}
      label="Your menu"
      open={open}
      place="bottom-full left-0 mb-1.5 origin-bottom-left"
      onOpenChange={setOpen}
    >
      <div ref={panelRef}>
        <div className="mb-1.5 border-b border-line px-2.5 py-2 wrap-anywhere">
          <p className="font-semibold">{name}</p>
          <p className="text-small text-ink-muted">{user?.email}</p>
        </div>
        {user?.is_admin ? (
          <Link
            className={popupRow}
            to="/admin/users"
            onClick={() => {
              if (!pending) setOpen(false);
            }}
          >
            <Users aria-hidden="true" className="shrink-0" size={18} strokeWidth={1.9} />
            Duckets Admin
          </Link>
        ) : null}
        <button
          aria-disabled={pending}
          className={`${popupRow} ${pending ? "cursor-progress" : ""}`}
          type="button"
          onClick={() => void signOut()}
        >
          {pending ? (
            <LoaderCircle aria-hidden="true" className="shrink-0 motion-safe:animate-spin" size={18} />
          ) : (
            <LogOut aria-hidden="true" className="shrink-0" size={18} strokeWidth={1.9} />
          )}
          {pending ? "Signing out…" : "Sign out"}
        </button>
      </div>
    </Popup>
  );
}

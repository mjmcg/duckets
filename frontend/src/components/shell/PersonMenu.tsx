import { useQueryClient } from "@tanstack/react-query";
import { ChevronsUpDown, LogOut, Users } from "lucide-react";
import { useLayoutEffect, useRef, useState } from "react";
import { Link, useLocation } from "react-router";
import { useSignOut } from "../../auth/SignOutButton";
import { Popup, popupRow } from "../ui/popup";
import { menuName, menuRow } from "./Nav";

export function PersonMenu({ icons }: { icons: boolean }) {
  const user = useQueryClient().getQueryData<{
    email: string;
    display_name: string;
    is_admin: boolean;
  }>(["auth", "me"]);
  const signOut = useSignOut();
  const [open, setOpen] = useState(false);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const name = user?.display_name ?? "You";
  const { key } = useLocation();

  useLayoutEffect(() => setOpen(false), [key]); // on going to any page, as the phone's menu does

  return (
    <Popup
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
      <div className="mb-1.5 border-b border-line px-2.5 py-2 wrap-anywhere">
        <p className="font-semibold">{name}</p>
        <p className="text-small text-ink-muted">{user?.email}</p>
      </div>
      {user?.is_admin ? (
        <Link className={popupRow} to="/admin/users">
          <Users aria-hidden="true" className="shrink-0" size={18} strokeWidth={1.9} />
          Duckets Admin
        </Link>
      ) : null}
      <button className={popupRow} type="button" onClick={() => void signOut()}>
        <LogOut aria-hidden="true" className="shrink-0" size={18} strokeWidth={1.9} />
        Sign out
      </button>
    </Popup>
  );
}

import { Pencil, Plus } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Button } from "../../components/ui/button";
import { NOT_YET } from "./answers";
import { EditWindow } from "./EditWindow";
import type { Kind, Row } from "./memberRules";
import { Card, Said, Unread } from "./parts";
import { useMemberSaves, useRows } from "./useMembers";
import { useRole } from "./useRole";

const kinds = [
  {
    kind: "people",
    title: "Members",
    add: "Add a member",
    unread: "the members",
    none: "Nobody yet.",
    start:
      " Add yourself first, then anyone else you plan for. Then you can say who owns each account.",
  },
  {
    kind: "employers",
    title: "Employers",
    add: "Add an employer",
    unread: "the employers",
    none: "None yet.",
    start: " Add one if you have a workplace plan or company stock.",
  },
] as const;

const day = (date: string) =>
  new Date(`${date}T00:00`).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
  });

function facts(row: Row): string {
  if (!("birth_date" in row)) return row.symbol ? `Ticker ${row.symbol}` : "No ticker";
  return [
    row.is_dependent ? "Dependent" : "Adult",
    `Born ${day(row.birth_date)}`,
    ...(row.planned_retirement ? [`Plans to retire ${day(row.planned_retirement)}`] : []),
  ].join(" · ");
}

const pencilOf = (kind: Kind, { id }: Row) => `edit-${kind}-${id}`;

export function MemberCards() {
  const canEdit = useRole() !== "viewer";
  const lists = { people: useRows("people"), employers: useRows("employers") };
  const [open, setOpen] = useState<{ kind: Kind; row: Row | null } | null>(null);
  const saves = useMemberSaves(); // with a window open, only what it has sent
  const { last, waiting, late, failure, forget } = saves;
  const rootRef = useRef<HTMLDivElement>(null);

  // Where the cursor goes once a window has closed: the first of these that's there. A row just
  // added is drawn a moment later, so it waits for that.
  const goTo = useRef<string[]>([]);
  useEffect(() => {
    if (!open || last?.status !== "success") return;
    goTo.current = [last.variables!.sent ? pencilOf(open.kind, last.data!) : `add-${open.kind}`];
    setOpen(null);
  }, [open, last]);
  useEffect(() => {
    if (open) return;
    for (const place of goTo.current) {
      const control = rootRef.current?.querySelector<HTMLElement>(`[data-place="${place}"]`);
      if (!control) continue;
      goTo.current = [];
      control.focus();
      return;
    }
  });

  function openWindow(kind: Kind, row: Row | null) {
    if (waiting) return;
    goTo.current = [];
    forget();
    setOpen({ kind, row });
  }

  function closeWindow() {
    if (!open) return;
    // The row being removed can still go, and the cursor with it.
    const going = waiting && !last?.variables?.sent;
    goTo.current = [
      ...(open.row && !going ? [pencilOf(open.kind, open.row)] : []),
      `add-${open.kind}`,
    ];
    forget();
    setOpen(null);
  }

  let said: string | null = null;
  if (waiting) said = late ? NOT_YET : "Saving…";
  else if (last?.status === "success" && !last.variables?.sent) said = `Removed ${last.data!.name}.`;

  return (
    <div className="space-y-3.5" ref={rootRef}>
      {kinds.map(({ kind, title, add, unread, none, start }) => {
        const list = lists[kind];
        // An empty list from before may be out of date, so one that can't be read again doesn't
        // say there are none.
        const rows = list.isError && !list.data?.length ? undefined : list.data;
        return (
          <Card aria-label={title} className="pb-1!" key={kind}>
            <div className="flex min-h-9 flex-wrap items-center justify-between gap-x-3 gap-y-1 pb-1.5">
              <h3 className="text-title font-bold">{title}</h3>
              {canEdit && rows ? (
                <Button
                  aria-disabled={waiting}
                  aria-label={add}
                  data-place={`add-${kind}`}
                  size="small"
                  onClick={() => openWindow(kind, null)}
                >
                  <Plus aria-hidden="true" className="shrink-0" size={16} />
                  Add
                </Button>
              ) : null}
            </div>
            {rows && (list.isError || list.fetchStatus === "paused") ? (
              <div className="border-t border-line py-2.5">
                <Unread query={list} what={unread} />
              </div>
            ) : null}
            {!rows ? (
              <div className="pb-2">
                <Unread query={list} what={unread} />
              </div>
            ) : rows.length === 0 ? (
              <p className="border-t border-line pt-2.5 pb-3 text-small text-pretty text-ink-muted">
                {none}
                {canEdit ? start : null}
              </p>
            ) : (
              <ul>
                {rows.map((row) => (
                  <li className="flex items-center gap-3 border-t border-line py-2" key={row.id}>
                    <div className="min-w-0 flex-1 wrap-anywhere">
                      <p className="font-semibold">{row.name}</p>
                      <p className="text-small text-ink-muted">{facts(row)}</p>
                    </div>
                    {canEdit ? (
                      <button
                        aria-disabled={waiting}
                        aria-label={`Edit ${row.name}`}
                        className={`-mr-2 grid min-h-control min-w-control shrink-0 place-items-center rounded-control border text-ink-muted ${
                          waiting
                            ? "cursor-not-allowed border-line bg-sunk" // as Button looks then
                            : "border-transparent hover:bg-sunk hover:text-ink"
                        }`}
                        data-place={pencilOf(kind, row)}
                        type="button"
                        onClick={() => openWindow(kind, row)}
                      >
                        <Pencil aria-hidden="true" size={18} strokeWidth={1.9} />
                      </button>
                    ) : null}
                  </li>
                ))}
              </ul>
            )}
          </Card>
        );
      })}
      <Said errors={failure && !open ? [failure] : []} text={open ? null : said} />
      {/* Whatever their role is by now: what's typed stays until they close it. */}
      {open ? (
        <EditWindow
          kind={open.kind}
          row={open.row}
          rows={lists[open.kind].data ?? []}
          saves={saves}
          onClose={closeWindow}
        />
      ) : null}
    </div>
  );
}

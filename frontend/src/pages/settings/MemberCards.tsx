import { Pencil, Plus } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Button } from "../../components/ui/button";
import { EditWindow } from "./EditWindow";
import { type Kind, type Row, toSend, typedFrom } from "./memberRules";
import { Card, Said, Unread } from "./parts";
import { useChange, useRows, whyNot } from "./useMembers";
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
  const [removed, setRemoved] = useState<{ kind: Kind; row: Row } | null>(null); // for Undo
  const [undone, setUndone] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const [undoing, setUndoing] = useState(false);
  const undoingRef = useRef(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const change = useChange();

  // Where the cursor goes once a window has closed: the first of these that's there. A row just
  // added is drawn a moment later, so it waits for that.
  const goTo = useRef<string[]>([]);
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
    goTo.current = [];
    setOpen({ kind, row });
  }

  function say(next: { kind: Kind; row: Row } | null) {
    setRemoved(next);
    setUndone(false);
    setFailure(null);
  }

  async function undo() {
    if (undoingRef.current || !removed) return;
    const { kind, row } = removed;
    undoingRef.current = true;
    setUndoing(true);
    setFailure(null);
    try {
      const added = await change(kind, null, toSend(kind, typedFrom(row), row));
      goTo.current = [pencilOf(kind, added)];
      say(null);
      setUndone(true);
    } catch (error) {
      setFailure(whyNot(error));
    }
    undoingRef.current = false;
    setUndoing(false);
  }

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
                        aria-label={`Edit ${row.name}`}
                        className="-mr-2 grid min-h-control min-w-control shrink-0 place-items-center rounded-control text-ink-muted hover:bg-sunk hover:text-ink"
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
      <Said
        errors={failure ? [failure] : []}
        text={removed ? `Removed ${removed.row.name}.` : undone ? "Undone." : null}
      >
        {removed ? (
          <Button
            aria-disabled={undoing}
            data-place="undo"
            kind="quiet"
            size="small"
            working={undoing}
            onClick={() => void undo()}
          >
            Undo
          </Button>
        ) : null}
      </Said>
      {/* Whatever their role is by now: what's typed stays until they close it. */}
      {open ? (
        <EditWindow
          kind={open.kind}
          row={open.row}
          rows={lists[open.kind].data ?? []}
          onClose={() => {
            goTo.current = [...(open.row ? [pencilOf(open.kind, open.row)] : []), `add-${open.kind}`];
            setOpen(null);
          }}
          onRemoved={(row) => {
            goTo.current = ["undo"];
            say({ kind: open.kind, row });
            setOpen(null);
          }}
          onSaved={(saved) => {
            goTo.current = [pencilOf(open.kind, saved)];
            say(null);
            setOpen(null);
          }}
        />
      ) : null}
    </div>
  );
}

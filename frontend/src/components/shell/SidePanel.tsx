import { PanelRightClose, PanelRightOpen } from "lucide-react";
import { useId, useState } from "react";
import { Separator } from "../ui/separator";
import type { PanelSection } from "./PanelContext";

const storageKey = "duckets.panel.collapsed";

function storedCollapsed(): boolean {
  try {
    return localStorage.getItem(storageKey) === "true";
  } catch {
    return false;
  }
}

function rememberCollapsed(collapsed: boolean): void {
  try {
    localStorage.setItem(storageKey, String(collapsed));
  } catch {
    return;
  }
}

export function SidePanel({ sections }: { sections: PanelSection[] }) {
  const [collapsed, setCollapsed] = useState(storedCollapsed);
  const contentId = useId();
  const toggleLabel = collapsed ? "Expand side panel" : "Collapse side panel";
  const ToggleIcon = collapsed ? PanelRightOpen : PanelRightClose;

  function toggle() {
    const next = !collapsed;
    rememberCollapsed(next);
    setCollapsed(next);
  }

  return (
    <aside
      aria-label="Details"
      className={`border-t border-border bg-surface lg:border-t-0 lg:border-l ${collapsed ? "" : "lg:w-72"}`}
    >
      <div className="flex items-center justify-between gap-3 p-3">
        {!collapsed && <span className="text-sm font-semibold">Details</span>}
        <button
          type="button"
          aria-label={toggleLabel}
          aria-expanded={!collapsed}
          aria-controls={contentId}
          title={toggleLabel}
          onClick={toggle}
          className="rounded-md p-2 text-muted hover:bg-subtle hover:text-ink"
        >
          <ToggleIcon aria-hidden="true" size={18} />
        </button>
      </div>
      <div id={contentId} hidden={collapsed}>
        <Separator />
        {sections.map(({ title, content }) => (
          <section key={title} className="space-y-2 border-b border-border p-4">
            <h2 className="text-sm font-semibold">{title}</h2>
            <div className="text-sm">{content}</div>
          </section>
        ))}
      </div>
    </aside>
  );
}

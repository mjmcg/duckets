import { Monitor, Moon, Sun } from "lucide-react";
import { useEffect, useState } from "react";
import { Choices } from "../../components/ui/choices";
import { Card, PageHeading } from "./parts";

const modes = [
  { value: "light", label: "Light", picture: <Sun aria-hidden="true" size={18} /> },
  { value: "dark", label: "Dark", picture: <Moon aria-hidden="true" size={18} /> },
  { value: "auto", label: "Auto", picture: <Monitor aria-hidden="true" size={18} /> },
] as const;

// Each A is as big as its size makes text look beside the others.
const sizes = [
  { value: "sm", label: "Small", a: "text-small" },
  { value: "md", label: "Default", a: "text-body" },
  { value: "lg", label: "Large", a: "text-[1.1875rem]" },
  { value: "xl", label: "Extra large", a: "text-[1.375rem]" },
] as const;

type Mode = (typeof modes)[number]["value"];
type Size = (typeof sizes)[number]["value"];
type Look = { mode: Mode; textSize: Size };

const MODE = "duckets.appearance.mode";
const SIZE = "duckets.appearance.textSize";

let unkept: Look | null = null; // a choice the browser wouldn't store, until Duckets is loaded again

function read(): Look {
  if (unkept) return unkept;
  try {
    const mode = localStorage.getItem(MODE);
    const size = localStorage.getItem(SIZE);
    return {
      mode: mode === "light" || mode === "dark" ? mode : "auto",
      textSize: size === "sm" || size === "lg" || size === "xl" ? size : "md",
    };
  } catch {
    return { mode: "auto", textSize: "md" };
  }
}

function keep(key: string, value: string | null) {
  if (value === null) localStorage.removeItem(key);
  else localStorage.setItem(key, value);
}

export function Appearance() {
  const [look, setLook] = useState(read);

  useEffect(() => {
    const changed = ({ key }: StorageEvent) => {
      if (key !== null && key !== MODE && key !== SIZE) return;
      unkept = null;
      setLook(read());
    };
    window.addEventListener("storage", changed);
    return () => window.removeEventListener("storage", changed);
  }, []);

  function choose(next: Look) {
    // What `appearance.js` reads: nothing for Auto and Default.
    const mode = next.mode === "auto" ? null : next.mode;
    const textSize = next.textSize === "md" ? null : next.textSize;
    try {
      keep(MODE, mode);
      keep(SIZE, textSize);
      unkept = null;
    } catch {
      unkept = next;
    }
    setLook(next);
    window.dispatchEvent(new CustomEvent("duckets:appearance", { detail: { mode, textSize } }));
  }

  return (
    <>
      <PageHeading title="Appearance">
        These change this device only. Your other devices keep their own.
      </PageHeading>
      <div className="space-y-3">
        <Card className="flex flex-wrap items-start justify-between gap-x-5 gap-y-2.5">
          <div className="min-w-0 flex-[1_1_13.75rem]">
            <h3 className="text-title font-bold" id="look-mode">
              Light or dark
            </h3>
            <p className="text-small text-pretty text-ink-muted" id="look-mode-help">
              Auto matches this device, and changes when it does.
            </p>
          </div>
          <Choices
            aria-describedby="look-mode-help"
            aria-labelledby="look-mode"
            choices={[...modes]}
            className="max-tablet:grid max-tablet:w-full max-tablet:grid-cols-3"
            value={look.mode}
            onChoose={(mode) => choose({ ...look, mode })}
          />
        </Card>
        <Card>
          <h3 className="mb-2 text-title font-bold">Text</h3>
          <p className="font-semibold" id="look-size">
            Text size
          </p>
          <p className="mb-2 text-small text-pretty text-ink-muted" id="look-size-help">
            Everything in Duckets gets bigger or smaller.
          </p>
          <Choices
            aria-describedby="look-size-help"
            aria-labelledby="look-size"
            choices={sizes.map(({ a, ...size }) => ({
              ...size,
              picture: (
                <span aria-hidden="true" className={`${a} leading-none font-bold`}>
                  A
                </span>
              ),
            }))}
            className="max-tablet:grid max-tablet:grid-cols-2"
            value={look.textSize}
            onChoose={(textSize) => choose({ ...look, textSize })}
          />
        </Card>
      </div>
    </>
  );
}

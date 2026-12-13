import {
  createContext, useContext, useEffect, useState,
  type Dispatch, type ReactNode, type SetStateAction,
} from "react";

export type PanelSection = { title: string; content: ReactNode };

const emptySections: PanelSection[] = [];
const SectionsContext = createContext<PanelSection[]>(emptySections);
const SetSectionsContext = createContext<Dispatch<SetStateAction<PanelSection[]>> | null>(null);

export function PanelProvider({ children }: { children: ReactNode }) {
  const [sections, setSections] = useState(emptySections);

  // Publishing sections must not rerender the page that's providing them.
  return (
    <SetSectionsContext value={setSections}>
      <SectionsContext value={sections}>{children}</SectionsContext>
    </SetSectionsContext>
  );
}

export function usePanelSections(): PanelSection[] {
  return useContext(SectionsContext);
}

export function usePanel(sections: PanelSection[]): void {
  const setSections = useContext(SetSectionsContext);
  if (!setSections) throw new Error("usePanel requires an AppShell");

  useEffect(() => {
    setSections(sections);
    return () => setSections((current) => (current === sections ? emptySections : current));
  }, [sections, setSections]);
}

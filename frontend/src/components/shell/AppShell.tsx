import { Outlet } from "react-router";
import { Nav } from "./Nav";
import { PanelProvider, usePanelSections } from "./PanelContext";
import { SidePanel } from "./SidePanel";

function PagePanel() {
  return <SidePanel sections={usePanelSections()} />;
}

export function AppShell() {
  return (
    <PanelProvider>
      <div className="min-h-dvh lg:grid lg:grid-cols-[auto_minmax(0,1fr)_auto]">
        <Nav />
        <main className="min-w-0 p-6 lg:p-8">
          <Outlet />
        </main>
        <PagePanel />
      </div>
    </PanelProvider>
  );
}

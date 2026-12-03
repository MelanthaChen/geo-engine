import { useState, type ReactNode } from "react";
import { Menu, X } from "lucide-react";

import { Sidebar } from "@/components/Sidebar";
import { ContentContainer } from "@/components/layout/PageLayout";

type DashboardLayoutProps = {
  children: ReactNode;
};

export function AppLayout({ children }: DashboardLayoutProps) {
  const [mobileOpen, setMobileOpen] = useState(false);
  return (
    <div className="min-h-screen bg-black text-zinc-100">
      <div className="sticky top-0 z-50 flex items-center justify-between border-b border-zinc-800 bg-zinc-950 px-4 py-3 md:hidden">
        <span className="font-medium">GEO Engine</span>
        <button aria-label={mobileOpen ? "Close navigation" : "Open navigation"} aria-expanded={mobileOpen} onClick={() => setMobileOpen(!mobileOpen)} className="rounded-md p-2 text-zinc-300">
          {mobileOpen ? <X className="h-5 w-5" /> : <Menu className="h-5 w-5" />}
        </button>
      </div>
      {mobileOpen && <button aria-label="Dismiss navigation" className="fixed inset-0 z-30 bg-black/60 md:hidden" onClick={() => setMobileOpen(false)} />}
      <Sidebar mobileOpen={mobileOpen} onNavigate={() => setMobileOpen(false)} />

      <main className="min-h-screen min-w-0 md:pl-64">
        <ContentContainer>{children}</ContentContainer>
      </main>
    </div>
  );
}

export const DashboardLayout = AppLayout;

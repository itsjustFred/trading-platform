import { useState } from "react";
import { NavLink } from "react-router-dom";
import {
  Briefcase,
  Database,
  FileText,
  FlaskConical,
  Grid3x3,
  LineChart,
  ListChecks,
  PanelLeftClose,
  PanelLeftOpen,
  Radio,
  Server,
  TrendingUp,
  Wrench,
  type LucideIcon,
} from "lucide-react";

import { TaskManager } from "./components/TaskManager";
import { cn } from "./ui/cn";

type NavItem = { path: string; label: string; icon: LucideIcon };
type NavGroup = { label: string; items: NavItem[] };

const NAV_GROUPS: NavGroup[] = [
  {
    label: "Research",
    items: [
      { path: "/strategies", label: "Strategies", icon: FlaskConical },
      { path: "/backtests", label: "Backtests", icon: LineChart },
      { path: "/optimizations", label: "Optimizations", icon: Wrench },
      { path: "/matrix-grid", label: "Matrix Grid", icon: Grid3x3 },
    ],
  },
  {
    label: "Trading",
    items: [
      { path: "/portfolios", label: "Portfolios", icon: Briefcase },
      { path: "/live", label: "Live Hub", icon: Radio },
    ],
  },
  {
    label: "System",
    items: [
      { path: "/data", label: "Data", icon: Database },
      { path: "/tasks", label: "Tasks", icon: ListChecks },
      { path: "/services", label: "Services", icon: Server },
      { path: "/logging", label: "Logs", icon: FileText },
    ],
  },
];

const COLLAPSE_KEY = "tp.sidebar.collapsed";

function readCollapsed(): boolean {
  try {
    return window.localStorage.getItem(COLLAPSE_KEY) === "1";
  } catch {
    return false;
  }
}

export function Sidebar() {
  const [collapsed, setCollapsed] = useState(readCollapsed);

  const toggle = () => {
    setCollapsed((current) => {
      const next = !current;
      try {
        window.localStorage.setItem(COLLAPSE_KEY, next ? "1" : "0");
      } catch {
        // Storage unavailable (private mode): the toggle still works for this session.
      }
      return next;
    });
  };

  return (
    <aside
      className={cn(
        "sticky top-0 flex h-screen shrink-0 flex-col border-r border-sidebar-border bg-sidebar text-sm transition-[width] duration-200",
        collapsed ? "w-[56px]" : "w-[220px]",
      )}
    >
      <div className={cn("flex h-14 items-center gap-2 border-b border-sidebar-border", collapsed ? "justify-center" : "px-4")}>
        <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md bg-primary text-primary-foreground">
          <TrendingUp className="h-4 w-4" />
        </div>
        {collapsed ? null : <span className="truncate text-sm font-semibold tracking-tight">Trading Platform</span>}
      </div>

      <nav className="flex-1 overflow-y-auto px-2 py-3" aria-label="Main">
        {NAV_GROUPS.map((group) => (
          <div key={group.label} className="mb-4">
            {collapsed ? (
              <div className="mx-2 mb-1 border-t border-sidebar-border" />
            ) : (
              <div className="px-3 pb-1 text-[10px] font-semibold uppercase tracking-widest text-muted-foreground">
                {group.label}
              </div>
            )}
            <ul className="flex flex-col gap-0.5">
              {group.items.map((item) => {
                const Icon = item.icon;
                return (
                  <li key={item.path}>
                    <NavLink
                      to={item.path}
                      title={collapsed ? item.label : undefined}
                      className={({ isActive }) =>
                        cn(
                          "group flex items-center gap-2 rounded-md py-1.5 transition-colors",
                          collapsed ? "justify-center px-0" : "px-3",
                          isActive
                            ? "bg-sidebar-accent text-foreground"
                            : "text-foreground/75 hover:bg-sidebar-accent/60 hover:text-foreground",
                        )
                      }
                    >
                      {({ isActive }) => (
                        <>
                          <Icon
                            className={cn(
                              "h-4 w-4 shrink-0",
                              isActive ? "text-primary" : "text-muted-foreground group-hover:text-foreground",
                            )}
                          />
                          {collapsed ? null : <span className="truncate">{item.label}</span>}
                        </>
                      )}
                    </NavLink>
                  </li>
                );
              })}
            </ul>
          </div>
        ))}
      </nav>

      <div className="flex flex-col gap-1 border-t border-sidebar-border p-2">
        <TaskManager collapsed={collapsed} />
        <button
          type="button"
          onClick={toggle}
          className={cn(
            "flex cursor-pointer items-center gap-2 rounded-md px-2 py-1.5 text-xs text-muted-foreground hover:bg-sidebar-accent hover:text-foreground",
            collapsed && "justify-center",
          )}
          title={collapsed ? "Expand sidebar" : "Collapse sidebar"}
        >
          {collapsed ? <PanelLeftOpen size={14} /> : <PanelLeftClose size={14} />}
          {collapsed ? null : <span>Collapse</span>}
        </button>
      </div>
    </aside>
  );
}

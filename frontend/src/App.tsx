import { lazy, Suspense } from "react";
import { Routes, Route, Navigate, useLocation } from "react-router-dom";
import { Sidebar } from "./Sidebar";
import { LoadingSpinner } from "./components/LoadingSpinner";
import { ErrorBoundary } from "./components/ErrorBoundary";

const BacktestsPage = lazy(() =>
  import("./pages/BacktestsPage").then((mod) => ({ default: mod.BacktestsPage })),
);
const BacktestDetailPage = lazy(() =>
  import("./pages/BacktestDetailPage").then((mod) => ({
    default: mod.BacktestDetailPage,
  })),
);
const MatrixGridPage = lazy(() =>
  import("./pages/MatrixGridPage").then((mod) => ({ default: mod.MatrixGridPage })),
);
const TradeChartPage = lazy(() =>
  import("./pages/TradeChartPage").then((mod) => ({ default: mod.TradeChartPage })),
);
const ComparePage = lazy(() =>
  import("./pages/ComparePage").then((mod) => ({ default: mod.ComparePage })),
);
const StrategiesPage = lazy(() =>
  import("./pages/StrategiesPage").then((mod) => ({ default: mod.StrategiesPage })),
);
const StrategyDetailPage = lazy(() =>
  import("./pages/StrategyDetailPage").then((mod) => ({
    default: mod.StrategyDetailPage,
  })),
);
const PortfoliosPage = lazy(() =>
  import("./pages/PortfoliosPage").then((mod) => ({ default: mod.PortfoliosPage })),
);
const PortfolioDetailPage = lazy(() =>
  import("./pages/PortfolioDetailPage").then((mod) => ({
    default: mod.PortfolioDetailPage,
  })),
);
const LoggingPage = lazy(() =>
  import("./pages/LoggingPage").then((mod) => ({ default: mod.LoggingPage })),
);
const DataManagementPage = lazy(() =>
  import("./pages/DataManagementPage").then((mod) => ({
    default: mod.DataManagementPage,
  })),
);
const OptimizationsPage = lazy(() =>
  import("./pages/OptimizationsPage").then((mod) => ({ default: mod.OptimizationsPage })),
);
const OptimizationResultsPage = lazy(() =>
  import("./pages/OptimizationResultsPage").then((mod) => ({
    default: mod.OptimizationResultsPage,
  })),
);
const LiveHubPage = lazy(() =>
  import("./pages/LiveHub").then((mod) => ({ default: mod.LiveHubPage })),
);
const ServicesPage = lazy(() =>
  import("./pages/Services").then((mod) => ({ default: mod.ServicesPage })),
);
const LiveDetailPage = lazy(() =>
  import("./pages/LiveDetail").then((mod) => ({ default: mod.LiveDetailPage })),
);
const LiveViewerPage = lazy(() =>
  import("./pages/LiveViewer").then((mod) => ({ default: mod.LiveViewerPage })),
);
const NewBacktestPage = lazy(() =>
  import("./pages/NewBacktestPage").then((mod) => ({ default: mod.NewBacktestPage })),
);
const NewOptimizationPage = lazy(() =>
  import("./pages/NewOptimizationPage").then((mod) => ({ default: mod.NewOptimizationPage })),
);
const NewDeploymentPage = lazy(() =>
  import("./pages/NewDeploymentPage").then((mod) => ({ default: mod.NewDeploymentPage })),
);
const TaskHubPage = lazy(() =>
  import("./pages/TaskHub").then((mod) => ({ default: mod.TaskHubPage })),
);

export default function App() {
  const location = useLocation();

  return (
    <div className="flex min-h-screen w-full bg-background">
      <Sidebar />
      <main className="min-w-0 flex-1 overflow-auto">
        <ErrorBoundary key={location.pathname} label="Page">
          <Suspense fallback={<LoadingSpinner />}>
            <Routes>
              <Route path="/" element={<Navigate to="/strategies" replace />} />
              <Route path="/data" element={<DataManagementPage />} />
              <Route path="/backtests" element={<BacktestsPage />} />
              <Route path="/backtests/new" element={<NewBacktestPage />} />
              <Route path="/backtests/compare" element={<ComparePage />} />
              <Route path="/backtests/:id" element={<BacktestDetailPage />} />
              <Route path="/backtests/:id/trade/:nr" element={<TradeChartPage />} />
              <Route path="/matrix-grid" element={<MatrixGridPage />} />
              <Route path="/optimizations" element={<OptimizationsPage />} />
              <Route path="/optimizations/new" element={<NewOptimizationPage />} />
              <Route path="/optimizations/:id" element={<OptimizationResultsPage />} />
              <Route path="/live" element={<LiveHubPage />} />
              <Route path="/services" element={<ServicesPage />} />
              <Route path="/live/new" element={<NewDeploymentPage />} />
              <Route path="/live/:accountId" element={<LiveDetailPage />} />
              <Route path="/live/:accountId/viewer" element={<LiveViewerPage />} />
              <Route path="/strategies" element={<StrategiesPage />} />
              <Route path="/strategies/:name" element={<StrategyDetailPage />} />
              <Route path="/portfolios" element={<PortfoliosPage />} />
              <Route path="/portfolios/:id" element={<PortfolioDetailPage />} />
              <Route path="/tasks" element={<TaskHubPage />} />
              <Route path="/logging" element={<LoggingPage />} />
              {/* "/logs" is the backend API prefix, not a page; redirect the
                  obvious guess to the canonical logging route (#489). The old
                  AI Lab route goes home: the lab left the UI. */}
              <Route path="/logs" element={<Navigate to="/logging" replace />} />
              <Route path="/lab" element={<Navigate to="/strategies" replace />} />
              <Route path="*" element={<NotFound />} />
            </Routes>
          </Suspense>
        </ErrorBoundary>
      </main>
    </div>
  );
}

function NotFound() {
  return (
    <div className="p-10 text-sm text-muted-foreground">
      Page not found. Pick a section in the sidebar.
    </div>
  );
}

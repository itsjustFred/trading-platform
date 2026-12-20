import { Link } from "react-router-dom";
import {
  ArrowLeft,
  LineChart,
  PencilLine,
  RotateCcw,
  Target,
  Trash2,
} from "lucide-react";

import type { BacktestInfo } from "../../api/types";
import { Button, ButtonLink, PageHeader } from "../../ui";

function formatDate(value: string | null | undefined): string {
  const text = typeof value === "string" ? value.trim() : "";
  return text ? text.slice(0, 10) : "—";
}

export function BacktestDetailHeader({
  info,
  hasTrades,
  deleting,
  onRename,
  onDelete,
}: Readonly<{
  info: BacktestInfo;
  hasTrades: boolean;
  deleting: boolean;
  onRename: () => void;
  onDelete: () => void;
}>) {
  const displayName =
    info.strategy_display_name || info.strategy || info.title || info.id;
  const slug = info.strategy_slug || info.strategy || "";
  const symbols = (info.symbols ?? []).filter(Boolean).join(", ") || "—";
  const timeframe = info.data_timeframe || info.timeframes?.[0] || "—";
  const start = formatDate(info.timeframe?.start);
  const end = formatDate(info.timeframe?.end);
  const customTitle =
    info.title && info.title !== displayName && info.title !== info.id
      ? info.title
      : "";
  const summary = `${symbols} · ${timeframe} · ${start} → ${end} · ${info.id}`;
  const description = customTitle ? `${customTitle} · ${summary}` : summary;

  const title = slug ? (
    <Link
      to={`/strategies/${encodeURIComponent(slug)}`}
      className="hover:text-primary hover:underline"
    >
      {displayName}
    </Link>
  ) : (
    displayName
  );

  return (
    <PageHeader
      title={title}
      description={description}
      actions={
        <>
          <ButtonLink
            to="/backtests"
            variant="outline"
            icon={<ArrowLeft className="h-3.5 w-3.5" />}
          >
            Back
          </ButtonLink>
          <Button
            variant="outline"
            icon={<PencilLine className="h-3.5 w-3.5" />}
            onClick={onRename}
          >
            Rename
          </Button>
          <ButtonLink
            to={`/backtests/new?from=${encodeURIComponent(info.id)}`}
            variant="outline"
            icon={<RotateCcw className="h-3.5 w-3.5" />}
          >
            Re-run
          </ButtonLink>
          <ButtonLink
            to={`/optimizations/new?base=${encodeURIComponent(info.id)}`}
            variant="outline"
            icon={<Target className="h-3.5 w-3.5" />}
          >
            Optimize
          </ButtonLink>
          {hasTrades ? (
            <ButtonLink
              to={`/backtests/${encodeURIComponent(info.id)}/trade/1`}
              variant="outline"
              icon={<LineChart className="h-3.5 w-3.5" />}
            >
              Trade viewer
            </ButtonLink>
          ) : null}
          <Button
            variant="danger"
            icon={<Trash2 className="h-3.5 w-3.5" />}
            onClick={onDelete}
            disabled={deleting}
          >
            {deleting ? "Deleting…" : "Delete"}
          </Button>
        </>
      }
    />
  );
}

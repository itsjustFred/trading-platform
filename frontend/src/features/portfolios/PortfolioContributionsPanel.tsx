import type { PortfolioContribution } from "../../api/types";
import { Card, CardBody, CardHeader, EmptyState, ErrorState, Select, Spinner } from "../../ui";
import { PortfolioContributionChart } from "./PortfolioContributionChart";
import {
  PortfolioContributionTable,
  type ContributionGroupBy,
  type ContributionPercentFormatter,
  type ContributionSort,
} from "./PortfolioContributionTable";

const GROUP_OPTIONS: readonly ContributionGroupBy[] = ["component", "strategy", "symbol", "timeframe"];

export function PortfolioContributionsPanel({
  groupBy,
  onGroupChange,
  loading,
  error,
  rows,
  sort,
  onSort,
  formatPercentCell,
  sharpeCell,
  winRateCell,
}: Readonly<{
  groupBy: ContributionGroupBy;
  onGroupChange: (value: ContributionGroupBy) => void;
  loading: boolean;
  error: string;
  rows: PortfolioContribution[];
  sort: ContributionSort;
  onSort: (key: keyof PortfolioContribution) => void;
  formatPercentCell: ContributionPercentFormatter;
  sharpeCell: (row: PortfolioContribution) => string;
  winRateCell: (row: PortfolioContribution) => string;
}>) {
  return (
    <Card>
      <CardHeader
        title="Contributions"
        description={`Grouped by ${groupBy}`}
        actions={
          <Select
            value={groupBy}
            onChange={(event) => onGroupChange(event.target.value as ContributionGroupBy)}
            aria-label="Group contributions by"
            className="h-7 w-auto text-xs"
          >
            {GROUP_OPTIONS.map((option) => (
              <option key={option} value={option}>
                {option[0].toUpperCase() + option.slice(1)}
              </option>
            ))}
          </Select>
        }
      />
      <CardBody>
        {loading ? (
          <Spinner label="Loading contributions…" />
        ) : error ? (
          <ErrorState title="Could not load contributions" error={error} />
        ) : rows.length === 0 ? (
          <EmptyState
            title="No contribution rows"
            description="No contributions are available for this grouping."
          />
        ) : (
          <div className="flex flex-col gap-4">
            <PortfolioContributionChart rows={rows} />
            <PortfolioContributionTable
              rows={rows}
              groupBy={groupBy}
              sort={sort}
              onSort={onSort}
              formatPercentCell={formatPercentCell}
              sharpeCell={sharpeCell}
              winRateCell={winRateCell}
            />
          </div>
        )}
      </CardBody>
    </Card>
  );
}

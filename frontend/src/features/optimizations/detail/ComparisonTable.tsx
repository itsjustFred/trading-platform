import type { StrategyParameterValue } from "../../../api/types";
import type { ComparisonRow } from "../../../lib/optimizationDetail";
import { formatOptimizationScore } from "../../../lib/optimizationList";
import { Table, Td, Th, THead, Tr } from "../../../ui";

function describeParams(params: Record<string, StrategyParameterValue>): string {
  return Object.entries(params)
    .map(([name, value]) => `${name}=${typeof value === "string" ? value : String(value)}`)
    .join(" · ");
}

/** Top runs with their in-sample, validation and test scores, best validation rank first. */
export function ComparisonTable({
  rows,
  metricKey,
  hasThreeWay,
}: Readonly<{ rows: readonly ComparisonRow[]; metricKey: string; hasThreeWay: boolean }>) {
  if (rows.length === 0) {
    return <p className="text-xs text-muted-foreground">No trial data was stored for this run.</p>;
  }
  return (
    <Table>
      <THead>
        <tr>
          <Th align="left">Trial</Th>
          <Th align="right" title="The raw objective on the train window">
            In-sample
          </Th>
          {hasThreeWay ? (
            <>
              <Th align="right">Validation</Th>
              <Th align="right">Test</Th>
            </>
          ) : null}
          <Th align="left">Parameters</Th>
        </tr>
      </THead>
      <tbody>
        {rows.map((row) => (
          <Tr key={row.trial} className={row.isWinner ? "bg-primary/10" : undefined}>
            <Td align="left" className="font-mono text-xs">
              #{row.trial}
              {row.isWinner ? <span className="ml-2 text-[10px] uppercase tracking-wider text-violet">selected</span> : null}
            </Td>
            <Td align="right" className="font-mono tabular-nums">
              {formatOptimizationScore(metricKey, row.inSample) ?? "—"}
            </Td>
            {hasThreeWay ? (
              <>
                <Td align="right" className="font-mono tabular-nums">
                  {formatOptimizationScore(metricKey, row.validation) ?? "—"}
                  {row.validationRank !== null ? (
                    <span className="ml-1.5 text-[10px] text-muted-foreground">#{row.validationRank}</span>
                  ) : null}
                </Td>
                <Td align="right" className="font-mono tabular-nums">
                  {formatOptimizationScore(metricKey, row.test) ?? "—"}
                  {row.testRank !== null ? (
                    <span className="ml-1.5 text-[10px] text-muted-foreground">#{row.testRank}</span>
                  ) : null}
                </Td>
              </>
            ) : null}
            <Td align="left" className="max-w-md truncate font-mono text-[11px] text-muted-foreground" title={describeParams(row.params)}>
              {describeParams(row.params) || "—"}
            </Td>
          </Tr>
        ))}
      </tbody>
    </Table>
  );
}

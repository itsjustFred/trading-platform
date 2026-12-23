import type { OptimizationParameterRange, StrategyParameterValue } from "../../../api/types";
import { Table, Td, Th, THead, Tr } from "../../../ui";

function describeRange(range: OptimizationParameterRange): string {
  if (range.type === "categorical") {
    return (range.choices ?? []).map((choice) => String(choice)).join(", ") || "—";
  }
  const step = range.step === undefined ? "" : ` · step ${range.step}`;
  return `${range.min ?? "—"} → ${range.max ?? "—"}${step}`;
}

function describeDefault(value: StrategyParameterValue | undefined): string {
  if (value === undefined) return "—";
  return typeof value === "string" ? `"${value}"` : String(value);
}

/** The ranges the sweep was allowed to try, next to the base run's default. */
export function ParameterRangesTable({
  ranges,
  defaults,
}: Readonly<{
  ranges: Record<string, OptimizationParameterRange>;
  defaults: Record<string, StrategyParameterValue>;
}>) {
  const names = Object.keys(ranges).sort((left, right) => left.localeCompare(right));
  if (names.length === 0) {
    return <p className="text-xs text-muted-foreground">No parameter ranges were recorded for this run.</p>;
  }
  return (
    <Table>
      <THead>
        <tr>
          <Th align="left">Parameter</Th>
          <Th align="left">Type</Th>
          <Th align="left">Tried</Th>
          <Th align="right">Base value</Th>
        </tr>
      </THead>
      <tbody>
        {names.map((name) => {
          const range = ranges[name];
          return (
            <Tr key={name}>
              <Td align="left" className="font-mono text-xs">
                {name}
              </Td>
              <Td align="left" className="text-xs text-muted-foreground">
                {range.type}
              </Td>
              <Td align="left" className="font-mono text-xs">
                {describeRange(range)}
              </Td>
              <Td align="right" className="font-mono text-xs tabular-nums text-muted-foreground">
                {describeDefault(defaults[name])}
              </Td>
            </Tr>
          );
        })}
      </tbody>
    </Table>
  );
}

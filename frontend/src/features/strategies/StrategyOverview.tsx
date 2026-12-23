import type { StrategyDetail, StrategyParameterValue } from "../../api/types";
import { Card, CardBody, CardHeader, EmptyState, Table, THead, Th, Tr, Td } from "../../ui";
import { StrategyMarkdown } from "./markdown";

function formatParameterValue(value: StrategyParameterValue): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "boolean") return value ? "true" : "false";
  if (typeof value === "number") {
    return Number.isFinite(value)
      ? value.toLocaleString("en-US", { maximumFractionDigits: 6 })
      : "—";
  }
  return String(value);
}

/** Notes, rendered documentation and the strategy's default parameters. */
export function StrategyOverview({ strategy }: { strategy: StrategyDetail }) {
  const parameters = Object.entries(strategy.parameters ?? {}).sort(([left], [right]) =>
    left.localeCompare(right),
  );

  return (
    <Card>
      <CardHeader
        title="Overview"
        description={`${strategy.engine} · ${strategy.backtest_count} backtests`}
      />
      <CardBody className="flex flex-col gap-4">
        {strategy.notes?.trim() ? (
          <section>
            <h4 className="mb-1 text-xs font-semibold uppercase tracking-widest text-muted-foreground">
              Notes
            </h4>
            <StrategyMarkdown content={strategy.notes} />
          </section>
        ) : null}

        <section>
          {strategy.documentation_markdown?.trim() ? (
            <details className="group">
              <summary className="mb-1 cursor-pointer select-none text-xs font-semibold uppercase tracking-widest text-muted-foreground hover:text-foreground">
                Documentation
                <span className="ml-2 normal-case tracking-normal group-open:hidden">(show)</span>
              </summary>
              <StrategyMarkdown content={strategy.documentation_markdown} />
            </details>
          ) : (
            <EmptyState
              title="No documentation"
              description="This strategy has no documentation markdown."
            />
          )}
        </section>

        <section>
          <h4 className="mb-1 text-xs font-semibold uppercase tracking-widest text-muted-foreground">
            Default parameters
          </h4>
          {parameters.length > 0 ? (
            <Table>
              <THead>
                <tr>
                  <Th>Parameter</Th>
                  <Th align="right">Default</Th>
                </tr>
              </THead>
              <tbody>
                {parameters.map(([key, value]) => (
                  <Tr key={key}>
                    <Td mono>{key}</Td>
                    <Td align="right" mono className="text-muted-foreground">
                      {formatParameterValue(value)}
                    </Td>
                  </Tr>
                ))}
              </tbody>
            </Table>
          ) : (
            <EmptyState
              title="No default parameters"
              description="This strategy does not declare parameters."
            />
          )}
        </section>
      </CardBody>
    </Card>
  );
}

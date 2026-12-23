import type { PortfolioComponent } from "../../api/types";
import { Card, CardBody, CardHeader, EmptyState, Table, Td, Th, THead, Tr } from "../../ui";
import { formatFixed } from "../../lib/statFormat";
import {
  componentLabel,
  correlationMatrixCell,
  correlationMatrixKeys,
  type CorrelationMatrix,
} from "../../lib/portfolioMath";

function heatClass(value: number | null): string {
  if (value === null) return "bg-muted/20 text-muted-foreground";
  if (value >= 0.7) return "bg-destructive/30 text-foreground";
  if (value >= 0.3) return "bg-warning/20 text-foreground";
  if (value <= -0.3) return "bg-success/20 text-foreground";
  return "bg-muted/30 text-foreground";
}

export function PortfolioCorrelationTab({
  matrix,
  components,
}: Readonly<{
  matrix: CorrelationMatrix | null | undefined;
  components: PortfolioComponent[];
}>) {
  const keys = correlationMatrixKeys(matrix, components);
  const labels = new Map<string, string>();
  for (const component of components) {
    const id = String(component.component_id || "").trim();
    if (id) labels.set(id, componentLabel(component));
  }
  const labelFor = (key: string) => labels.get(key) ?? key;

  return (
    <Card>
      <CardHeader
        title="Correlation matrix"
        description="Daily-return correlation between portfolio components"
      />
      <CardBody className="p-0">
        {keys.length === 0 ? (
          <EmptyState
            title="No correlation data"
            description="The portfolio payload has no correlation matrix yet."
          />
        ) : (
          <>
            <Table>
              <THead>
                <tr>
                  <Th>Component</Th>
                  {keys.map((key) => (
                    <Th key={key} align="right" title={labelFor(key)}>
                      <span className="inline-block max-w-32 truncate align-bottom">
                        {labelFor(key)}
                      </span>
                    </Th>
                  ))}
                </tr>
              </THead>
              <tbody>
                {keys.map((rowKey) => (
                  <Tr key={rowKey}>
                    <Td className="font-medium" title={labelFor(rowKey)}>
                      {labelFor(rowKey)}
                    </Td>
                    {keys.map((columnKey) => {
                      const value = correlationMatrixCell(matrix, rowKey, columnKey);
                      return (
                        <Td
                          key={columnKey}
                          align="right"
                          mono
                          title={`${labelFor(rowKey)} vs ${labelFor(columnKey)}`}
                          className={heatClass(value)}
                        >
                          {formatFixed(value, 2)}
                        </Td>
                      );
                    })}
                  </Tr>
                ))}
              </tbody>
            </Table>
            <div className="border-t border-border px-4 py-2 text-[11px] text-muted-foreground">
              Red = strongly positively correlated, amber = moderately correlated, green = negatively correlated.
            </div>
          </>
        )}
      </CardBody>
    </Card>
  );
}

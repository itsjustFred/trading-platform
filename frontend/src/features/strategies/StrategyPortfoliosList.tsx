import { Link } from "react-router-dom";

import type { PortfolioRef } from "../../api/types";
import { EmptyState, Table, THead, Th, Tr, Td } from "../../ui";

export function StrategyPortfoliosList({
  portfolios,
}: {
  portfolios: readonly PortfolioRef[];
}) {
  if (portfolios.length === 0) {
    return (
      <EmptyState
        title="No portfolios use this strategy yet"
        description="Portfolios combine this strategy with others. Create one from the Portfolios page."
      />
    );
  }

  return (
    <Table>
      <THead>
        <tr>
          <Th>Portfolio</Th>
          <Th>ID</Th>
        </tr>
      </THead>
      <tbody>
        {portfolios.map((portfolio) => (
          <Tr key={portfolio.id} className="relative">
            <Td>
              <Link
                to={`/portfolios/${encodeURIComponent(portfolio.id)}`}
                className="font-medium text-foreground after:absolute after:inset-0 after:content-[''] hover:text-primary"
              >
                {portfolio.name || portfolio.id}
              </Link>
            </Td>
            <Td mono className="text-muted-foreground">
              {portfolio.id}
            </Td>
          </Tr>
        ))}
      </tbody>
    </Table>
  );
}

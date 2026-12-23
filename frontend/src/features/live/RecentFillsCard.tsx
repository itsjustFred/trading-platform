import type { LiveTradeSlippage } from "../../api/types";
import { Card, CardHeader, EmptyState, Spinner, Table, Td, Th, THead, Tr } from "../../ui";
import { toLiveFillRows } from "../../lib/liveTradeRows";
import { formatLivePrice } from "./liveFormat";

const MAX_ROWS = 10;

/** The newest fills across all accounts, from the dashboard payload. */
export function RecentFillsCard({
  fills,
  status,
}: {
  fills: LiveTradeSlippage[] | undefined;
  status: "loading" | "ready" | "unavailable";
}) {
  // Basis points need no pip value, so the account's requirement does not matter here.
  const rows = toLiveFillRows((fills ?? []).slice(0, MAX_ROWS), true);
  return (
    <Card>
      <CardHeader title="Recent fills" description={`last ${MAX_ROWS} across accounts`} />
      {status === "loading" ? (
        <Spinner label="Loading fills…" />
      ) : status === "unavailable" ? (
        <EmptyState title="Fills unavailable" description="The dashboard could not be loaded." />
      ) : rows.length === 0 ? (
        <EmptyState title="No fills yet" />
      ) : (
        <Table>
          <THead>
            <Tr>
              <Th>Symbol</Th>
              <Th>Action</Th>
              <Th align="right">Fill price</Th>
              <Th align="right">Slippage (bps, + = worse)</Th>
              <Th align="right">Filled qty</Th>
            </Tr>
          </THead>
          <tbody>
            {rows.map((fill) => (
              <Tr key={fill.id}>
                <Td className="font-medium">{fill.symbol}</Td>
                <Td className="uppercase text-muted-foreground">{fill.side}</Td>
                <Td align="right" mono>
                  {formatLivePrice(fill.fillPrice)}
                </Td>
                <Td align="right" mono>
                  {fill.slippageBps === null ? "—" : fill.slippageBps.toFixed(1)}
                </Td>
                <Td align="right" mono>
                  {fill.size === null ? "—" : fill.size.toLocaleString("en-US")}
                </Td>
              </Tr>
            ))}
          </tbody>
        </Table>
      )}
    </Card>
  );
}

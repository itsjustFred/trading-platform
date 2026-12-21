import type { LiveTradeSlippage } from "../../api/types";
import { Card, CardHeader, EmptyState, Spinner, Table, Td, Th, THead, Tr } from "../../ui";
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
  const rows = (fills ?? []).slice(0, MAX_ROWS);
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
              <Th align="right">Slippage</Th>
              <Th align="right">Filled qty</Th>
            </Tr>
          </THead>
          <tbody>
            {rows.map((fill) => (
              <Tr key={fill.execution_id}>
                <Td className="font-medium">{fill.symbol}</Td>
                <Td className="uppercase text-muted-foreground">{fill.action}</Td>
                <Td align="right" mono>
                  {formatLivePrice(fill.actual_price)}
                </Td>
                <Td align="right" mono>
                  {fill.slippage_bps == null ? "—" : `${fill.slippage_bps.toFixed(1)} bps`}
                </Td>
                <Td align="right" mono>
                  {fill.filled_qty == null ? "—" : fill.filled_qty.toLocaleString("en-US")}
                </Td>
              </Tr>
            ))}
          </tbody>
        </Table>
      )}
    </Card>
  );
}

import { Sparkline } from "../../components/Sparkline";

/** Equity sparkline, or a muted note when the run has no preview. */
export function EquitySpark({
  preview,
  startDate,
  endDate,
  width,
  height,
}: Readonly<{
  preview: readonly number[] | undefined;
  startDate: string;
  endDate: string;
  width: number;
  height: number;
}>) {
  if (!preview || preview.length < 2) {
    return <span className="text-[11px] text-muted-foreground">no preview</span>;
  }
  return (
    <Sparkline
      data={[...preview]}
      width={width}
      height={height}
      interactive
      startDate={startDate}
      endDate={endDate}
    />
  );
}

import { FluidSparkline, Sparkline } from "../../components/Sparkline";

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
  /** Pixels, or "fill" for the width of the container. */
  width: number | "fill";
  height: number;
}>) {
  if (!preview || preview.length < 2) {
    return <span className="text-[11px] text-muted-foreground">no preview</span>;
  }
  const shared = { data: [...preview], height, interactive: true, startDate, endDate };
  return width === "fill" ? <FluidSparkline {...shared} /> : <Sparkline {...shared} width={width} />;
}

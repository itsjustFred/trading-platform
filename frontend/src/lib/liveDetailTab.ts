/** Tabs of the live account detail page, in display order. */
export const LIVE_DETAIL_TABS = ["trades", "stats", "deployments"] as const;

export type LiveDetailTab = (typeof LIVE_DETAIL_TABS)[number];

/** URL `tab` param; anything unknown or missing falls back to the trades tab. */
export function parseLiveDetailTab(raw: string | null | undefined): LiveDetailTab {
  return LIVE_DETAIL_TABS.find((tab) => tab === raw) ?? "trades";
}

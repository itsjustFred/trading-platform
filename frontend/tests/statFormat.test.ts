import assert from "node:assert/strict";
import test from "node:test";

import {
  formatRatioStat,
  formatStatCardValue,
  isUnavailableStatValue,
  sharpeTone,
  resolveStatCardColor,
} from "../src/lib/statFormat.ts";

test("currency formatting keeps sign off the scaled magnitude", () => {
  assert.equal(formatStatCardValue(1234, "currency"), "$1,234");
  assert.equal(formatStatCardValue(-1234, "currency"), "-$1,234");
  assert.equal(formatStatCardValue("1234.56", "currency"), "$1,235");
});

test("percent and number formatting round-trip through Number semantics", () => {
  assert.equal(formatStatCardValue(12.345, "percent"), "12.35%");
  assert.equal(formatStatCardValue("42", "number"), "42");
  assert.equal(formatStatCardValue("42", "none"), "42");
});

test("non-numeric labels pass through, empty values become unavailable", () => {
  assert.equal(formatStatCardValue("n/a", "currency"), "n/a");
  assert.equal(formatStatCardValue("pending", "number"), "pending");
  // An empty value used to render as "", which is indistinguishable from a
  // blank/zero tile. It now renders as the explicit unavailable marker.
  assert.equal(formatStatCardValue("", "percent"), "—");
});

test("color resolution is sign-based only for numeric currency/percent", () => {
  assert.equal(resolveStatCardColor(undefined, 5, "currency"), "#3fb950");
  assert.equal(resolveStatCardColor(undefined, -0.5, "percent"), "#f85149");
  assert.equal(resolveStatCardColor(undefined, 0, "currency"), "#c9d1d9");
  assert.equal(resolveStatCardColor(undefined, 5, "number"), "#c9d1d9");
  assert.equal(resolveStatCardColor("#ff0000", -5, "currency"), "#ff0000");
  assert.equal(resolveStatCardColor(undefined, Number.NaN, "currency"), "#c9d1d9");
  assert.equal(resolveStatCardColor(undefined, "abc", "currency"), "#c9d1d9");
});

import { stringifyUnknownValue } from "../src/lib/unknownValue.ts";

test("unknown-value stringification never yields [object Object]", () => {
  assert.equal(stringifyUnknownValue("abc"), "abc");
  assert.equal(stringifyUnknownValue(12), "12");
  assert.equal(stringifyUnknownValue(true), "true");
  assert.equal(stringifyUnknownValue(null), "");
  assert.equal(stringifyUnknownValue(undefined, "—"), "—");
  assert.equal(stringifyUnknownValue({ a: 1 }), '{"a":1}');
  assert.equal(stringifyUnknownValue([1, 2]), "[1,2]");
});

test("unavailable metrics never render as numeric zero", () => {
  // The whole point: "we could not compute this" must not look like "zero".
  for (const missing of [null, undefined, "", "   "]) {
    assert.equal(formatStatCardValue(missing, "currency"), "—");
    assert.equal(formatStatCardValue(missing, "percent"), "—");
    assert.equal(formatStatCardValue(missing, "number"), "—");
    assert.equal(formatStatCardValue(missing, "none"), "—");
  }
  assert.equal(formatStatCardValue(Number.NaN, "currency"), "—");
  assert.equal(formatStatCardValue(Number.POSITIVE_INFINITY, "percent"), "—");
  assert.equal(formatStatCardValue(Number.NEGATIVE_INFINITY, "number"), "—");
});

test("a genuine zero still renders as zero", () => {
  assert.equal(formatStatCardValue(0, "currency"), "$0");
  assert.equal(formatStatCardValue(0, "percent"), "0.00%");
  assert.equal(formatStatCardValue(0, "number"), "0");
  assert.equal(formatStatCardValue("0", "currency"), "$0");
  assert.notEqual(formatStatCardValue(0, "currency"), "—");
});

test("isUnavailableStatValue separates missing from zero and from labels", () => {
  assert.equal(isUnavailableStatValue(null), true);
  assert.equal(isUnavailableStatValue(undefined), true);
  assert.equal(isUnavailableStatValue(""), true);
  assert.equal(isUnavailableStatValue(Number.NaN), true);
  assert.equal(isUnavailableStatValue(0), false);
  assert.equal(isUnavailableStatValue("0"), false);
  assert.equal(isUnavailableStatValue("n/a"), false);
  assert.equal(isUnavailableStatValue(12.5), false);
});

test("unavailable values are never coloured as gains or losses", () => {
  for (const missing of [null, undefined, "", Number.NaN]) {
    assert.equal(resolveStatCardColor(undefined, missing, "currency"), "#c9d1d9");
    assert.equal(resolveStatCardColor(undefined, missing, "percent"), "#c9d1d9");
  }
});

test("no currency or number format can render NaN", () => {
  // StatCard used to format inline, so a deliberate label reached
  // Math.abs/toLocaleString as NaN and rendered "$NaN". It now delegates here.
  for (const label of ["n/a", "pending", "—"]) {
    for (const format of ["currency", "number", "percent"] as const) {
      const out = formatStatCardValue(label, format);
      assert.ok(!out.includes("NaN"), `${format} rendered NaN for ${label}: ${out}`);
    }
  }
});

test("a ratio that cannot be computed is absent, not zero", () => {
  // The bug this guards: PortfolioDetailPage rendered these with
  // `(stats.sharpe || 0).toFixed(3)`, so a Sharpe the backend could not compute
  // displayed as 0.000 -- indistinguishable from a measured zero.
  assert.equal(formatRatioStat(null), null);
  assert.equal(formatRatioStat(undefined), null);
  assert.equal(formatRatioStat(Number.NaN), null);
  assert.equal(formatRatioStat(Number.POSITIVE_INFINITY), null);
  assert.equal(formatRatioStat(""), null);
  // A real zero is a measurement and must survive as "0.000".
  assert.equal(formatRatioStat(0), "0.000");
  assert.equal(formatRatioStat(1.23456), "1.235");
  assert.equal(formatRatioStat("-2.5"), "-2.500");
  assert.equal(formatRatioStat("1.5", 2), "1.50");
});

test("sharpeTone returns undefined for a ratio the backend could not compute", () => {
  // The backend emits null for a statistic it could not compute. Returning a tone
  // for it attaches a judgement to a measurement that was never made: amber on a
  // null Sharpe reads as "measured, and mediocre".
  assert.equal(sharpeTone(null), undefined);
  assert.equal(sharpeTone(undefined), undefined);
  assert.equal(sharpeTone(Number.NaN), undefined);
  assert.equal(sharpeTone(""), undefined);
  // Non-finite numbers are the same case as NaN: `Infinity > 1` would otherwise
  // make an unmeasurable ratio the strongest possible tier.
  assert.equal(sharpeTone(Number.POSITIVE_INFINITY), undefined);
  assert.equal(sharpeTone(Number.NEGATIVE_INFINITY), undefined);
  assert.equal(sharpeTone("Infinity"), undefined);
});

test("sharpeTone has three tiers, so a negative Sharpe is not amber", () => {
  // PortfolioDetailPage used to inline a two-tier version of this rule while
  // BacktestDetailPage called the helper, so the same negative Sharpe was amber on
  // one screen and red on the other. The third tier is the point.
  assert.equal(sharpeTone(2.0), "#3fb950");
  assert.equal(sharpeTone(1.0), "#d29922");
  assert.equal(sharpeTone(0.5), "#d29922");
  assert.equal(sharpeTone(0), "#f85149");
  assert.equal(sharpeTone(-1.5), "#f85149");
});

test("sharpeTone accepts the string spelling a payload may carry", () => {
  assert.equal(sharpeTone("2.0"), "#3fb950");
  assert.equal(sharpeTone("0.5"), "#d29922");
  assert.equal(sharpeTone("-0.5"), "#f85149");
  // "n/a" is not "unavailable" as far as `isUnavailableStatValue` is concerned -
  // there is a separate test pinning that contract, and it is not changed here.
  // But `Number("n/a")` is NaN and every comparison against NaN is false, so the
  // old two-step let a label the backend never computed fall into the *negative*
  // tier and paint the metric red. That is the same false judgement as the null
  // case above, one step further down, so a non-finite number gets no tone at
  // all. The isUnavailableStatValue contract is untouched: this function only
  // refuses to grade what it cannot parse.
  assert.equal(sharpeTone("n/a"), undefined);
});

// ── shared page formatters (added by the frontend shared-helpers refactor) ──

import {
  formatFixed,
  formatPercent,
  formatSignedPercent,
  formatSignedUsd,
  formatUsd,
  METRIC_TONE_COLORS,
  psrTone,
  signMetricTone,
} from "../src/lib/statFormat.ts";

test("formatUsd renders a fixed-decimal dollar amount and em-dash when unmeasured", () => {
  assert.equal(formatUsd(1234.5), "$1,234.50");
  assert.equal(formatUsd(-5), "-$5.00");
  assert.equal(formatUsd(0), "$0.00");
  assert.equal(formatUsd(7, 0), "$7");
  assert.equal(formatUsd(null), "—");
  assert.equal(formatUsd(undefined), "—");
  assert.equal(formatUsd(Number.NaN), "—");
  assert.equal(formatUsd(""), "—");
});

test("formatPercent renders a fixed-decimal percent and em-dash when unmeasured", () => {
  assert.equal(formatPercent(12.34), "12.3%");
  assert.equal(formatPercent(12.34, 2), "12.34%");
  assert.equal(formatPercent(0), "0.0%");
  assert.equal(formatPercent(null), "—");
  assert.equal(formatPercent(Number.POSITIVE_INFINITY), "—");
});

test("formatSignedPercent always shows the sign, with no sign at a genuine zero", () => {
  assert.equal(formatSignedPercent(1.5), "+1.50%");
  assert.equal(formatSignedPercent(-2), "-2.00%");
  // Zero carries no sign, matching signedUsdPrefix/formatSignedUsd - the two
  // signed helpers must not disagree about what zero looks like.
  assert.equal(formatSignedPercent(0), "0.00%");
  assert.equal(formatSignedPercent(null), "—");
  assert.equal(formatSignedPercent(Number.NaN), "—");
});

test("formatSignedUsd puts the sign before the dollar sign and em-dashes missing values", () => {
  assert.equal(formatSignedUsd(10), "+$10.00");
  assert.equal(formatSignedUsd(-1234.5), "-$1,234.50");
  // A genuine zero is a measurement: it renders $0.00, not an em-dash and
  // not +$0.00 (the pre-refactor pages disagreed on both counts).
  assert.equal(formatSignedUsd(0), "$0.00");
  assert.equal(formatSignedUsd(null), "—");
  assert.equal(formatSignedUsd(undefined), "—");
  assert.equal(formatSignedUsd(Number.NaN), "—");
});

test("formatFixed renders a fixed-decimal number or the em-dash", () => {
  assert.equal(formatFixed(1.23456), "1.235");
  assert.equal(formatFixed(-2.5, 1), "-2.5");
  assert.equal(formatFixed(null), "—");
  assert.equal(formatFixed(Number.NaN), "—");
});

test("signMetricTone is neutral for unmeasured values, never a judgement", () => {
  assert.equal(signMetricTone(5), "positive");
  assert.equal(signMetricTone(0), "positive");
  assert.equal(signMetricTone(-0.01), "negative");
  assert.equal(signMetricTone(null), "neutral");
  assert.equal(signMetricTone(undefined), "neutral");
  assert.equal(signMetricTone(Number.NaN), "neutral");
  assert.equal(METRIC_TONE_COLORS.positive, "#3fb950");
  assert.equal(METRIC_TONE_COLORS.negative, "#f85149");
  assert.equal(METRIC_TONE_COLORS.warning, "#d29922");
});

test("psrTone tiers at >=0.95 / >=0.5 and refuses unparseable input", () => {
  assert.equal(psrTone(0.96), "#3fb950");
  assert.equal(psrTone(0.95), "#3fb950");
  assert.equal(psrTone(0.5), "#d29922");
  assert.equal(psrTone(0.7), "#d29922");
  assert.equal(psrTone(0.3), "#f85149");
  // The pages that inlined this rule disagreed on the boundary (>0.95 vs
  // >=0.95); the shared rule takes the higher tier at exactly 0.95.
  assert.equal(psrTone("0.9"), "#d29922");
  assert.equal(psrTone(null), undefined);
  assert.equal(psrTone(undefined), undefined);
  assert.equal(psrTone(Number.NaN), undefined);
  assert.equal(psrTone("n/a"), undefined);
});

test("a value that rounds to zero never renders as a negative zero", () => {
  // The defect: the live viewer showed "DAILY P&L -$0 / -0.00%" for a tiny
  // negative P&L. The sign was taken before rounding.
  assert.equal(formatStatCardValue(-0.4, "currency"), "$0");
  assert.equal(formatStatCardValue(-0, "currency"), "$0");
  assert.equal(formatStatCardValue(-12.6, "currency"), "-$13");
  assert.equal(formatSignedUsd(-0.001), "$0.00");
  assert.equal(formatSignedUsd(-0), "$0.00");
  assert.equal(formatSignedPercent(-0.001), "0.00%");
  assert.equal(formatSignedPercent(-0), "0.00%");
  assert.equal(formatSignedPercent(-0.5), "-0.50%");
  assert.equal(formatUsd(-0.001), "$0.00");
});

test("a percent tile with a degenerate magnitude uses exponent notation", () => {
  assert.equal(formatStatCardValue(3.0965750661745354e23, "percent"), "3.10e+23%");
  assert.equal(formatStatCardValue(12.345, "percent"), "12.35%");
});

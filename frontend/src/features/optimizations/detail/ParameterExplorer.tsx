import { useState } from "react";

import {
  numericParameterNames,
  parameterScatter,
  type ComparisonRow,
  type ScatterSource,
} from "../../../lib/optimizationDetail";
import { EmptyState, Field, Select } from "../../../ui";
import { ParameterScatter } from "./OptimizationCharts";

const SOURCE_LABELS: ReadonlyArray<{ value: ScatterSource; label: string; threeWayOnly: boolean }> = [
  { value: "inSample", label: "In-sample (train)", threeWayOnly: false },
  { value: "validation", label: "Validation", threeWayOnly: true },
  { value: "test", label: "Test (holdout)", threeWayOnly: true },
];

/** Pick one numeric parameter and one score; each trial is a dot. */
export function ParameterExplorer({
  rows,
  metricKey,
  hasThreeWay,
}: Readonly<{ rows: readonly ComparisonRow[]; metricKey: string; hasThreeWay: boolean }>) {
  const names = numericParameterNames(rows);
  const [chosenParameter, setChosenParameter] = useState("");
  const [chosenSource, setChosenSource] = useState<ScatterSource>("inSample");

  if (names.length === 0) {
    return (
      <EmptyState
        title="No numeric parameters to plot"
        description="Only categorical or boolean parameters were swept, so there is no value axis."
      />
    );
  }

  const parameter = names.includes(chosenParameter) ? chosenParameter : names[0];
  const sources = SOURCE_LABELS.filter((item) => hasThreeWay || !item.threeWayOnly);
  const source = sources.some((item) => item.value === chosenSource) ? chosenSource : "inSample";
  const yLabel = `${metricKey} · ${SOURCE_LABELS.find((item) => item.value === source)?.label ?? source}`;

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-end gap-3">
        <Field label="Parameter">
          {(id) => (
            <Select id={id} value={parameter} onChange={(event) => setChosenParameter(event.target.value)} className="w-56">
              {names.map((name) => (
                <option key={name} value={name}>
                  {name}
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="Score">
          {(id) => (
            <Select
              id={id}
              value={source}
              onChange={(event) => {
                const next = sources.find((item) => item.value === event.target.value);
                if (next) setChosenSource(next.value);
              }}
              className="w-56"
            >
              {sources.map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </Select>
          )}
        </Field>
      </div>
      <ParameterScatter points={parameterScatter(rows, parameter, source)} parameter={parameter} yLabel={yLabel} />
    </div>
  );
}

/**
 * "1 strategy" / "2 strategies". Pass the plural explicitly for irregular
 * nouns; the default adds an "s" (the defect this guards against was
 * "2 strategys" from a bare `noun + "s"` ternary).
 */
export function countNoun(count: number, singular: string, plural = `${singular}s`): string {
  return `${count} ${count === 1 ? singular : plural}`;
}

# External sources

Adds to the steps in `SKILL.md` when the strategy has no MT5 source: a forum post, video, Discord message, paper, blog, or a verbal description (and Pine scripts until Pine parity, #543, runs in CI). There is no reference implementation to run against, so the quoted source is the only oracle, and the review in step 7 is a human reading the README against the source.

## Pin the rules from the source

- **Quote the source.** In `SOURCE.md` under conversion notes, quote (or for a video, transcribe with timestamps) every sentence a rule rests on. A rule without a quote is your invention; mark it `assumed` in the README with the reason.
- **Close every gap explicitly.** Sources leave things open: which bar's close, inclusive or exclusive thresholds, what happens on a gap, session times and time zone, what "risk 1%" is measured against, whether a re-signal while in a position adds, reverses or is ignored. For each gap write the choice and `assumed` in the README. These are the points the reviewer checks first.
- **Conflicts.** Where the source contradicts itself (the text says 0.5, the screenshot shows 0.12), code beats prose, numbers on screen beat narration, and the later post beats the earlier one. Record the conflict and the choice.
- **Reported results.** If the source reports results (win rate, trade count, an equity curve, a paper's table), put them in `reference/` with their period and instrument. They are a sanity check, not a target: a large mismatch means re-reading the source, not tuning the port.

## Tests and review

Tests come from the README, one per quoted rule, including every `assumed` choice (so a later change of mind is a visible test change). The PR comment for the human lists the `assumed` choices and any mismatch with reported results; the reviewer accepts or corrects each. After that, add the golden (step 8).

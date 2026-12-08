# ADR 0006: Bounded dashboard chart catalog

## Status

Accepted.

## Decision

Online and offline dashboards derive charts through the same pure `chartCatalog`
calculation and render activity through the same React component. No charting or
drag-and-drop dependency is added. The catalog is bounded to 364 cells: 52 complete UTC
Sunday-to-Saturday weeks ending in the week containing the selected end date.

Days inside the selected/export window are observed and may be zero. Days outside it are
missing and use a distinct dashed cell. Tooltips and the disclosure table give exact UTC
dates, values, and units. Arrow keys move by day vertically and week horizontally. The
selector contains only attributable measurements.

Daily token charts accept additive timestamped model calls only. Conversation aggregate
and context snapshot counters remain valid for total KPIs, but are not assigned to an
invented day. Conversations, turns, and duration are attributed to their UTC start day.
Streaks are independent of the selected metric: they count observed days containing a
conversation or turn and end at the last observed day rather than trailing calendar
alignment.

Token composition uses mutually exclusive normalized counters: uncached plus cache-write
input, cached input, visible output, reasoning output, and, when non-zero, the
unattributed tokens a provider reports without splitting them, so the composition's
total equals the headline total. Counts are provider-reported
usage, never price or billing data. Rankings are deterministically sorted and bounded to
ten rows. Provider and model time-series categories are ranked globally across the
visible series, limited to five labelled buckets, and folded into one typed remainder
bucket. Each day carries the same stable bucket IDs; display labels never serve as IDs,
so legitimate labels such as `Other` or `Overall` cannot collide with UI sentinels.

### Chart forms

Each panel uses the form its data calls for, its marks drawn as inline SVG without a
charting library, animation or script-only tooltip; numbers and labels stay HTML text.
Rings, gauges, tracks and lines are SVG; the shapes placed on the shared bucket grid
(stacked columns, line points and activity cells) are CSS boxes sized by the same
grid, so they stay aligned with their HTML axis labels at every width. Every value a reader
needs is written beside its mark, and each chart has a table or text alternative:

- Headline trend and breakdown token series: stacked columns on the shared
  `ColumnAxis` and `bucketTrend` grain. The rankings stay horizontal bars.
- Overall token series: one dotted line on the same axis and grain as the headline
  trend; the peak is labelled and marked in the vermilion highlight. Past 40 buckets
  only the peak and the last point are marked. A zero bucket keeps a smaller, hollow
  dot.
- Token mix: a single ring of the mutually exclusive counters ("Input", "Cache",
  "Visible output", "Reasoning", and "Unattributed" hatched in the neutral tone when
  non-zero), with the total at its centre and a legend giving each count and its share. Shares are whole
  percentages rounded by largest remainder, so they add up to 100; a non-zero
  count is never written as 0% nor a partial one as 100%, so a share that rounds to
  0 reads "<1%" and the one that rounds to 100 beside it reads ">99%".
- Turn outcomes: a completion gauge led by "completed / total"; every other status
  keeps its written count. Segments are SVG rectangles 2px apart, a non-zero status
  keeps 1.5% of the width left after those gaps at least, and an outlined tone's stroke stays inside its
  segment. It is a technical status, not a quality measure.
- Context pressure: one 0–100% SVG track carrying the median as a fill and the p95 as
  a tick, both labelled; the panel's other measures stay as readouts. Each label
  puts its own N% point on its N% mark, so it stays inside the track at any width.
  A value above 100% is drawn at the track's end, which then carries an ink chevron
  and the accessible name says so. In forced colours the track keeps a
  system-coloured edge and the tick and chevron system-coloured marks, so they stay
  visible with a 0% median.
- Weekly compaction: a dotted line placed by elapsed UTC weeks, so a week with no
  row leaves a gap rather than a join; `n/a` also breaks the line and is never drawn
  as zero. The latest value is written first, then the peak's, then the others
  from latest to earliest, each only when it stays clear of those already written
  and its plate covers no other point (a value that would cover one on the
  narrowest plot moves to the other side of its point when that side is clear);
  the choice is made for plots of 280, 440, 640 and 960px and a container query
  writes the set for the plot's actual width, so a wide plot writes more. Labels at
  either end stay inside the plot; a value written 0.0, or a point lower than each
  measured neighbour, is written under its point, clear of the lines rising from
  it; each written value sits on a page-coloured plate, so no segment crosses its
  digits; the axis dates sit under the first and last points; the rest are in the
  table. A point and its halo
  never grow wider than their week, so a gap stays visible between close points. Weeks that are not valid dates seven days apart, or that span
  more than 520 weeks, are drawn evenly and never joined. The weekly table stays in
  a disclosure.
- Activity calendar: each active day fills its whole cell with one tone of a
  sequential primary-colour scale. The lowest level stands 3:1 or more from a zero
  day, so a low day never reads as empty, and each level is further from the page
  than the one before (`npm run check:contrast` enforces both). Adjacent tones are
  below 3:1 against each other, which no four-step single-hue scale avoids on both
  themes, but stay 1.4:1 or more apart; the legend orders the tones, each cell's
  accessible label, title and tooltip spell out its level ("level 2 of 4"), and the
  tooltip, label and daily table give the exact value. This replaced partly filled,
  outlined cells, which read as noise at calendar density.
- Technical tool failure rate: a text readout in the persistent Usage insights
  widget with completed, failed, and unknown counts in a table of fixed source
  categories. The denominator is calls with a known terminal outcome. The
  readout shows `n/a` without any known outcome and marks partial coverage as
  `measured subset`. The table and rate are available only in the detailed web
  view via the dedicated read-scoped aggregate. A model filter makes the rate
  unavailable because the aggregate measures calls by conversation.

Offline, a custom period that does not overlap the export (a lone "from" after it,
a lone "to" before it, or both bounds outside it) keeps the dates entered and reads
"outside the export (1 Aug – 30 Aug 2026)" with zero measures, no length and no
comparison, rather than snapping a bound to the export's edge; even a conversation
still open is not selected. A start after the end is named as such. A lone "from"
inside the export runs to the export's declared end, so a covered period without
activity reads as such, never as outside the export.

Token counts in the headline, readouts, chart labels, legends, rankings and explorer
cards read in three significant digits with a unit through the shared
`formatTokenCount` (950, 124k, 4.56M, 3.41B; the value is rounded once, a value
rounding to 1000 of a unit moves to the next, so 999,950 reads 1.00M, and past 999T it
reads in powers of ten, 1.00e15). The exact count is the compact text's title and the
only accessible text, read once; the detail tables keep exact values.

`npm run check:contrast` measures every mark colour against its surface at 3:1 and
every text pair at 4.5:1 in both themes.

## Consequences

No API or persistence field is added. Detailed operational labels and share-safe
pseudonyms retain their existing privacy semantics. A daily series may be unavailable
when a global total exists; the UI states this rather than displaying a false zero.
Web and offline builds use the pinned Martian Mono variable font (G1L-911, standard
width and weight axes, four subsets); the offline stylesheet
inlines its package-owned WOFF2 files and rejects unresolved asset URLs. The Python
distribution retains the official OFL file, and each standalone HTML embeds its
human-readable notice with network URL schemes neutralized.

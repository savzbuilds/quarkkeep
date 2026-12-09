---
name: diagram-design
description: Use when creating any diagram, chart, architecture image, or numeric visual for X posts, docs, or the web page. Defines the fintech visual standard (palette, typography, card style, geometry, export settings) so every visual matches the brand.
---

# Diagram and chart design standard

One visual language for every image: X posts, docs, and the web page. Clean fintech look,
numbers first, one accent color, generous whitespace.

## Palette

| Token | Hex | Use |
| --- | --- | --- |
| CANVAS | #f6f7f9 | Light page canvas behind everything |
| CARD | #0b0c0e | Rounded dark cards that hold content |
| CARD_EDGE | #1c2028 | 1 px card border |
| CARD_TEXT | #ffffff | Text and numbers inside cards |
| CARD_MUTED | #8c95a3 | Secondary text inside cards |
| CARD_BASELINE | #1f242d | Baseline bars and tracks inside cards |
| INK | #111318 | Titles on the light canvas |
| MUTED | #5e6775 | Captions and sources on the light canvas |
| BLUE | #4c6fff | The single accent: winning series, key number, main path |
| GREY | #464d5b | Losing or baseline series |
| GREY_VALUE | #b4bcc8 | Values of losing or baseline series |
| RING_TRACK | #1e222b | Progress ring tracks |

Rules: one accent per visual. Blue marks the winner or the main request path only.
Baseline and losing series stay grey. No gradients, no 3D, no shadows beyond the card edge.

## Typography

- Font family: Noto Sans, fallback DejaVu Sans.
- Titles on canvas: very large, weight 900, color INK.
- Numbers inside cards: bold, white, always with units (tok/s, ms, MiB, percent).
- Labels: weight 500 to 700, CARD_MUTED or MUTED, never below 11 pt at export size.
- Sources and captions: MUTED, small, one line, include the source id (for example
  llama.cpp scoreboard 10879).

## Geometry and export

- 16:9 canvas, 12.0 by 6.75 inches at 200 dpi, so 2400 by 1350 px.
- Cards: rounded rectangles, radius 0.28 data units, edge CARD_EDGE.
- Margins: 0.65 data units around the canvas, 0.40 between cards.
- Export PNG at 200 dpi. Filename: kebab-case with a date prefix, for example
  2026-12-09-quarkkeep-architecture.png.

## Architecture diagrams

Same card language as charts:

- Each component is a dark rounded card with a bold white name and a muted one-line role.
- The main request path (agent to policy gate to router to model) uses BLUE arrows.
- Secondary paths (audit log, dashboard, observability) use GREY arrows.
- Number the steps when sequence matters, with small blue numbered circles.
- Group related components in a labeled zone (for example setup-quarkus, setup-python, bench).
- Keep at most 9 cards per diagram; split into a second diagram if more.

## Copy rules

- No em dashes and no ampersand symbols in any label, title, or caption.
- Every number carries its unit and its source.
- One message per visual. If it needs two messages, it needs two visuals.

## Reference implementation

benchmarks/make_charts.py in the x-content-engine repo holds the working matplotlib
implementation of this standard. Match it exactly when generating charts.
## Animated visuals

For animated or looping visuals use the dynamic-diagram skill, which extends this standard with the motion grammar (step states, captions, progress bar, packet movement).

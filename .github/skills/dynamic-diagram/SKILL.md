---
name: dynamic-diagram
description: Use when creating an animated or looping diagram for X posts, docs, or the web page. Extends the diagram-design standard with motion grammar (step states, captions, progress bar, packet movement) so every animation matches the brand and stays small enough to post.
---

# Dynamic diagram standard

One motion language for every animated visual. It extends the static diagram-design skill:
same palette, same card language, same copy rules, plus the rules below for motion.

## Output format

- GIF: 1200 by 675 px, 4 to 6 second seamless loop, 12 fps (66 frames for a 5.5 s loop),
  under 5 MB so X accepts it without compression artifacts.
- MP4 companion at the same size when ffmpeg is available, for places that prefer video.
- Filename: kebab-case with a date prefix, for example
  2026-12-09-quarkkeep-guardrail-loop.gif next to a .mp4 twin.

## Motion grammar

- Component state machine: every card has three states, pending (dim, muted edge), active
  (full contrast, blue accent on the live path), and done (connected but muted). Cards light
  up in step order, never all at once.
- One numbered caption at the bottom that changes per phase, for example
  "Step 4: Policy gate denies shell.exec (grey) and writes SQLite audit row". Use 6 to 9
  phases for a 5.5 s loop.
- Progress bar along the bottom tracks the loop position, blue fill on a grey track.
- The main request path animates as a moving packet: interpolate the dot or arrow along each
  segment with a per-segment progress function, blue only.
- Denied and secondary paths stay grey. Counter chips update in place, for example
  "retry 1 / 2 (max 2)".
- Audit or log zones show rows appearing as decisions are recorded, grey text on a light card.
- The final frame must return to the initial state so the loop is seamless.

## Timing

- Dwell per step: 0.5 to 1.0 s. Captions switch on frame boundaries, never mid-transition.
- Total loop 4 to 6 s. If the story needs more time, split it into two animations.
- No easing that hides state changes: a state change must be readable within one frame.

## Tooling

- Render frames with matplotlib (Agg backend), assemble the GIF with Pillow, export the MP4
  with ffmpeg when present.
- The generator is a deterministic script in tools/ with the run command in its docstring,
  for example `uv run --with matplotlib --with pillow python3 tools/make_guardrail_animation.py`.
- No randomness, no network, no external data. Every frame is reproducible from the script.

## Copy rules

- Same as diagram-design: no em dashes, no ampersands, units and sources on every number,
  footer line with the source files and the date.
- Caption text stays under 80 characters so it fits one line at 1200 px.

## Reference implementation

tools/make_guardrail_animation.py in the quarkkeep repo holds the working implementation of
this standard: 66 frames at 12 fps, six cards, five numbered steps, retry chip, SQLite audit
zone, progress bar, and seamless loop. Match it exactly.
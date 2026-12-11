---
name: TRIAGE-GUARD
description: Emergency arrivals board for verified driver-incapacity alerts.
colors:
  board: "#16181a"
  row: "#1c1f22"
  rule: "#2c3035"
  ink: "#f2efe6"
  dim: "#a8a59c"
  faint: "#8c897f"
  signal-amber: "#f5b800"
  amber-ink: "#16181a"
  reject-red: "#e8634c"
  verified-green: "#5fb27f"
typography:
  display:
    fontFamily: "Barlow Condensed TG, Roboto Condensed, Arial Narrow, Liberation Sans Narrow, DejaVu Sans Condensed, sans-serif"
    fontSize: "46px"
    fontWeight: 700
    lineHeight: 0.95
    letterSpacing: "0.02em"
  wordmark:
    fontFamily: "Barlow Condensed TG, Roboto Condensed, Arial Narrow, sans-serif"
    fontSize: "30px"
    fontWeight: 700
    letterSpacing: "0.04em"
  display-compact:
    fontFamily: "Barlow Condensed TG, Roboto Condensed, Arial Narrow, sans-serif"
    fontSize: "36px"
    fontWeight: 700
    lineHeight: 0.95
    letterSpacing: "0.02em"
  wordmark-compact:
    fontFamily: "Barlow Condensed TG, Roboto Condensed, Arial Narrow, sans-serif"
    fontSize: "24px"
    fontWeight: 700
    letterSpacing: "0.04em"
  subtitle:
    fontFamily: "Barlow Condensed TG, Roboto Condensed, Arial Narrow, sans-serif"
    fontSize: "18px"
    fontWeight: 400
    letterSpacing: "0.06em"
  label-compact:
    fontFamily: "Barlow Condensed TG, Roboto Condensed, Arial Narrow, sans-serif"
    fontSize: "12px"
    fontWeight: 400
    letterSpacing: "0.14em"
  headline:
    fontFamily: "Barlow Condensed TG, Roboto Condensed, Arial Narrow, sans-serif"
    fontSize: "26px"
    fontWeight: 700
    letterSpacing: "0.03em"
  title:
    fontFamily: "Barlow Condensed TG, Roboto Condensed, Arial Narrow, sans-serif"
    fontSize: "21px"
    fontWeight: 700
    lineHeight: 1.15
    letterSpacing: "0.03em"
    fontFeature: "\"tnum\", \"lnum\""
  body:
    fontFamily: "Barlow Condensed TG, Roboto Condensed, Arial Narrow, sans-serif"
    fontSize: "14px"
    fontWeight: 400
    letterSpacing: "0.08em"
  label:
    fontFamily: "Barlow Condensed TG, Roboto Condensed, Arial Narrow, sans-serif"
    fontSize: "13px"
    fontWeight: 400
    letterSpacing: "0.14em"
  mono:
    fontFamily: "DejaVu Sans Mono, Liberation Mono, ui-monospace, monospace"
    fontSize: "15px"
    fontWeight: 700
    letterSpacing: "0em"
rounded:
  none: "0px"
spacing:
  gutter: "32px"
  cell-x: "18px"
  row-y: "14px"
  row-x: "12px"
  label-gap: "4px"
components:
  board-row:
    backgroundColor: "{colors.row}"
    textColor: "{colors.ink}"
    typography: "{typography.title}"
    rounded: "{rounded.none}"
    padding: "14px 12px"
  board-row-old:
    backgroundColor: "{colors.row}"
    textColor: "{colors.dim}"
    typography: "{typography.title}"
    rounded: "{rounded.none}"
    padding: "14px 12px"
  board-row-plate:
    backgroundColor: "{colors.signal-amber}"
    textColor: "{colors.amber-ink}"
    typography: "{typography.title}"
    rounded: "{rounded.none}"
    padding: "14px 12px"
  board-header:
    backgroundColor: "{colors.board}"
    textColor: "{colors.dim}"
    typography: "{typography.label}"
    padding: "14px 12px 10px"
  health-cell:
    backgroundColor: "{colors.board}"
    textColor: "{colors.ink}"
    typography: "{typography.headline}"
    rounded: "{rounded.none}"
    padding: "0 18px"
  status-dot:
    backgroundColor: "{colors.faint}"
    rounded: "{rounded.none}"
    size: "12px"
  status-dot-ok:
    backgroundColor: "{colors.verified-green}"
    size: "12px"
  status-dot-bad:
    backgroundColor: "{colors.reject-red}"
    size: "12px"
---

# Design System: TRIAGE-GUARD

## Overview

**Creative North Star: "The Departure Board"**

Incidents arrive the way trains do on a station board in a big hall: one row per incident, fixed columns, condensed off-white capitals on matte charcoal, readable from across the room. The newest incident is the one lit plate on the board; everything older is printed in grey below it. The console is calm by default and loud for exactly one row at a time.

The system is flat and typographic. There are no surfaces, cards, shadows, gradients of light, glows or rounded corners: structure comes from thin rule lines, a single heavy rule under the top strip, column alignment, and tabular numerals. Colour is rationed by meaning: amber means "new, look here", red means "rejected or failed", green means "verified or acknowledged", and none of them ever carries state alone; a word, a square dot or a hatch band always says it too.

Motion is mechanical, never smooth: a new row flips into place character by character in stepped frames, like split-flap letters, then holds still.

**Key Characteristics:**
- Matte charcoal board, off-white condensed caps, tabular lining numerals throughout.
- One amber plate at most, and only while the newest incident is fresh (90 s).
- Square corners everywhere; thin 1px rules between rows and cells; one 2px ink rule closes the top strip.
- State is a word plus a square dot or a hatch, never colour alone.
- Stepped per-character flip as the only signature motion, off under reduced motion.

## Colors

A near-black neutral board with warm off-white ink and three rationed signal colours, each bound to one meaning.

### Primary
- **Signal Amber** (signal-amber): the reversed plate behind the newest incident while it is fresh, plus focus outline and text selection. Text on it is **Amber Ink** (amber-ink, the board colour, 9.95:1).

### Secondary
- **Reject Red** (reject-red): rejected or failed only: the Rejected count and its hatch band, "Down" / "Unreachable" link states, "Not verified" signatures. Raised from the contract's #d8402a for contrast: 5.36:1 on the board, 4.98:1 on the row (AA for normal text on both).

### Tertiary
- **Verified Green** (verified-green): verified signature, ack sent, link live / connected. Raised from the contract's #3f8f5c: 6.92:1 on the board, 6.43:1 on the row.

### Neutral
- **Charcoal Board** (board): page and top strip ground.
- **Row Charcoal** (row): one step lighter, the ground of every incident row.
- **Rule Grey** (rule): 1px dividers between rows, health cells and the footer; scrollbar thumb.
- **Platform Ink** (ink): primary text; also the 2px rule under the top strip. 14.4:1 on the row.
- **Dim** (dim): column labels, health cell labels, subtitle, older rows' main text (6.72:1 on the row).
- **Faint** (faint): older rows' small lines, footer, idle status dot (4.73:1 on the row).

### Named Rules
**The One Plate Rule.** Amber fills a row only for the newest incident and only for 90 s after its received time. Elapsed time stands in for operator acknowledgement because the dashboard auto-acks; after the window the row returns to full ink and the board is calm.

**The Meaning-Bound Colour Rule.** Red means rejected or failed, green means verified or acknowledged, nothing else. Inside the amber plate both collapse to amber-ink; the words carry the state.

## Typography

**Display Font:** Barlow Condensed (SIL OFL 1.1, weights 400 and 700, inlined as base64 woff2 under the family name "Barlow Condensed TG"), falling back to Roboto Condensed / Arial Narrow / Liberation Sans Narrow / DejaVu Sans Condensed.
**Body Font:** the same family; the whole board is one condensed face.
**Label/Mono Font:** DejaVu Sans Mono / Liberation Mono (system, not inlined) for vehicle pseudonyms and event ids.

**Character:** Transit-signage condensed capitals: tall, narrow, bold for values and regular with wide tracking for labels. Every number is tabular and lining so times and coordinates stay column-aligned.

### Hierarchy
- **Display** (700, 46px, 0.95, uppercase): the board title "Emergency arrivals" only.
- **Wordmark** (700, 30px, 0.04em, uppercase): TRIAGE-GUARD, left of the title behind a rule.
- **Headline** (700, 26px, uppercase): health cell values (Live, Connected, counts, clock).
- **Title** (700, 21px default, 1.15, uppercase): incident row values; the size is the `--row-size` variable and steps down by tier (see Layout).
- **Body** (400, 14px, 0.08em, uppercase): the small second line under each row value (date, event id, "confirmed by 2 sources", key id, copies); subtitle under the title at 18px / 0.06em.
- **Label** (400, 13px, 0.14em, uppercase): column header row, health cell labels, footer (0.1em).
- **Mono** (700, 15px, no tracking, case preserved): vehicle ref pseudonyms; event ids in mono 13px regular.

### Named Rules
**The Two Weights Rule.** Values are 700, labels and second lines are 400. No other weights exist.

**The Caps Board Rule.** Everything on the board is uppercase except machine identifiers (vehicle refs), which keep their real case in mono.

## Layout

A full-width board, not a centred container: 32px gutters, a top strip, the incident table filling the remaining height, and a thin footer pinned to the bottom.

- **Top strip:** a three-column grid (wordmark | title | health) at least 104px tall, closed by a 2px ink rule. Health is a run of cells separated by 1px rules, each a small label over a large value.
- **Board:** a fixed-layout table with eight columns (Time 9%, Incident 15%, Driver 15%, Position 15%, Notify 13%, Vehicle ref 15%, Signed 11%, Ack 7%). Each cell is a value line over a small line. Newest first.
- **Responsive tiers** (same board, tighter):
  - **≥1367px:** rows 21px, cells 14px / 12px padding.
  - **1101-1366px:** rows 20px, cells 12px / 9px, ref 14px.
  - **900-1100px (projector tier):** rows 17px, 18px gutters, the health strip drops to its own full-width row under wordmark and title, title 36px, the Time small line hidden, the "· Ed25519" scheme moves out of the Signed header into the cell's small line.
  - **<900px:** each incident becomes a stacked block; column headers hidden, every value gets its label above it (12px, 0.14em, dim; amber-ink on the plate), rows 20px, health cells wrap.

## Elevation & Depth

Flat. No box-shadows, no glows, no blur. Depth is tonal only: the row charcoal sits one step above the board, and the amber plate is the only figure that leaves the ground. Patterned fill is limited to diagonal hatch stripes (135deg), which are signage, not lighting.

### Named Rules
**The Matte Board Rule.** Nothing lifts, glows or casts. If an element needs emphasis it gets a word, a weight, a rule or the plate.

## Shapes

Square corners everywhere (0px), including the status dots (12px squares). Lines are the form language: 1px rule-grey dividers between rows, health cells and above the footer; one 2px ink rule under the top strip. The hatch band (repeating 135deg stripes) is the only recurring pattern.

## Components

### Incident Row (signature)
The board's unit: one incident per row, eight cells, value over small line.
- **Default (newest, after the fresh window):** row charcoal, full ink.
- **Old (every row below the first):** main text dim, small lines faint; green/red state words keep their colour.
- **Plate (newest, first 90 s):** signal amber ground, amber-ink text in every cell including state words; bottom rule in amber.
- **Flip-in:** when a new incident arrives live, each cell's value flips in per character: every glyph gets its own inline cell locked to its final advance width, starts as "-", cycles through A-Z0-9 and settles left to right in stepped 40 ms frames with no easing, cells staggered 90 ms apart. Row height never changes during the flip. Disabled entirely under `prefers-reduced-motion`; rows loaded at startup do not flip.

### Signed Cell
- **Verified:** "Verified" in green, small line "Key <id>" (with "Ed25519 · " prefix in the projector tier).
- **Not verified:** "Not verified" in red over a red hatch band (rgba of reject-red at 22%, 6px stripes) filling the cell.

### Health Cell
- Small dim label over a large value; 1px rule on the right, min-width 92px.
- Link cells (Feed, Broker) show a 12px square dot plus a word: faint while checking, green for Live / Connected, red dot and red word for Reconnecting / Down / Unreachable.
- **Rejected, hot:** when the rejected count is above zero, a 10px red hatch band (5px stripes) runs across the top of the cell and the count turns red. Rejected alerts are counted here and never shown on the board.

### Board Header Row
Column labels in the label style, dim, 1px rule beneath, ellipsis on overflow.

### Empty Row
A single full-width row: "No incidents" at 24px dim, with a 15px small line explaining when alerts appear.

### Footer
Two label-style lines in faint, split left/right (stacked on narrow screens), above a 1px rule: the synthetic-data and pseudonym/signature notes.

### Focus and Selection
Focus is a 2px amber outline at 2px offset; text selection is amber with amber-ink.

## Do's and Don'ts

### Do:
- **Do** keep amber to one plate at a time, for 90 s after the newest incident's received time, then return it to full ink.
- **Do** pair every state colour with a word and a square dot or hatch: "Verified", "Sent", "Live", "Not verified" over hatch, the hatched Rejected cell.
- **Do** set every number in tabular lining figures in the condensed face.
- **Do** keep value 700 / label 400 and uppercase for all board text; keep machine identifiers in mono with their real case.
- **Do** step `--row-size` by tier (21 / 20 / 17 / 20px) rather than reflowing the board, and switch to labelled stacked blocks below 900px.
- **Do** make new-incident motion stepped and per-character with fixed glyph cells, and switch it off under reduced motion.

### Don't:
- **Don't** show state by colour alone.
- **Don't** use red for anything but rejected or failed, or green for anything but verified, acknowledged or live.
- **Don't** add shadows, glows, smooth gradients or rounded corners; the only patterned fill is the 135deg hatch.
- **Don't** put rejected or forged alerts on the board; they only raise the Rejected count.
- **Don't** ease or tween the flip; it is discrete frames or nothing.
- **Don't** darken reject red below #e8634c: anything darker drops under 4.5:1 on the row charcoal.

## Compact steps

The 900-1100px projector tier uses `display-compact` (36px title) and `wordmark-compact` (24px), and column titles drop to `label-compact` (12px), as do the stacked labels below 900px. `subtitle` (18px, regular) is the line under the title at desktop widths.

# Claude Code Usage: icon definition (concept B, ring meter, v2)

Picked by Paweł on 2026-11-30 ("B."), first shipped in v1.5.6. It replaces the coral tile with a white Claude-style starburst, which Visual Studio Marketplace support flagged on 2026-11-25 as "closely similar to another extension" (impersonation concern; reminder on 2026-11-30).

## Files

| File | Role |
|---|---|
| `icon-tile.svg` | Source of the Marketplace tile. Not shipped in the `.vsix`. |
| `icon.png` | Tile rendered at 256 px: the `icon` in `package.json` (Marketplace, Extensions view). |
| `icon_large.png` | Tile rendered at 1254 px, for listings and references. Not shipped in the `.vsix`. |
| `icon.svg` | The monochrome glyph: the activity-bar icon (`viewsContainers`) and the CSS-mask mark in the dashboard header and sidebar. |

To re-render the PNGs, open `icon-tile.svg` in headless Chrome at 256×256 and 1254×1254 (for example, an `<img>` sized to the window with `--screenshot --window-size=N,N`). Check the result in Chrome: the drop shadow is an SVG filter, and some renderers drop it.

## The idea

A usage ring, 70% full, around a small rising bar chart: "your usage, measured". There is no starburst, spark, asterisk, radiating spokes, letter or Anthropic mark anywhere. Its silhouette at 16 px is a ring with bars, unlike any starburst.

## Colour

| Part | Value | Why |
|---|---|---|
| Tile background | vertical gradient #E3876A (top) → #D97757 (middle) → #C9684A (bottom) | #D97757 is Claude coral ("I would use Claude coral, just not their logo"). It sits in the middle so the tile reads as coral, not salmon; v1 ran lighter at the top and read as #E7977C. |
| Highlight | radial at (28%, 18%), radius 85%, white 14% → 0 at 60% | Depth ("Maybe high fidelity?") without washing out the coral |
| Ring fill, bars | white → #FBEDE6, top to bottom | A lit face |
| Ring track | white at 32% | The unused 30% |
| Shadow | drop shadow, dy 6, blur 7, #6E2A14 at 30% | Lifts the meter off the tile |

## Geometry

Tile (viewBox 0 0 256 256, full bleed):
- Ring: centre (128, 128), radius 70, stroke 28, round caps. It runs 270° clockwise, from 135° (lower left) to 45° (lower right), with the gap at the bottom.
- The fill covers 189° of that, from 135° to 324°. The track is the full 270° underneath it.
- Bars: three, x = 101 / 121 / 141, width 14, corner 5, heights 24 / 38 / 52, on a baseline at y = 152.

Glyph (viewBox 0 0 24 24, one colour, transparent):
- Ring: centre (12, 12.5), radius 8.3, stroke 2.6, round caps.
- Fill arc from 135° to 324°, then a gap, then the track from 354° to 45°.
- Bars: width 2.1, corner 0.8, heights 3.4 / 5.4 / 7.4 on a baseline at y = 16. Nothing is thinner than 2.1 units.
- VS Code uses it as a mask (activity bar 24 px, dashboard header about 20 px) and recolours it to the theme, so it can't be coral there. The SVG uses #FFFFFF; swap in `currentColor` where the host needs it.

## Sizes checked (real Chrome, 2026-11-30)

- Tile: 256, 128 and 40 px.
- Glyph: 24 and 16 px, on VS Code dark (#181818) and light (#F8F8F8) activity bars, active and idle.

## Keep it this way

- Never add a starburst, spark, asterisk or spoke shape, or any Anthropic mark, even as a small detail. That was the whole reason for the change.
- Keep #D97757 at the centre of the gradient. A lighter top half reads salmon, and a darker substitute reads as the wrong colour.
- No text or letters in the icon. Keep it self-contained SVG with no external fonts or images.

Master copies, with a preview sheet, are in the maintainer's private Editor repo under `infographics/210-claude-usage-icon/`.

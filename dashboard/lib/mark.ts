/**
 * The kintsugi mark: a bowl seen from above, drawn as a ring of pixels on a
 * 16×16 grid, split by one jagged seam of gold. One source for the header,
 * the favicon (`app/icon.svg/route.ts`) and anything else that shows it.
 */

const SIZE = 16;
const C = (SIZE - 1) / 2;

/** The seam's column on each row, top to bottom: a crack that wanders. */
const SEAM = [9, 9, 8, 8, 9, 10, 10, 9, 8, 7, 7, 8, 8, 7, 6, 6];

export type Cell = { x: number; y: number; gold: boolean };

export const MARK_CELLS: Cell[] = (() => {
  const out: Cell[] = [];
  for (let y = 0; y < SIZE; y++) {
    for (let x = 0; x < SIZE; x++) {
      const d = Math.hypot(x - C, y - C);
      if (d < 4.6 || d > 7.6) continue;
      out.push({ x, y, gold: x === SEAM[y] || x === SEAM[y] + 1 });
    }
  }
  return out;
})();

export const BONE = "#ece6da";
export const GOLD = "#e2b04a";

/** The mark as a standalone SVG document, for the favicon and the README. */
export function markSvg(bg: string | null = null): string {
  const rects = MARK_CELLS.map(
    (c) => `<rect x="${c.x}" y="${c.y}" width="1" height="1" fill="${c.gold ? GOLD : BONE}"/>`,
  ).join("");
  const back = bg ? `<rect width="${SIZE}" height="${SIZE}" rx="3" fill="${bg}"/>` : "";
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${SIZE} ${SIZE}" shape-rendering="crispEdges">${back}${rects}</svg>`;
}

import { BONE, GOLD, MARK_CELLS } from "@/lib/mark";

/** The kintsugi mark, a pixel ring with a gold seam. */
export function Mark({ size = 24, className = "" }: { size?: number; className?: string }) {
  return (
    <svg viewBox="0 0 16 16" width={size} height={size} shapeRendering="crispEdges" aria-hidden className={className}>
      {MARK_CELLS.map((c) => (
        <rect key={`${c.x}-${c.y}`} x={c.x} y={c.y} width={1} height={1} fill={c.gold ? GOLD : BONE} />
      ))}
    </svg>
  );
}

/** The mark beside the name, set in the pixel face. */
export function Wordmark() {
  return (
    <span className="inline-flex items-center gap-2.5">
      <Mark size={22} />
      <span className="font-pixel text-[19px] leading-none tracking-[-0.01em] text-fg">kintsugi</span>
    </span>
  );
}

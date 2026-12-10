import Image from "next/image";

/**
 * The opening band: the engraving of a bowl being mended in gold, full width,
 * with the headline in the dark third on its left. Shared by the dashboard's
 * home and the public demo's, so the two open the same way.
 */
export function Hero({
  eyebrow,
  children,
  actions,
}: {
  eyebrow?: React.ReactNode;
  children: React.ReactNode;
  actions?: React.ReactNode;
}) {
  return (
    <section className="relative -mt-10 ml-[calc(50%-50vw)] w-screen overflow-hidden border-b border-line">
      <Image
        src="/brand/hero.png"
        alt="An engraved porcelain bowl, its cracks being mended with gold; the unmended ones still glow red."
        fill
        priority
        sizes="100vw"
        className="object-cover object-[60%_center] sm:object-[88%_center]"
      />
      <div aria-hidden className="absolute inset-0 bg-gradient-to-r from-bg from-15% via-bg/80 via-40% to-transparent to-75%" />
      <div aria-hidden className="absolute inset-x-0 bottom-0 h-40 bg-gradient-to-t from-bg to-transparent" />
      <div className="relative mx-auto flex min-h-[min(74vh,640px)] max-w-6xl flex-col justify-center px-4 py-20">
        {eyebrow && <p className="label flex items-center gap-2 text-[12px] text-muted">{eyebrow}</p>}
        <h1 className="mt-5 max-w-[11ch] font-display text-[54px] leading-[0.95] text-balance sm:text-[76px]">
          Every red build, <span className="font-pixel text-[0.8em] text-gold">mended</span> in gold.
        </h1>
        <div className="mt-6 max-w-[46ch] text-[16px] leading-relaxed text-muted">{children}</div>
        {actions && <div className="mt-8 flex flex-wrap items-center gap-3">{actions}</div>}
      </div>
    </section>
  );
}

import { useState, type SyntheticEvent } from "react";

export type CoverShape = "landscape" | "wide" | "square" | "portrait";

/**
 * Classify a cover by its natural aspect ratio (idea from JavdbEmbySkin / JavDB):
 * - wide (>= 1.6, ~16:9) fills the landscape card;
 * - landscape (JAV back+front spread, ~1.42–1.6) shown whole, blurred backdrop fills slack;
 * - square (VR / FC2, 0.85–1.42) and portrait (DMM `ps` front) shown whole, centred on a blurred copy.
 */
export function classifyCover(width: number, height: number): CoverShape {
  if (!width || !height) return "landscape";
  const r = width / height;
  if (r >= 1.6) return "wide";
  if (r >= 1.42) return "landscape";
  if (r >= 0.85) return "square";
  return "portrait";
}

type Props = {
  src: string;
  className?: string;
  /** Portrait slot: show only the right half (front art) of a landscape JAV spread. */
  frontCrop?: boolean;
  loading?: "lazy" | "eager";
};

/** Whole-image cover: one network fetch; blurred backdrop uses CSS background (HTTP cache). */
export function CoverImage({ src, className, frontCrop, loading = "lazy" }: Props) {
  return (
    <CoverImageContent key={src} src={src} className={className} frontCrop={frontCrop} loading={loading} />
  );
}

function CoverImageContent({ src, className, frontCrop, loading = "lazy" }: Props) {
  const [shape, setShape] = useState<CoverShape | null>(null);
  const [broken, setBroken] = useState(false);
  const onLoad = (event: SyntheticEvent<HTMLImageElement>) => {
    const img = event.currentTarget;
    setShape(classifyCover(img.naturalWidth, img.naturalHeight));
  };
  const crop = frontCrop && (shape === "landscape" || shape === "wide");
  const showBg = shape != null && shape !== "wide" && !crop;
  return (
    <div
      className={["cover-frame", className].filter(Boolean).join(" ")}
      data-shape={shape ?? "pending"}
      data-crop={crop ? "front" : undefined}
    >
      {!src || broken ? (
        <div className="poster-fallback" aria-hidden />
      ) : (
        <>
          <div
            className="cover-bg"
            aria-hidden
            style={showBg ? { backgroundImage: `url("${src}")` } : undefined}
          />
          <img
            className="cover-main"
            src={src}
            alt=""
            loading={loading}
            decoding="async"
            onLoad={onLoad}
            onError={() => setBroken(true)}
          />
        </>
      )}
    </div>
  );
}

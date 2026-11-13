// frontend/src/config/sceneAssets.ts

export type HologramBlendMode = 'screen' | 'plus-lighter';

export interface SceneAssetConfig {
  /** Part 1 hero static plate image. */
  readonly part1Poster: string;
  /** Part 1 extracted electricity and underwater FX video (screen-blended over part1Poster). */
  readonly part1Video: string;
  /** Part 2 static architectural base image. */
  readonly part2BaseImage: string;
  /** Part 2 background motion video. */
  readonly part2BgVideo: string;
  /** Part 2 hologram subject video. */
  readonly part2HologramVideo: string;
  /** Playback start offset in seconds. Pre-trimmed clips use 0; untrimmed clips seek to 101. */
  readonly hologramStartSec: number;
  /** Original 01:41 source cut point preserved for provenance. */
  readonly hologramSourceOrigin: '01:41';
  /** Original 101-second source offset preserved for provenance. */
  readonly hologramSourceOriginSec: 101;
}

export interface HologramCalibration {
  left: number;
  top: number;
  width: number;
  height: number;
  scale: number;
  opacity: number;
  feather: number;
  blendMode: HologramBlendMode;
}

export const DEFAULT_SCENE_ASSET_CONFIG: Readonly<SceneAssetConfig> = {
  part1Poster: '/static/media/part1-hero.jpg',
  part1Video: '/static/media/part1-fx.mp4',
  part2BaseImage: '/static/media/part2-base.jpg',
  part2BgVideo: '/static/media/part2-bg.mp4',
  part2HologramVideo: '/static/media/part2-hologram.mp4',
  // Clip starts at pre-trimmed frame zero corresponding to source timestamp 01:41.
  hologramStartSec: 0,
  hologramSourceOrigin: '01:41',
  hologramSourceOriginSec: 101,
};

export const DEFAULT_HOLOGRAM_CALIBRATION: Readonly<HologramCalibration> = {
  left: 40.8,
  top: 12.0,
  width: 24.8,
  height: 58.0,
  scale: 1.0,
  opacity: 1.0,
  feather: 96.0,
  blendMode: 'screen',
};

/** Enforce same-origin URLs so CSP media-src 'self' permits all media loads. */
function sanitizeSelfOriginUrl(raw: string | undefined, fallback: string): string {
  if (!raw) return fallback;
  const trimmed = raw.trim();
  if (!trimmed.startsWith('/') || trimmed.startsWith('//')) {
    return fallback;
  }
  return trimmed;
}

/** Read versioned static_url() paths from .scene-composition-frame dataset attributes. */
export function resolveSceneAssetConfig(frameEl: HTMLElement | null): SceneAssetConfig {
  const ds = frameEl?.dataset;
  const parsedStart = ds?.hologramStartSec !== undefined ? Number(ds.hologramStartSec) : NaN;
  const hologramStartSec =
    Number.isFinite(parsedStart) && parsedStart >= 0
      ? parsedStart
      : DEFAULT_SCENE_ASSET_CONFIG.hologramStartSec;

  return {
    part1Poster: sanitizeSelfOriginUrl(ds?.part1Poster, DEFAULT_SCENE_ASSET_CONFIG.part1Poster),
    part1Video: sanitizeSelfOriginUrl(ds?.part1Video, DEFAULT_SCENE_ASSET_CONFIG.part1Video),
    part2BaseImage: sanitizeSelfOriginUrl(ds?.part2BaseImage, DEFAULT_SCENE_ASSET_CONFIG.part2BaseImage),
    part2BgVideo: sanitizeSelfOriginUrl(ds?.part2BgVideo, DEFAULT_SCENE_ASSET_CONFIG.part2BgVideo),
    part2HologramVideo: sanitizeSelfOriginUrl(
      ds?.part2HologramVideo,
      DEFAULT_SCENE_ASSET_CONFIG.part2HologramVideo
    ),
    hologramStartSec,
    hologramSourceOrigin: '01:41',
    hologramSourceOriginSec: 101,
  };
}

/** Write hologram CSS custom properties onto .scene-composition-frame. */
export function applyHologramCalibrationCssVars(
  frameEl: HTMLElement,
  cal: Readonly<HologramCalibration>
): void {
  frameEl.style.setProperty('--holo-left', `${cal.left.toFixed(1)}%`);
  frameEl.style.setProperty('--holo-top', `${cal.top.toFixed(1)}%`);
  frameEl.style.setProperty('--holo-width', `${cal.width.toFixed(1)}%`);
  frameEl.style.setProperty('--holo-height', `${cal.height.toFixed(1)}%`);
  frameEl.style.setProperty('--holo-scale', cal.scale.toFixed(3));
  frameEl.style.setProperty('--holo-opacity', cal.opacity.toFixed(3));
  frameEl.style.setProperty('--holo-feather', `${cal.feather.toFixed(1)}%`);
  frameEl.style.setProperty('--holo-blend', cal.blendMode);
}

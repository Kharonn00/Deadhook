// frontend/src/renderers/CanvasCompositeRenderer.ts

export type FallbackTriggerReason =
  | 'none'
  | 'reduced-motion'
  | 'save-data'
  | 'low-hardware'
  | 'safari-flag'
  | 'autoplay-blocked'
  | 'raf-drift'
  | 'decoder-stall';

export interface SceneFrameGeometry {
  readonly baseW: number;
  readonly baseH: number;
  readonly frameX: number;
  readonly frameY: number;
  readonly frameW: number;
  readonly frameH: number;
  readonly holoX: number;
  readonly holoY: number;
  readonly holoW: number;
  readonly holoH: number;
  readonly zoom: number;
  readonly isPortrait: boolean;
}

export interface NormalizedRect {
  readonly left: number;
  readonly top: number;
  readonly width: number;
  readonly height: number;
}

export interface ApertureSpec {
  readonly centerX: number;
  readonly centerY: number;
  readonly radiusX: number;
  readonly radiusY: number;
  readonly featherStart: number;
}

interface NavigatorConnectionLike {
  readonly saveData?: boolean;
  readonly effectiveType?: string;
}

interface ExtendedNavigator extends Navigator {
  readonly connection?: NavigatorConnectionLike;
  readonly deviceMemory?: number;
}

export const FRAME_ASPECT = 16 / 9;
export const HOLO_BOUNDS_DEFAULT: NormalizedRect = {
  left: 0.408,
  top: 0.12,
  width: 0.248,
  height: 0.58,
};
export const HOLO_FOCAL_POINT = { x: 0.532, y: 0.41 } as const;
const TARGET_HOLO_FILL = 0.88;
const MIN_PORTRAIT_ZOOM = 1.0;
const MAX_PORTRAIT_ZOOM = 1.25;

/** Detect constrained mobile, low-RAM, or data-saver runtime conditions. */
export function detectInitialFallbackTrigger(): FallbackTriggerReason {
  if (typeof window === 'undefined' || typeof navigator === 'undefined') return 'none';

  if (
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches
  ) {
    return 'reduced-motion';
  }

  const nav = navigator as ExtendedNavigator;
  const conn = nav.connection;
  if (conn?.saveData || conn?.effectiveType === '2g' || conn?.effectiveType === 'slow-2g') {
    return 'save-data';
  }

  const ua = nav.userAgent || '';
  const isMobileUa = /iP(hone|ad|od)|Android/i.test(ua);
  const lowCores = isMobileUa && typeof nav.hardwareConcurrency === 'number' && nav.hardwareConcurrency <= 4;
  const lowMem = typeof nav.deviceMemory === 'number' && nav.deviceMemory <= 2;
  if (lowCores || lowMem) {
    return 'low-hardware';
  }

  const isIos = /iP(ad|hone|od)/.test(ua) || (ua.includes('Mac') && nav.maxTouchPoints > 1);
  if (isIos && /Safari/.test(ua) && !/CriOS|FxiOS/.test(ua)) {
    return 'safari-flag';
  }

  return 'none';
}

/**
 * Resolve part1Video readiness without hanging on iOS-blocked canplaythrough events.
 */
export function awaitHeroFrameReady(
  heroVideo: HTMLVideoElement,
  maxTimeoutMs = 1800
): Promise<'loadeddata' | 'timeout' | 'error'> {
  if (heroVideo.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) {
    return Promise.resolve('loadeddata');
  }

  return new Promise((resolve) => {
    let settled = false;
    const finish = (status: 'loadeddata' | 'timeout' | 'error') => {
      if (settled) return;
      settled = true;
      window.clearTimeout(timerId);
      heroVideo.removeEventListener('loadeddata', onLoaded);
      heroVideo.removeEventListener('error', onError);
      resolve(status);
    };

    const onLoaded = () => finish('loadeddata');
    const onError = () => finish('error');
    const timerId = window.setTimeout(() => finish('timeout'), maxTimeoutMs);

    heroVideo.addEventListener('loadeddata', onLoaded, { once: true });
    heroVideo.addEventListener('error', onError, { once: true });
  });
}

/**
 * Compute portrait focal-point geometry shared between CSS DOM planes and canvas.
 */
export function computeSceneFrameGeometry(
  viewportW: number,
  viewportH: number,
  holoBounds: NormalizedRect = HOLO_BOUNDS_DEFAULT
): SceneFrameGeometry {
  const safeW = Math.max(1, viewportW);
  const safeH = Math.max(1, viewportH);
  const aspect = safeW / safeH;
  const isPortrait = aspect < 1.0;

  const baseW = aspect < FRAME_ASPECT ? safeH * FRAME_ASPECT : safeW;
  const baseH = aspect < FRAME_ASPECT ? safeH : safeW / FRAME_ASPECT;

  const focalX = holoBounds.left + holoBounds.width * 0.5;
  const focalY = holoBounds.top + holoBounds.height * 0.5;

  const rawZoom = (TARGET_HOLO_FILL * aspect) / (holoBounds.width * FRAME_ASPECT);
  const zoom = isPortrait
    ? Math.min(MAX_PORTRAIT_ZOOM, Math.max(MIN_PORTRAIT_ZOOM, rawZoom))
    : 1.0;

  const frameW = baseW * zoom;
  const frameH = baseH * zoom;

  const frameX = isPortrait ? safeW * 0.5 - focalX * frameW : (safeW - frameW) * 0.5;
  const frameY = isPortrait ? safeH * focalY - focalY * frameH : (safeH - frameH) * 0.5;

  return {
    baseW,
    baseH,
    frameX,
    frameY,
    frameW,
    frameH,
    holoX: frameX + holoBounds.left * frameW,
    holoY: frameY + holoBounds.top * frameH,
    holoW: holoBounds.width * frameW,
    holoH: holoBounds.height * frameH,
    zoom,
    isPortrait,
  };
}

/** Draw an image or video onto destination box using object-fit cover cropping. */
export function drawMediaCover(
  ctx: CanvasRenderingContext2D,
  src: HTMLImageElement | HTMLVideoElement,
  dx: number,
  dy: number,
  dw: number,
  dh: number
): void {
  const srcW = src instanceof HTMLImageElement ? src.naturalWidth : src.videoWidth;
  const srcH = src instanceof HTMLImageElement ? src.naturalHeight : src.videoHeight;
  if (srcW <= 0 || srcH <= 0 || dw <= 0 || dh <= 0) return;

  const srcAspect = srcW / srcH;
  const dstAspect = dw / dh;
  let sx = 0;
  let sy = 0;
  let sw = srcW;
  let sh = srcH;

  if (srcAspect > dstAspect) {
    sw = srcH * dstAspect;
    sx = (srcW - sw) * 0.5;
  } else if (srcAspect < dstAspect) {
    sh = srcW / dstAspect;
    sy = (srcH - sh) * 0.5;
  }

  ctx.drawImage(src, sx, sy, sw, sh, dx, dy, dw, dh);
}

/** Draw a video or image onto destination box using object-fit contain scaling. */
export function drawMediaContain(
  ctx: CanvasRenderingContext2D,
  src: HTMLImageElement | HTMLVideoElement,
  dx: number,
  dy: number,
  dw: number,
  dh: number
): void {
  const srcW = src instanceof HTMLImageElement ? src.naturalWidth : src.videoWidth;
  const srcH = src instanceof HTMLImageElement ? src.naturalHeight : src.videoHeight;
  if (srcW <= 0 || srcH <= 0 || dw <= 0 || dh <= 0) return;

  const fitScale = Math.min(dw / srcW, dh / srcH);
  const drawW = srcW * fitScale;
  const drawH = srcH * fitScale;
  const offsetX = dx + (dw - drawW) * 0.5;
  const offsetY = dy + (dh - drawH) * 0.5;

  ctx.drawImage(src, 0, 0, srcW, srcH, offsetX, offsetY, drawW, drawH);
}

/** Punch an elliptical soft-feathered aperture into a Layer 2 mask canvas. */
export function punchEllipticalAperture(
  ctx: CanvasRenderingContext2D,
  aperture: ApertureSpec,
  frameW: number,
  frameH: number
): void {
  const cx = aperture.centerX * frameW;
  const cy = aperture.centerY * frameH;
  const rx = Math.max(1, aperture.radiusX * frameW);
  const ry = Math.max(1, aperture.radiusY * frameH);

  ctx.save();
  ctx.translate(cx, cy);
  ctx.scale(1, ry / rx);

  const grad = ctx.createRadialGradient(0, 0, 0, 0, 0, rx);
  grad.addColorStop(0, 'rgba(0, 0, 0, 1)');
  grad.addColorStop(Math.min(1, Math.max(0, aperture.featherStart)), 'rgba(0, 0, 0, 1)');
  grad.addColorStop(1, 'rgba(0, 0, 0, 0)');

  ctx.fillStyle = grad;
  ctx.beginPath();
  ctx.arc(0, 0, rx, 0, Math.PI * 2);
  ctx.fill();
  ctx.restore();
}

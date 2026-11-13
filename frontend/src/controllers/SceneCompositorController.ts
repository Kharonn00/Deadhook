// frontend/src/controllers/SceneCompositorController.ts
import {
  HOLO_BOUNDS_DEFAULT,
  computeSceneFrameGeometry,
  detectInitialFallbackTrigger,
  drawMediaContain,
  drawMediaCover,
  punchEllipticalAperture,
  type ApertureSpec,
  type FallbackTriggerReason,
  type NormalizedRect,
} from '../renderers/CanvasCompositeRenderer';

export type RenderMode = 'dom' | 'canvas';
export type BlendModeOption = 'screen' | 'plus-lighter';

export interface CompositorFrameInput {
  readonly uProgress: number;
  readonly part1Opacity: number;
  readonly part1Scale: number;
  readonly part2Opacity: number;
  readonly part2Scale: number;
  readonly holoOpacity: number;
  readonly holoGlow: number;
  readonly scrimStrength: number;
  readonly parallaxX: number;
  readonly parallaxY: number;
  readonly tiltVelocityX: number;
  readonly tiltVelocityY: number;
  readonly shutterBoost: number;
}

export interface SceneCompositorOptions {
  readonly stageSelector?: string;
  readonly frameSelector?: string;
  readonly renderMode?: RenderMode | 'auto';
  readonly blendMode?: BlendModeOption;
  readonly dollyEndScale?: number;
  readonly bgDurationSec?: number;
  readonly holoDurationSec?: number;
  readonly hologramStartSec?: number;
  readonly hologramBounds?: NormalizedRect;
  readonly cavityAperture?: ApertureSpec;
  readonly sparkApertures?: readonly ApertureSpec[];
  readonly onRenderModeChange?: (mode: RenderMode, reason: FallbackTriggerReason) => void;
}

interface VideoFrameMetadata {
  readonly mediaTime: number;
  readonly presentedFrames: number;
}

type VideoWithRVFC = HTMLVideoElement;

const DEFAULT_CAVITY_APERTURE: ApertureSpec = {
  centerX: 0.532,
  centerY: 0.41,
  radiusX: 0.114,
  radiusY: 0.268,
  featherStart: 0.68,
};

const DEFAULT_SPARK_APERTURES: readonly ApertureSpec[] = [
  { centerX: 0.31, centerY: 0.63, radiusX: 0.075, radiusY: 0.11, featherStart: 0.35 },
  { centerX: 0.73, centerY: 0.61, radiusX: 0.075, radiusY: 0.11, featherStart: 0.35 },
];

function clamp(val: number, min: number, max: number): number {
  if (!Number.isFinite(val)) return min;
  return Math.max(min, Math.min(max, val));
}

function clamp01(val: number): number {
  return clamp(val, 0, 1);
}

function smoothstep(edge0: number, edge1: number, x: number): number {
  if (edge1 === edge0) return x < edge0 ? 0 : 1;
  const t = clamp01((x - edge0) / (edge1 - edge0));
  return t * t * (3 - 2 * t);
}

function wrapLoopDelta(actualSec: number, targetSec: number, durationSec: number): number {
  let delta = targetSec - actualSec;
  const half = durationSec * 0.5;
  if (delta > half) delta -= durationSec;
  if (delta < -half) delta += durationSec;
  return delta;
}

/**
 * Synchronize background and hologram video decoders under a strict 2-decoder cap.
 */
export class DualVideoSyncController {
  private readonly part1Video: VideoWithRVFC | null;
  private readonly bgVideo: VideoWithRVFC;
  private readonly holoVideo: VideoWithRVFC;
  private readonly bgDurationSec: number;
  private readonly holoDurationSec: number;
  private readonly holoStartSec: number;
  private readonly onFallbackTrigger: (reason: FallbackTriggerReason) => void;

  private masterClockSec = 0;
  private bgMediaTimeSec = 0;
  private bgRvfcHandle: number | null = null;
  private lastBgPresentedFrames = -1;
  private stallTickCount = 0;
  private contentionTriggered = false;
  private gestureHookAttached = false;
  private readonly lastRateChangeMs = new WeakMap<HTMLVideoElement, number>();

  private activeMode: 'part1' | 'crossfade' | 'part2' = 'part1';
  private forcePaused = false;
  private holoInitialized = false;
  private disposed = false;

  public constructor(opts: {
    readonly part1Video: HTMLVideoElement | null;
    readonly bgVideo: HTMLVideoElement;
    readonly holoVideo: HTMLVideoElement;
    readonly bgDurationSec: number;
    readonly holoDurationSec: number;
    readonly holoStartSec: number;
    readonly onFallbackTrigger: (reason: FallbackTriggerReason) => void;
  }) {
    this.part1Video = opts.part1Video as VideoWithRVFC | null;
    this.bgVideo = opts.bgVideo as VideoWithRVFC;
    this.holoVideo = opts.holoVideo as VideoWithRVFC;
    this.bgDurationSec = Math.max(0.1, opts.bgDurationSec);
    this.holoDurationSec = Math.max(0.1, opts.holoDurationSec);
    this.holoStartSec = Math.max(0, opts.holoStartSec);
    this.onFallbackTrigger = opts.onFallbackTrigger;

    this.configureVideoElement(this.part1Video);
    this.configureVideoElement(this.bgVideo);
    this.configureVideoElement(this.holoVideo);
    this.registerBgFrameCallback();
  }

  private configureVideoElement(video: VideoWithRVFC | null): void {
    if (!video) return;
    video.muted = true;
    video.defaultMuted = true;
    video.playsInline = true;
    video.loop = true;
    video.disablePictureInPicture = true;
    video.disableRemotePlayback = true;
  }

  private registerBgFrameCallback(): void {
    if (this.disposed || typeof this.bgVideo.requestVideoFrameCallback !== 'function') return;
    const onFrame = (_now: DOMHighResTimeStamp, meta: VideoFrameMetadata) => {
      if (this.disposed) return;
      this.bgMediaTimeSec = meta.mediaTime;
      if (meta.presentedFrames !== this.lastBgPresentedFrames) {
        this.lastBgPresentedFrames = meta.presentedFrames;
        this.stallTickCount = 0;
      }
      this.bgRvfcHandle = this.bgVideo.requestVideoFrameCallback?.(onFrame) ?? null;
    };
    this.bgRvfcHandle = this.bgVideo.requestVideoFrameCallback(onFrame);
  }

  public getPart1Time(): number {
    if (!this.part1Video) return 0;
    return Number.isFinite(this.part1Video.currentTime) ? this.part1Video.currentTime : 0;
  }

  public getPart1Duration(): number {
    if (!this.part1Video) return 8.625;
    return Number.isFinite(this.part1Video.duration) && this.part1Video.duration > 0.2
      ? this.part1Video.duration
      : 8.625;
  }

  public getBgMediaTime(): number {
    if (typeof this.bgVideo.requestVideoFrameCallback === 'function' && this.lastBgPresentedFrames >= 0) {
      return this.bgMediaTimeSec;
    }
    return Number.isFinite(this.bgVideo.currentTime) ? this.bgVideo.currentTime : 0;
  }

  /** Enforce <= 2 active hardware decoders across Part 1, crossfade, and Part 2. */
  public setScrollGate(uProgress: number, forcePaused: boolean): void {
    this.forcePaused = forcePaused;
    this.activeMode = uProgress < 0.56 ? 'part1' : uProgress < 0.66 ? 'crossfade' : 'part2';
    this.applyDecoderBudget();
  }

  private applyDecoderBudget(): void {
    if (this.disposed) return;

    if (this.forcePaused) {
      this.part1Video?.pause();
      this.bgVideo.pause();
      this.holoVideo.pause();
      return;
    }

    if (this.activeMode === 'part1') {
      // Decoder count = 1: run only Part 1 underwater video.
      this.bgVideo.pause();
      this.holoVideo.pause();
      this.safePlay(this.part1Video);
    } else if (this.activeMode === 'crossfade') {
      // Decoder count = 2: crossfade Part 1 out while waking Layer 1 background.
      this.holoVideo.pause();
      this.safePlay(this.part1Video);
      this.safePlay(this.bgVideo);
    } else {
      // Pause Part 1 BEFORE starting Layer 3 hologram so decoders stay <= 2.
      this.part1Video?.pause();
      if (!this.holoInitialized && this.holoStartSec > 0 && this.holoVideo.readyState >= 1) {
        this.holoVideo.currentTime = this.holoStartSec;
        this.holoInitialized = true;
      }
      this.safePlay(this.bgVideo);
      this.safePlay(this.holoVideo);
    }
  }

  private safePlay(video: VideoWithRVFC | null): void {
    if (!video || !video.paused || video.error || !video.getAttribute('src')) return;
    video.muted = true;
    void video.play().catch((err: unknown) => {
      if (err instanceof DOMException && err.name === 'NotAllowedError') {
        this.triggerFallback('autoplay-blocked');
        this.attachGestureResume();
      }
    });
  }

  private attachGestureResume(): void {
    if (this.gestureHookAttached || this.disposed) return;
    this.gestureHookAttached = true;
    const resume = () => {
      this.gestureHookAttached = false;
      this.applyDecoderBudget();
    };
    window.addEventListener('pointerdown', resume, { once: true, passive: true });
    window.addEventListener('touchstart', resume, { once: true, passive: true });
  }

  private triggerFallback(reason: FallbackTriggerReason): void {
    if (this.contentionTriggered) return;
    this.contentionTriggered = true;
    this.onFallbackTrigger(reason);
  }

  public syncStep(dtSec: number): void {
    if (this.disposed || this.forcePaused || this.activeMode !== 'part2') return;

    this.masterClockSec =
      (this.masterClockSec + Math.max(0, dtSec)) % (this.bgDurationSec * this.holoDurationSec);

    const bgDur = this.getEffectiveDuration(this.bgVideo, this.bgDurationSec);
    const holoSpan = Math.max(0.5, this.holoDurationSec);

    const targetBg = this.masterClockSec % bgDur;
    const targetHolo = this.holoStartSec + (this.masterClockSec % holoSpan);
    const nowMs = performance.now();

    this.correctVideoDrift(this.bgVideo, targetBg, bgDur, nowMs);
    this.correctVideoDrift(this.holoVideo, targetHolo, holoSpan, nowMs);

    if (
      !this.bgVideo.paused &&
      this.bgVideo.readyState >= 2 &&
      typeof this.bgVideo.requestVideoFrameCallback === 'function'
    ) {
      this.stallTickCount += 1;
      if (this.stallTickCount > 45) {
        this.triggerFallback('decoder-stall');
      }
    }
  }

  private getEffectiveDuration(video: HTMLVideoElement, fallbackSec: number): number {
    return Number.isFinite(video.duration) && video.duration > 0.2 ? video.duration : fallbackSec;
  }

  private correctVideoDrift(
    video: HTMLVideoElement,
    targetSec: number,
    cycleSec: number,
    nowMs: number
  ): void {
    if (video.readyState < 2 || video.paused) return;

    const drift = wrapLoopDelta(video.currentTime, targetSec, cycleSec);
    const absDrift = Math.abs(drift);

    if (absDrift > 0.65) {
      if (typeof video.fastSeek === 'function') {
        video.fastSeek(targetSec);
      } else {
        video.currentTime = targetSec;
      }
      if (video.playbackRate !== 1.0) {
        video.playbackRate = 1.0;
        this.lastRateChangeMs.set(video, nowMs);
      }
      return;
    }

    const desiredRate = absDrift > 0.09 ? (drift > 0 ? 1.04 : 0.96) : 1.0;
    if (video.playbackRate !== desiredRate) {
      const lastChange = this.lastRateChangeMs.get(video) ?? -Infinity;
      if (nowMs - lastChange >= 500) {
        video.playbackRate = desiredRate;
        this.lastRateChangeMs.set(video, nowMs);
      }
    }
  }

  public dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    if (this.bgRvfcHandle !== null && typeof this.bgVideo.cancelVideoFrameCallback === 'function') {
      this.bgVideo.cancelVideoFrameCallback(this.bgRvfcHandle);
      this.bgRvfcHandle = null;
    }
    this.part1Video?.pause();
    this.bgVideo.pause();
    this.holoVideo.pause();
  }
}

/**
 * Orchestrate aspect-locked multi-plane DOM layers, dolly lock, and 2D canvas fallback.
 */
export class SceneCompositorController {
  private readonly stageEl: HTMLElement;
  private readonly frameEl: HTMLElement;
  private readonly part1PosterImg: HTMLImageElement | null;
  private readonly part1Video: HTMLVideoElement | null;
  private readonly part2BaseImg: HTMLImageElement;
  private readonly part2BgVideo: HTMLVideoElement;
  private readonly part2HoloVideo: HTMLVideoElement;
  private readonly canvasEl: HTMLCanvasElement;
  private readonly ctx: CanvasRenderingContext2D | null;

  private readonly dollyEndScale: number;
  private readonly bgDurationSec: number;
  private readonly hologramBounds: NormalizedRect;
  private readonly cavityAperture: ApertureSpec;
  private readonly sparkApertures: readonly ApertureSpec[];
  private readonly blendMode: BlendModeOption;
  private readonly onRenderModeChange?: (mode: RenderMode, reason: FallbackTriggerReason) => void;

  private readonly syncController: DualVideoSyncController;
  private readonly maskCanvas: HTMLCanvasElement;
  private readonly maskCtx: CanvasRenderingContext2D | null;
  private readonly holoCanvas: HTMLCanvasElement;
  private readonly holoCtx: CanvasRenderingContext2D | null;
  private holoSwarmCanvas: HTMLCanvasElement | null = null;
  private holoVideoMixGetter: (() => number) | null = null;

  private renderMode: RenderMode = 'dom';
  private fallbackReason: FallbackTriggerReason = 'none';
  private maskDirty = true;
  private canvasWidth = 1280;
  private canvasHeight = 720;
  private isPortrait = false;
  private maxParallaxScale = 1;
  private reducedMotion = false;
  private pausedByOverlay = false;
  private disposed = false;

  private currentState: CompositorFrameInput = {
    uProgress: 0,
    part1Opacity: 1,
    part1Scale: 1,
    part2Opacity: 0,
    part2Scale: 1.08,
    holoOpacity: 0,
    holoGlow: 0.9,
    scrimStrength: 0.9,
    parallaxX: 0,
    parallaxY: 0,
    tiltVelocityX: 0,
    tiltVelocityY: 0,
    shutterBoost: 0,
  };

  private readonly onResizeBound: () => void;
  private readonly onVisibilityBound: () => void;
  private readonly onBaseDecodeBound: () => void;
  private readonly onPart1VideoReadyBound: () => void;

  public constructor(options: SceneCompositorOptions = {}) {
    this.stageEl = this.requireEl(options.stageSelector ?? '.viewport-stage');
    this.frameEl = this.requireEl(options.frameSelector ?? '.scene-composition-frame');
    this.part1PosterImg = document.querySelector<HTMLImageElement>('#dh-part1-poster');
    this.part1Video = document.querySelector<HTMLVideoElement>('#dh-part1-video');
    this.part2BaseImg = this.requireEl<HTMLImageElement>('#dh-part2-base');
    this.part2BgVideo = this.requireEl<HTMLVideoElement>('#dh-part2-bg-video');
    this.part2HoloVideo = this.requireEl<HTMLVideoElement>('#dh-part2-holo-video');
    this.canvasEl = this.requireEl<HTMLCanvasElement>('#dh-composite-canvas');
    this.ctx = this.canvasEl.getContext('2d', { alpha: false });

    this.dollyEndScale = options.dollyEndScale ?? 1.32;
    this.bgDurationSec = options.bgDurationSec ?? 10.0;
    this.hologramBounds = options.hologramBounds ?? HOLO_BOUNDS_DEFAULT;
    this.cavityAperture = options.cavityAperture ?? DEFAULT_CAVITY_APERTURE;
    this.sparkApertures = options.sparkApertures ?? DEFAULT_SPARK_APERTURES;
    this.blendMode = options.blendMode ?? 'screen';
    this.onRenderModeChange = options.onRenderModeChange;

    this.maskCanvas = document.createElement('canvas');
    this.maskCtx = this.maskCanvas.getContext('2d');
    this.holoCanvas = document.createElement('canvas');
    this.holoCtx = this.holoCanvas.getContext('2d');

    const initialTrigger = detectInitialFallbackTrigger();
    const requested = options.renderMode ?? 'auto';
    if (requested === 'canvas' || (requested === 'auto' && initialTrigger !== 'none')) {
      this.setRenderMode('canvas', requested === 'canvas' ? 'safari-flag' : initialTrigger);
    } else {
      this.setRenderMode('dom', 'none');
    }

    this.syncController = new DualVideoSyncController({
      part1Video: this.part1Video,
      bgVideo: this.part2BgVideo,
      holoVideo: this.part2HoloVideo,
      bgDurationSec: this.bgDurationSec,
      holoDurationSec: options.holoDurationSec ?? 28.0,
      holoStartSec: options.hologramStartSec ?? 0,
      onFallbackTrigger: (reason) => {
        if (this.ctx) {
          this.setRenderMode('canvas', reason);
        }
      },
    });

    this.onResizeBound = () => this.syncFrameGeometry();
    this.onVisibilityBound = () => this.syncGateState();
    this.onBaseDecodeBound = () => {
      this.maskDirty = true;
    };
    this.onPart1VideoReadyBound = () => {
      this.frameEl.style.setProperty('--part1-video-ready', '1');
    };

    window.addEventListener('resize', this.onResizeBound, { passive: true });
    document.addEventListener('visibilitychange', this.onVisibilityBound);
    this.part2BaseImg.addEventListener('load', this.onBaseDecodeBound);
    this.part1Video?.addEventListener('canplay', this.onPart1VideoReadyBound);

    if (this.part1Video && this.part1Video.readyState >= 2) {
      this.frameEl.style.setProperty('--part1-video-ready', '1');
    }

    this.syncFrameGeometry();
    this.applyScrollState(this.currentState);
  }

  private requireEl<T extends HTMLElement = HTMLElement>(selector: string): T {
    const el = document.querySelector<T>(selector);
    if (!el) {
      throw new Error(`SceneCompositorController: missing element "${selector}"`);
    }
    return el;
  }

  public getRenderMode(): RenderMode {
    return this.renderMode;
  }

  public getFallbackReason(): FallbackTriggerReason {
    return this.fallbackReason;
  }

  public setRenderMode(mode: RenderMode, reason: FallbackTriggerReason = 'none'): void {
    const nextMode: RenderMode = mode === 'canvas' && !this.ctx ? 'dom' : mode;
    this.renderMode = nextMode;
    this.fallbackReason = reason;
    this.frameEl.setAttribute('data-render-mode', nextMode);
    if (nextMode === 'canvas') {
      this.maskDirty = true;
    }
    this.onRenderModeChange?.(nextMode, reason);
  }

  public setPausedByOverlay(paused: boolean): void {
    this.pausedByOverlay = paused;
    this.syncGateState();
  }

  public setHoloSwarmSource(canvas: HTMLCanvasElement | null, getVideoMix: (() => number) | null): void {
    this.holoSwarmCanvas = canvas;
    this.holoVideoMixGetter = getVideoMix;
  }

  public setReducedMotion(reduced: boolean): void {
    this.reducedMotion = reduced;
    if (reduced && this.ctx) {
      this.setRenderMode('canvas', 'reduced-motion');
    }
    this.syncGateState();
    if (this.renderMode === 'canvas') {
      this.renderCanvasComposite(1.0, 0.0);
    }
  }

  public syncFrameGeometry(): void {
    if (this.disposed) return;

    const vw = Math.max(1, this.stageEl.clientWidth || window.innerWidth);
    const vh = Math.max(1, this.stageEl.clientHeight || window.innerHeight);
    const geom = computeSceneFrameGeometry(vw, vh, this.hologramBounds);

    this.isPortrait = geom.isPortrait;
    this.frameEl.setAttribute('data-orientation', geom.isPortrait ? 'portrait' : 'landscape');
    const overscan = geom.isPortrait ? 1.0 : 1.016;
    const marginX = Math.max(0, (geom.frameW * overscan - vw) * 0.45);
    const marginY = Math.max(0, (geom.frameH * overscan - vh) * 0.45);
    const minMargin = Math.min(marginX, marginY);
    this.maxParallaxScale = geom.isPortrait ? 0 : clamp01(minMargin / 5.5);

    const snappedW = Math.ceil(geom.baseW / 2) * 2;
    const snappedH = Math.ceil(geom.baseH / 2) * 2;
    this.frameEl.style.setProperty('--dh-frame-w', `${snappedW}px`);
    this.frameEl.style.setProperty('--dh-frame-h', `${snappedH}px`);
    this.frameEl.style.setProperty('--dh-portrait-zoom', geom.zoom.toFixed(4));
    this.frameEl.style.setProperty('--scene-overscan', overscan.toFixed(4));

    const isMobile = vw <= 768 || geom.isPortrait;
    const dpr = Math.min(window.devicePixelRatio || 1, isMobile ? 1.5 : 2.0);
    const targetBufW = Math.min(1920, Math.max(640, Math.round(geom.baseW * dpr)));
    const targetBufH = Math.round(targetBufW / (16 / 9));

    if (targetBufW !== this.canvasWidth || targetBufH !== this.canvasHeight) {
      this.canvasWidth = targetBufW;
      this.canvasHeight = targetBufH;
      this.canvasEl.width = targetBufW;
      this.canvasEl.height = targetBufH;
      this.maskCanvas.width = targetBufW;
      this.maskCanvas.height = targetBufH;
      this.holoCanvas.width = Math.max(64, Math.round(targetBufW * this.hologramBounds.width));
      this.holoCanvas.height = Math.max(64, Math.round(targetBufH * this.hologramBounds.height));
      this.maskDirty = true;
    }
  }

  public applyScrollState(state: CompositorFrameInput): void {
    this.writeScrollCssVars(state);
    this.syncGateState();
    if (this.renderMode === 'canvas') {
      const dolly = this.computeDollyState();
      this.renderCanvasComposite(dolly.counterScale, dolly.loopEnvelope);
    }
  }

  /** Advance video sync and update DOM or 2D canvas layers for one coordinator tick. */
  public tickFrame(dtSec: number, input: CompositorFrameInput): void {
    if (this.disposed || this.pausedByOverlay) return;

    this.writeScrollCssVars(input);
    this.syncGateState();
    this.syncController.syncStep(dtSec);

    const dolly = this.computeDollyState();
    const p1Env = this.computePart1LoopEnvelope();

    if (this.renderMode === 'dom') {
      const holoMix = this.holoVideoMixGetter ? clamp01(this.holoVideoMixGetter()) : 1;
      const swarmBoost = clamp01(1 - holoMix);
      this.frameEl.style.setProperty('--part1-loop-envelope', p1Env.toFixed(4));
      this.frameEl.style.setProperty('--bg-counter-scale', dolly.counterScale.toFixed(5));
      this.frameEl.style.setProperty('--bg-loop-envelope', dolly.loopEnvelope.toFixed(4));
      this.frameEl.style.setProperty('--holo-video-mix', holoMix.toFixed(3));
      this.frameEl.style.setProperty('--holo-swarm-boost', swarmBoost.toFixed(3));
    } else {
      this.renderCanvasComposite(dolly.counterScale, dolly.loopEnvelope);
    }
  }

  private writeScrollCssVars(state: CompositorFrameInput): void {
    this.currentState = state;
    const px = clamp(state.parallaxX, -1, 1);
    const py = clamp(state.parallaxY, -1, 1);
    const depth = this.reducedMotion || this.isPortrait ? 0 : this.maxParallaxScale;
    const holoDepth = this.reducedMotion || this.isPortrait ? 0 : 1;

    const shift1X = -px * 5.5 * depth;
    const shift1Y = -py * 3.5 * depth;
    const shift2X = px * 2.5 * depth;
    const shift2Y = py * 1.8 * depth;
    const shift3X = px * 9.0 * holoDepth;
    const shift3Y = py * 6.0 * holoDepth;
    const p1FxX = px * 3.5 * depth;
    const p1FxY = py * 2.5 * depth;

    this.frameEl.style.setProperty('--part1-opacity', clamp01(state.part1Opacity).toFixed(4));
    this.frameEl.style.setProperty('--part1-scale', state.part1Scale.toFixed(4));
    this.frameEl.style.setProperty('--part2-opacity', clamp01(state.part2Opacity).toFixed(4));
    this.frameEl.style.setProperty('--part2-scale', state.part2Scale.toFixed(4));
    this.frameEl.style.setProperty('--holo-stage-opacity', clamp01(state.holoOpacity).toFixed(4));
    this.frameEl.style.setProperty('--holo-glow', state.holoGlow.toFixed(3));
    this.frameEl.style.setProperty('--scrim-strength', clamp01(state.scrimStrength).toFixed(3));

    this.frameEl.style.setProperty('--plane1-shift-x', `${shift1X.toFixed(2)}px`);
    this.frameEl.style.setProperty('--plane1-shift-y', `${shift1Y.toFixed(2)}px`);
    this.frameEl.style.setProperty('--plane2-shift-x', `${shift2X.toFixed(2)}px`);
    this.frameEl.style.setProperty('--plane2-shift-y', `${shift2Y.toFixed(2)}px`);
    this.frameEl.style.setProperty('--holo-shift-x', `${shift3X.toFixed(2)}px`);
    this.frameEl.style.setProperty('--holo-shift-y', `${shift3Y.toFixed(2)}px`);
    this.frameEl.style.setProperty('--p1-fx-shift-x', `${p1FxX.toFixed(2)}px`);
    this.frameEl.style.setProperty('--p1-fx-shift-y', `${p1FxY.toFixed(2)}px`);
    this.frameEl.style.setProperty('--holo-tilt-x', (px * holoDepth).toFixed(4));
    this.frameEl.style.setProperty('--holo-tilt-y', (py * holoDepth).toFixed(4));
    this.stageEl.style.setProperty('--transition-shutter', clamp01(state.shutterBoost).toFixed(4));
  }

  private syncGateState(): void {
    const forcePause = this.pausedByOverlay || document.hidden || this.reducedMotion;
    this.syncController.setScrollGate(this.currentState.uProgress, forcePause);
  }

  private computeDollyState(): { readonly counterScale: number; readonly loopEnvelope: number } {
    const bgTime = this.syncController.getBgMediaTime();
    const normT = clamp01(bgTime / this.bgDurationSec);
    const dollyFactor = 1.0 + (this.dollyEndScale - 1.0) * normT;
    const counterScale = 1.0 / dollyFactor;

    const fadeIn = smoothstep(0.0, 0.8, bgTime);
    const fadeOut = 1.0 - smoothstep(this.bgDurationSec - 1.2, this.bgDurationSec, bgTime);
    const loopEnvelope = Math.min(fadeIn, fadeOut);

    return { counterScale, loopEnvelope };
  }

  private computePart1LoopEnvelope(): number {
    const t = this.syncController.getPart1Time();
    const dur = this.syncController.getPart1Duration();
    const fadeIn = smoothstep(0.0, 0.5, t);
    const fadeOut = 1.0 - smoothstep(Math.max(0.6, dur - 0.7), dur, t);
    return Math.min(fadeIn, fadeOut);
  }

  private rebuildMaskBuffer(): void {
    if (!this.maskCtx || !this.part2BaseImg.complete || this.part2BaseImg.naturalWidth <= 0) return;

    const w = this.canvasWidth;
    const h = this.canvasHeight;
    this.maskCtx.globalCompositeOperation = 'source-over';
    this.maskCtx.clearRect(0, 0, w, h);
    drawMediaCover(this.maskCtx, this.part2BaseImg, 0, 0, w, h);

    this.maskCtx.globalCompositeOperation = 'destination-out';
    punchEllipticalAperture(this.maskCtx, this.cavityAperture, w, h);
    for (const spark of this.sparkApertures) {
      punchEllipticalAperture(this.maskCtx, spark, w, h);
    }
    this.maskCtx.globalCompositeOperation = 'source-over';
    this.maskDirty = false;
  }

  private renderCanvasComposite(counterScale: number, loopEnvelope: number): void {
    if (!this.ctx) return;

    const w = this.canvasWidth;
    const h = this.canvasHeight;
    const st = this.currentState;

    this.ctx.globalCompositeOperation = 'source-over';
    this.ctx.globalAlpha = 1;
    this.ctx.fillStyle = '#030508';
    this.ctx.fillRect(0, 0, w, h);

    if (st.part2Opacity > 0.002) {
      this.ctx.save();
      this.ctx.translate(w * 0.5, h * 0.5);
      this.ctx.scale(st.part2Scale, st.part2Scale);
      this.ctx.translate(-w * 0.5, -h * 0.5);

      if (this.part2BaseImg.complete && this.part2BaseImg.naturalWidth > 0) {
        this.ctx.globalAlpha = st.part2Opacity;
        drawMediaCover(this.ctx, this.part2BaseImg, 0, 0, w, h);
      }

      if (!this.reducedMotion && this.part2BgVideo.readyState >= 2 && loopEnvelope > 0.002) {
        const originX = this.cavityAperture.centerX * w;
        const originY = this.cavityAperture.centerY * h;
        this.ctx.save();
        this.ctx.translate(originX, originY);
        this.ctx.scale(counterScale, counterScale);
        this.ctx.translate(-originX, -originY);
        this.ctx.globalAlpha = st.part2Opacity * loopEnvelope;
        drawMediaCover(this.ctx, this.part2BgVideo, 0, 0, w, h);
        this.ctx.restore();
      }

      if (this.maskDirty) {
        this.rebuildMaskBuffer();
      }
      if (!this.maskDirty) {
        this.ctx.globalAlpha = st.part2Opacity;
        this.ctx.drawImage(this.maskCanvas, 0, 0);
      }

      this.drawCanvasCavityScrim(this.ctx, w, h, st.part2Opacity * st.scrimStrength);
      this.drawCanvasHologram(this.ctx, w, h, st.part2Opacity * st.holoOpacity);
      this.ctx.restore();
    }

    if (st.part1Opacity > 0.002) {
      this.ctx.save();
      this.ctx.translate(w * 0.5, h * 0.5);
      this.ctx.scale(st.part1Scale, st.part1Scale);
      this.ctx.translate(-w * 0.5, -h * 0.5);

      if (this.part1PosterImg && this.part1PosterImg.complete && this.part1PosterImg.naturalWidth > 0) {
        this.ctx.globalAlpha = st.part1Opacity;
        drawMediaCover(this.ctx, this.part1PosterImg, 0, 0, w, h);
      }
      if (!this.reducedMotion && this.part1Video && this.part1Video.readyState >= 2) {
        this.ctx.save();
        this.ctx.globalCompositeOperation = 'screen';
        this.ctx.globalAlpha = st.part1Opacity * this.computePart1LoopEnvelope();
        drawMediaCover(this.ctx, this.part1Video, 0, 0, w, h);
        this.ctx.restore();
      }
      this.ctx.restore();
    }

    this.ctx.globalAlpha = 1;
    this.ctx.globalCompositeOperation = 'source-over';
  }

  private drawCanvasCavityScrim(
    ctx: CanvasRenderingContext2D,
    w: number,
    h: number,
    alpha: number
  ): void {
    const cx = this.cavityAperture.centerX * w;
    const cy = this.cavityAperture.centerY * h;
    const rx = this.hologramBounds.width * w * 0.56;
    const ry = this.hologramBounds.height * h * 0.54;

    ctx.save();
    ctx.globalAlpha = clamp01(alpha);
    ctx.translate(cx, cy);
    ctx.scale(1, ry / Math.max(1, rx));
    const grad = ctx.createRadialGradient(0, 0, 0, 0, 0, rx);
    grad.addColorStop(0, 'rgba(2, 5, 10, 0.94)');
    grad.addColorStop(0.54, 'rgba(2, 5, 10, 0.78)');
    grad.addColorStop(0.78, 'rgba(2, 5, 10, 0.34)');
    grad.addColorStop(1, 'rgba(2, 5, 10, 0)');
    ctx.fillStyle = grad;
    ctx.beginPath();
    ctx.arc(0, 0, rx, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }

  private drawCanvasHologram(
    ctx: CanvasRenderingContext2D,
    w: number,
    h: number,
    alpha: number
  ): void {
    if (!this.holoCtx || alpha <= 0.002) {
      return;
    }

    const videoMix = this.holoVideoMixGetter ? clamp01(this.holoVideoMixGetter()) : 1;
    const hasVideo = !this.reducedMotion && this.part2HoloVideo.readyState >= 2 && videoMix > 0.01;
    const hasSwarm = this.holoSwarmCanvas !== null && this.holoSwarmCanvas.width > 0;
    if (!hasVideo && !hasSwarm) {
      return;
    }

    const hw = this.holoCanvas.width;
    const hh = this.holoCanvas.height;
    this.holoCtx.globalCompositeOperation = 'source-over';
    this.holoCtx.clearRect(0, 0, hw, hh);
    if (hasVideo) {
      this.holoCtx.globalAlpha = videoMix;
      drawMediaContain(this.holoCtx, this.part2HoloVideo, 0, 0, hw, hh);
    }
    if (hasSwarm && this.holoSwarmCanvas) {
      this.holoCtx.globalAlpha = 1;
      this.holoCtx.drawImage(this.holoSwarmCanvas, 0, 0, hw, hh);
    }
    this.holoCtx.globalAlpha = 1;

    this.holoCtx.globalCompositeOperation = 'destination-in';
    const rx = hw * 0.48;
    const ry = hh * 0.48;
    this.holoCtx.save();
    this.holoCtx.translate(hw * 0.5, hh * 0.5);
    this.holoCtx.scale(1, ry / Math.max(1, rx));
    const feather = this.holoCtx.createRadialGradient(0, 0, 0, 0, 0, rx);
    feather.addColorStop(0, 'rgba(0, 0, 0, 1)');
    feather.addColorStop(0.54, 'rgba(0, 0, 0, 1)');
    feather.addColorStop(0.76, 'rgba(0, 0, 0, 0.58)');
    feather.addColorStop(1, 'rgba(0, 0, 0, 0)');
    this.holoCtx.fillStyle = feather;
    this.holoCtx.beginPath();
    this.holoCtx.arc(0, 0, rx, 0, Math.PI * 2);
    this.holoCtx.fill();
    this.holoCtx.restore();
    this.holoCtx.globalCompositeOperation = 'source-over';

    ctx.save();
    ctx.globalCompositeOperation = this.blendMode === 'plus-lighter' ? 'lighter' : 'screen';
    ctx.globalAlpha = clamp01(alpha);
    ctx.drawImage(
      this.holoCanvas,
      this.hologramBounds.left * w,
      this.hologramBounds.top * h,
      this.hologramBounds.width * w,
      this.hologramBounds.height * h
    );
    ctx.restore();
  }

  public dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.syncController.dispose();
    window.removeEventListener('resize', this.onResizeBound);
    document.removeEventListener('visibilitychange', this.onVisibilityBound);
    this.part2BaseImg.removeEventListener('load', this.onBaseDecodeBound);
    this.part1Video?.removeEventListener('canplay', this.onPart1VideoReadyBound);
  }
}

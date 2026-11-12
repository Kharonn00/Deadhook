// frontend/src/utils/MobileGpuAuditor.ts
// Mobile WebGL and responsive viewport auditor for DeadHook.

export interface WaypointClearanceResult {
  readonly id: string;
  readonly radiusMeters: number;
  readonly baseDepthMeters: number;
  readonly depthMeters: number;
  readonly effectiveDepthMeters: number;
  readonly pullbackMultiplier: number;
  readonly requiredHalfWidthMeters: number;
  readonly frustumHalfWidthMeters: number;
  readonly frustumHalfHeightMeters: number;
  readonly clearanceMeters: number;
  readonly rawEdgeClearanceMeters: number;
  readonly isSafe: boolean;
}

export interface MobileLodConfig {
  readonly isMobile: boolean;
  readonly isPortrait: boolean;
  readonly prefersReducedMotion: boolean;
  readonly reducedMotionStaticSafe: boolean;
  readonly scrollWhipEnabled: boolean;
  readonly viewportWidth: number;
  readonly viewportHeight: number;
  readonly aspect: number;
  readonly clampedDpr: number;
  readonly verticalFovDeg: number;
  readonly horizontalFovDeg: number;
  readonly cameraPullbackMultiplier: number;
  readonly atomDetail: 64 | 48;
  readonly tubeTubularSegments: 96 | 48;
  readonly tubeRadialSegments: 12 | 8;
  readonly bloomResolutionScale: 1.0 | 0.5;
  readonly physicalTransmissionSamples: 6 | 0;
  readonly envMapResolution: 256 | 128;
  readonly instances: {
    readonly coreOrbitalElectrons: number;
    readonly conduitPulseElectrons: number;
    readonly dlqElectrons: number;
    readonly totalElectrons: number;
  };
  readonly tubeGeometry: {
    readonly tubularSegments: 96 | 48;
    readonly radialSegments: 12 | 8;
  };
  readonly postProcessing: {
    readonly bloomResolutionScale: 1.0 | 0.5;
    readonly bloomEnabled: boolean;
    readonly physicalTransmissionSamples: 6 | 0;
    readonly envMapResolution: 256 | 128;
  };
  readonly shaderUniforms: {
    readonly uOctaves: 3 | 4;
    readonly timeModuloSeconds: number;
    readonly motionScale: number;
  };
}

export interface FrameGovernorState {
  readonly isPaused: boolean;
  readonly isThrottledTo30Fps: boolean;
  readonly consecutiveSlowFrames: number;
  readonly lastFrameDeltaMs: number;
  readonly rollingFrameDeltaMs: number;
  readonly wrappedTimeSeconds: number;
}

export interface SceneWaypointSpec {
  readonly id: string;
  readonly radiusMeters: number;
  readonly cameraDepthMeters: number;
}

export interface MobileGpuAuditorOptions {
  readonly onVisibilityChange?: (isHidden: boolean) => void;
  readonly onThrottleStateChange?: (isThrottledTo30Fps: boolean) => void;
  readonly onReducedMotionChange?: (prefersReducedMotion: boolean) => void;
}

const DEG_TO_RAD = Math.PI / 180;
const RAD_TO_DEG = 180 / Math.PI;

export const DEFAULT_SCENE_WAYPOINTS: readonly SceneWaypointSpec[] = [
  { id: 'WP1_ORBITAL_RINGS', radiusMeters: 4.85, cameraDepthMeters: 12.0 },
  { id: 'WP2_ATOM_CORE_GLASS', radiusMeters: 2.85, cameraDepthMeters: 7.6 },
  { id: 'WP3_PROXY_FILAMENTS', radiusMeters: 5.2, cameraDepthMeters: 11.2 },
  { id: 'WP4_DLQ_CONTAINMENT_TORUS', radiusMeters: 5.0, cameraDepthMeters: 12.2 },
] as const;

export class MobileGpuAuditor {
  public static readonly MOBILE_MAX_WIDTH_PX = 768;
  public static readonly MIN_PORTRAIT_WIDTH_PX = 320;
  public static readonly MIN_VERTICAL_FOV_DEG = 48.0;
  public static readonly BASE_VERTICAL_FOV_DEG = 48.0;
  public static readonly MAX_VERTICAL_FOV_DEG = 78.0;
  public static readonly PORTRAIT_REF_ASPECT = 1.0;
  public static readonly DEFAULT_CLEARANCE_MARGIN = 1.12;
  // Minimum depth-to-radius ratio across DEFAULT_SCENE_WAYPOINTS (11.2 / 5.2).
  public static readonly DEFAULT_DEPTH_TO_RADIUS_RATIO = 11.2 / 5.2;

  public static readonly DESKTOP_MAX_DPR = 2.0;
  public static readonly MOBILE_MAX_DPR = 1.5;

  public static readonly MIN_ATOM_DETAIL = 32;
  public static readonly DESKTOP_ATOM_DETAIL = 64;
  public static readonly MOBILE_ATOM_DETAIL = 48;
  public static readonly DESKTOP_TUBE_TUBULAR_SEGMENTS = 96;
  public static readonly MOBILE_TUBE_TUBULAR_SEGMENTS = 48;
  public static readonly DESKTOP_TUBE_RADIAL_SEGMENTS = 12;
  public static readonly MOBILE_TUBE_RADIAL_SEGMENTS = 8;
  public static readonly DESKTOP_TRANSMISSION_SAMPLES = 6;
  public static readonly MOBILE_TRANSMISSION_SAMPLES = 0;
  public static readonly DESKTOP_ENVMAP_RESOLUTION = 256;
  public static readonly MOBILE_ENVMAP_RESOLUTION = 128;

  public static readonly SLOW_FRAME_THRESHOLD_MS = 22.0;
  public static readonly SLOW_FRAME_TRIGGER_COUNT = 30;
  public static readonly ROLLING_DELTA_WINDOW_SIZE = 8;
  public static readonly MAX_TRACKED_FRAME_DELTA_MS = 250.0;
  public static readonly FRAME_INTERVAL_30FPS_MS = 1000 / 30;
  public static readonly FP16_SAFE_TIME_MODULO_SEC = 3600.0;

  private readonly options: MobileGpuAuditorOptions;
  private consecutiveSlowFrames = 0;
  private throttledTo30Fps = false;
  private isDocumentHidden = false;
  private prefersReducedMotion = false;
  private lastFrameTimestampMs: number | null = null;
  private accumulatedRenderDeltaMs = 0;
  private elapsedWrapSeconds = 0;
  private lastDeltaMs = 0;
  private rollingDeltaMs = 0;
  private readonly deltaWindow: number[] = [];
  private deltaWindowSum = 0;

  private visibilityHandler: (() => void) | null = null;
  private motionMediaQuery: MediaQueryList | null = null;
  private motionChangeHandler: ((ev: MediaQueryListEvent) => void) | null = null;

  constructor(options: MobileGpuAuditorOptions = {}) {
    this.options = options;
    this.bindEnvironmentListeners();
  }

  /**
   * Computes a responsive vertical field of view in degrees.
   * Widens FOV when aspect ratio is below 1.0 and clamps to [48, 78].
   */
  public static computeResponsiveVerticalFov(
    widthPx: number,
    heightPx: number,
    portraitRefAspect: number = MobileGpuAuditor.PORTRAIT_REF_ASPECT
  ): number {
    if (!Number.isFinite(widthPx) || !Number.isFinite(heightPx) || widthPx <= 0 || heightPx <= 0) {
      return MobileGpuAuditor.BASE_VERTICAL_FOV_DEG;
    }

    const safeRefAspect =
      Number.isFinite(portraitRefAspect) && portraitRefAspect > 0
        ? portraitRefAspect
        : MobileGpuAuditor.PORTRAIT_REF_ASPECT;
    const aspect = widthPx / heightPx;
    if (aspect >= safeRefAspect) {
      return MobileGpuAuditor.BASE_VERTICAL_FOV_DEG;
    }

    const scaleFactor = Math.max(0.0001, aspect / safeRefAspect);
    const halfBaseRad = MobileGpuAuditor.BASE_VERTICAL_FOV_DEG * 0.5 * DEG_TO_RAD;
    const tanHalfBase = Math.tan(halfBaseRad);
    const rawFovDeg = 2.0 * Math.atan(tanHalfBase / scaleFactor) * RAD_TO_DEG;

    return Math.min(
      MobileGpuAuditor.MAX_VERTICAL_FOV_DEG,
      Math.max(MobileGpuAuditor.MIN_VERTICAL_FOV_DEG, rawFovDeg)
    );
  }

  /**
   * Computes horizontal field of view in degrees from vertical FOV and aspect ratio.
   */
  public static computeHorizontalFov(verticalFovDeg: number, aspect: number): number {
    const safeFovDeg = Number.isFinite(verticalFovDeg)
      ? Math.min(170.0, Math.max(1.0, verticalFovDeg))
      : MobileGpuAuditor.BASE_VERTICAL_FOV_DEG;
    const safeAspect = Number.isFinite(aspect) ? Math.max(0.0001, aspect) : 1.0;
    const halfVertRad = safeFovDeg * 0.5 * DEG_TO_RAD;
    const tanHalfHoriz = safeAspect * Math.tan(halfVertRad);
    return 2.0 * Math.atan(tanHalfHoriz) * RAD_TO_DEG;
  }

  /**
   * Computes a camera Z pullback multiplier (>= 1.0) so horizontal frustum
   * half-width stays at least orbitalRadius * targetMargin on narrow viewports.
   */
  public static computeCameraPullbackMultiplier(
    widthPx: number,
    heightPx: number,
    verticalFovDeg: number,
    orbitalRadius: number,
    targetMargin: number = MobileGpuAuditor.DEFAULT_CLEARANCE_MARGIN,
    baseCameraDepthMeters?: number
  ): number {
    if (
      !Number.isFinite(widthPx) ||
      !Number.isFinite(heightPx) ||
      widthPx <= 0 ||
      heightPx <= 0 ||
      !Number.isFinite(orbitalRadius) ||
      orbitalRadius <= 0
    ) {
      return 1.0;
    }

    const safeMargin =
      Number.isFinite(targetMargin) && targetMargin > 0
        ? targetMargin
        : MobileGpuAuditor.DEFAULT_CLEARANCE_MARGIN;
    const safeFovDeg = Number.isFinite(verticalFovDeg)
      ? Math.min(170.0, Math.max(1.0, verticalFovDeg))
      : MobileGpuAuditor.BASE_VERTICAL_FOV_DEG;

    const aspect = widthPx / heightPx;
    const tanHalfVert = Math.tan(safeFovDeg * 0.5 * DEG_TO_RAD);
    const tanHalfHoriz = Math.max(0.0001, aspect * tanHalfVert);

    const requiredDepthMeters = (orbitalRadius * safeMargin) / tanHalfHoriz;
    const baseDepthMeters =
      baseCameraDepthMeters !== undefined &&
      Number.isFinite(baseCameraDepthMeters) &&
      baseCameraDepthMeters > 0
        ? baseCameraDepthMeters
        : orbitalRadius * MobileGpuAuditor.DEFAULT_DEPTH_TO_RADIUS_RATIO;

    const rawMultiplier = requiredDepthMeters / baseDepthMeters;
    if (rawMultiplier <= 1.0) {
      return 1.0;
    }

    // Round up to 4 decimals so float arithmetic never dips below targetMargin.
    return Math.ceil(rawMultiplier * 10000) / 10000;
  }

  /**
   * Verifies lateral clearance for each scene waypoint at the given viewport size.
   */
  public static verifyWaypointClearance(
    widthPx: number,
    heightPx: number,
    waypoints: readonly SceneWaypointSpec[] = DEFAULT_SCENE_WAYPOINTS,
    targetMargin: number = MobileGpuAuditor.DEFAULT_CLEARANCE_MARGIN,
    applyPullback: boolean = true
  ): WaypointClearanceResult[] {
    const safeW = Number.isFinite(widthPx) && widthPx > 0 ? widthPx : 1920;
    const safeH = Number.isFinite(heightPx) && heightPx > 0 ? heightPx : 1080;
    const aspect = safeW / safeH;
    const verticalFovDeg = MobileGpuAuditor.computeResponsiveVerticalFov(safeW, safeH);
    const tanHalfVert = Math.tan(verticalFovDeg * 0.5 * DEG_TO_RAD);
    const tanHalfHoriz = aspect * tanHalfVert;
    const safeMargin =
      Number.isFinite(targetMargin) && targetMargin > 0
        ? targetMargin
        : MobileGpuAuditor.DEFAULT_CLEARANCE_MARGIN;

    return waypoints.map((wp) => {
      const pullbackMultiplier = applyPullback
        ? MobileGpuAuditor.computeCameraPullbackMultiplier(
            safeW,
            safeH,
            verticalFovDeg,
            wp.radiusMeters,
            safeMargin,
            wp.cameraDepthMeters
          )
        : 1.0;
      const effectiveDepthMeters = wp.cameraDepthMeters * pullbackMultiplier;
      const frustumHalfWidthMeters = effectiveDepthMeters * tanHalfHoriz;
      const frustumHalfHeightMeters = effectiveDepthMeters * tanHalfVert;
      const requiredHalfWidthMeters = wp.radiusMeters * safeMargin;
      const clearanceMeters = frustumHalfWidthMeters - requiredHalfWidthMeters;
      const rawEdgeClearanceMeters = frustumHalfWidthMeters - wp.radiusMeters;

      return {
        id: wp.id,
        radiusMeters: wp.radiusMeters,
        baseDepthMeters: wp.cameraDepthMeters,
        depthMeters: effectiveDepthMeters,
        effectiveDepthMeters,
        pullbackMultiplier,
        requiredHalfWidthMeters,
        frustumHalfWidthMeters,
        frustumHalfHeightMeters,
        clearanceMeters,
        rawEdgeClearanceMeters,
        isSafe: frustumHalfWidthMeters >= requiredHalfWidthMeters,
      };
    });
  }

  /**
   * Returns clamped DPR, camera framing, geometry LOD, and shader settings for the viewport.
   */
  public getLodConfig(
    widthPx: number = typeof window !== 'undefined' ? window.innerWidth : 1920,
    heightPx: number = typeof window !== 'undefined' ? window.innerHeight : 1080,
    rawDpr: number = typeof window !== 'undefined' ? window.devicePixelRatio || 1 : 1
  ): MobileLodConfig {
    const safeW = Number.isFinite(widthPx) && widthPx > 0 ? widthPx : 1920;
    const safeH = Number.isFinite(heightPx) && heightPx > 0 ? heightPx : 1080;
    const safeDpr = Number.isFinite(rawDpr) && rawDpr > 0 ? rawDpr : 1.0;

    const aspect = safeW / safeH;
    const isPortrait = aspect < 1.0;
    const isMobile = safeW <= MobileGpuAuditor.MOBILE_MAX_WIDTH_PX || isPortrait;

    const clampedDpr = Math.min(
      Math.max(1.0, safeDpr),
      isMobile ? MobileGpuAuditor.MOBILE_MAX_DPR : MobileGpuAuditor.DESKTOP_MAX_DPR
    );

    const verticalFovDeg = MobileGpuAuditor.computeResponsiveVerticalFov(safeW, safeH);
    const horizontalFovDeg = MobileGpuAuditor.computeHorizontalFov(verticalFovDeg, aspect);

    let maxPullback = 1.0;
    for (const wp of DEFAULT_SCENE_WAYPOINTS) {
      const m = MobileGpuAuditor.computeCameraPullbackMultiplier(
        safeW,
        safeH,
        verticalFovDeg,
        wp.radiusMeters,
        MobileGpuAuditor.DEFAULT_CLEARANCE_MARGIN,
        wp.cameraDepthMeters
      );
      if (m > maxPullback) {
        maxPullback = m;
      }
    }

    const atomDetail = isMobile
      ? MobileGpuAuditor.MOBILE_ATOM_DETAIL
      : MobileGpuAuditor.DESKTOP_ATOM_DETAIL;
    const tubeTubularSegments = isMobile
      ? MobileGpuAuditor.MOBILE_TUBE_TUBULAR_SEGMENTS
      : MobileGpuAuditor.DESKTOP_TUBE_TUBULAR_SEGMENTS;
    const tubeRadialSegments = isMobile
      ? MobileGpuAuditor.MOBILE_TUBE_RADIAL_SEGMENTS
      : MobileGpuAuditor.DESKTOP_TUBE_RADIAL_SEGMENTS;
    const bloomResolutionScale = isMobile ? 0.5 : 1.0;
    const physicalTransmissionSamples = isMobile
      ? MobileGpuAuditor.MOBILE_TRANSMISSION_SAMPLES
      : MobileGpuAuditor.DESKTOP_TRANSMISSION_SAMPLES;
    const envMapResolution = isMobile
      ? MobileGpuAuditor.MOBILE_ENVMAP_RESOLUTION
      : MobileGpuAuditor.DESKTOP_ENVMAP_RESOLUTION;

    // Reduce mobile particle instance count by 65% (multiplier = 0.35).
    const coreOrbitalElectrons = isMobile ? 210 : 600;
    const conduitPulseElectrons = isMobile ? 490 : 1400;
    const dlqElectrons = isMobile ? 140 : 400;

    const staticSafe = this.prefersReducedMotion;
    const motionScale = staticSafe ? 0.0 : 1.0;

    return {
      isMobile,
      isPortrait,
      prefersReducedMotion: this.prefersReducedMotion,
      reducedMotionStaticSafe: staticSafe,
      scrollWhipEnabled: !staticSafe,
      viewportWidth: safeW,
      viewportHeight: safeH,
      aspect,
      clampedDpr,
      verticalFovDeg,
      horizontalFovDeg,
      cameraPullbackMultiplier: maxPullback,
      atomDetail,
      tubeTubularSegments,
      tubeRadialSegments,
      bloomResolutionScale,
      physicalTransmissionSamples,
      envMapResolution,
      instances: {
        coreOrbitalElectrons,
        conduitPulseElectrons,
        dlqElectrons,
        totalElectrons: coreOrbitalElectrons + conduitPulseElectrons + dlqElectrons,
      },
      tubeGeometry: {
        tubularSegments: tubeTubularSegments,
        radialSegments: tubeRadialSegments,
      },
      postProcessing: {
        bloomResolutionScale,
        bloomEnabled: !staticSafe,
        physicalTransmissionSamples,
        envMapResolution,
      },
      shaderUniforms: {
        uOctaves: isMobile ? 3 : 4,
        timeModuloSeconds: MobileGpuAuditor.FP16_SAFE_TIME_MODULO_SEC,
        motionScale,
      },
    };
  }

  /**
   * Checks visibility pause, rolling slow-frame downshift, and FP16-safe time wrapping.
   * Returns true when the current animation frame must render.
   */
  public shouldRenderFrame(nowMs: number): boolean {
    if (this.isDocumentHidden) {
      this.lastFrameTimestampMs = null;
      this.accumulatedRenderDeltaMs = 0;
      return false;
    }

    if (!Number.isFinite(nowMs)) {
      return false;
    }

    if (this.lastFrameTimestampMs === null) {
      this.lastFrameTimestampMs = nowMs;
      return true;
    }

    const rawDeltaMs = Math.max(0, nowMs - this.lastFrameTimestampMs);
    this.lastFrameTimestampMs = nowMs;
    this.lastDeltaMs = rawDeltaMs;

    if (rawDeltaMs <= MobileGpuAuditor.MAX_TRACKED_FRAME_DELTA_MS) {
      this.pushRollingDelta(rawDeltaMs);
      if (!this.throttledTo30Fps) {
        if (this.rollingDeltaMs > MobileGpuAuditor.SLOW_FRAME_THRESHOLD_MS) {
          this.consecutiveSlowFrames += 1;
          if (this.consecutiveSlowFrames >= MobileGpuAuditor.SLOW_FRAME_TRIGGER_COUNT) {
            this.throttledTo30Fps = true;
            this.options.onThrottleStateChange?.(true);
          }
        } else {
          this.consecutiveSlowFrames = 0;
        }
      }
    } else {
      // Ignore sleep or tab-switch stalls larger than 250ms.
      this.consecutiveSlowFrames = 0;
    }

    const motionScale = this.prefersReducedMotion ? 0.0 : 1.0;
    const clampedStepSec = Math.min(rawDeltaMs, 100.0) * 0.001 * motionScale;
    this.elapsedWrapSeconds =
      (this.elapsedWrapSeconds + clampedStepSec) % MobileGpuAuditor.FP16_SAFE_TIME_MODULO_SEC;

    if (this.throttledTo30Fps) {
      this.accumulatedRenderDeltaMs += rawDeltaMs;
      if (this.accumulatedRenderDeltaMs < MobileGpuAuditor.FRAME_INTERVAL_30FPS_MS) {
        return false;
      }
      this.accumulatedRenderDeltaMs %= MobileGpuAuditor.FRAME_INTERVAL_30FPS_MS;
    }

    return true;
  }

  public getFrameState(): FrameGovernorState {
    return {
      isPaused: this.isDocumentHidden,
      isThrottledTo30Fps: this.throttledTo30Fps,
      consecutiveSlowFrames: this.consecutiveSlowFrames,
      lastFrameDeltaMs: this.lastDeltaMs,
      rollingFrameDeltaMs: this.rollingDeltaMs,
      wrappedTimeSeconds: this.elapsedWrapSeconds,
    };
  }

  public isPaused(): boolean {
    return this.isDocumentHidden;
  }

  public resetThrottle(): void {
    const wasThrottled = this.throttledTo30Fps;
    this.consecutiveSlowFrames = 0;
    this.throttledTo30Fps = false;
    this.accumulatedRenderDeltaMs = 0;
    this.deltaWindow.length = 0;
    this.deltaWindowSum = 0;
    this.rollingDeltaMs = 0;
    if (wasThrottled) {
      this.options.onThrottleStateChange?.(false);
    }
  }

  public dispose(): void {
    if (typeof document !== 'undefined' && this.visibilityHandler) {
      document.removeEventListener('visibilitychange', this.visibilityHandler);
      this.visibilityHandler = null;
    }
    if (this.motionMediaQuery && this.motionChangeHandler) {
      if (typeof this.motionMediaQuery.removeEventListener === 'function') {
        this.motionMediaQuery.removeEventListener('change', this.motionChangeHandler);
      }
      this.motionChangeHandler = null;
      this.motionMediaQuery = null;
    }
  }

  private pushRollingDelta(deltaMs: number): void {
    this.deltaWindow.push(deltaMs);
    this.deltaWindowSum += deltaMs;
    if (this.deltaWindow.length > MobileGpuAuditor.ROLLING_DELTA_WINDOW_SIZE) {
      const oldest = this.deltaWindow.shift();
      if (oldest !== undefined) {
        this.deltaWindowSum -= oldest;
      }
    }
    this.rollingDeltaMs = this.deltaWindowSum / this.deltaWindow.length;
  }

  private bindEnvironmentListeners(): void {
    if (typeof document !== 'undefined') {
      this.isDocumentHidden = Boolean(document.hidden);
      this.visibilityHandler = () => {
        const hidden = Boolean(document.hidden);
        this.isDocumentHidden = hidden;
        if (hidden) {
          this.lastFrameTimestampMs = null;
          this.accumulatedRenderDeltaMs = 0;
        }
        this.options.onVisibilityChange?.(hidden);
      };
      document.addEventListener('visibilitychange', this.visibilityHandler, false);
    }

    if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
      this.motionMediaQuery = window.matchMedia('(prefers-reduced-motion: reduce)');
      this.prefersReducedMotion = this.motionMediaQuery.matches;
      this.motionChangeHandler = (ev: MediaQueryListEvent) => {
        this.prefersReducedMotion = ev.matches;
        this.options.onReducedMotionChange?.(ev.matches);
      };
      if (typeof this.motionMediaQuery.addEventListener === 'function') {
        this.motionMediaQuery.addEventListener('change', this.motionChangeHandler);
      }
    }
  }
}

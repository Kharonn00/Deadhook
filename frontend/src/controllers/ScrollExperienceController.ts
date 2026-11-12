// frontend/src/controllers/ScrollExperienceController.ts
import gsap from 'gsap';
import { ScrollTrigger } from 'gsap/ScrollTrigger';
import * as THREE from 'three';
import { QUANTUM_STAGE_COORDS } from '../systems/QuantumAtomSystem';

gsap.registerPlugin(ScrollTrigger);

export type DeadHookWaypointId = 'wp-1' | 'wp-2' | 'wp-3' | 'wp-4';

export interface WaypointPlateauSpec {
  readonly id: DeadHookWaypointId;
  readonly label: string;
  readonly min: number;
  readonly max: number;
  readonly center: number;
}

export interface CameraOffsetVector {
  x: number;
  y: number;
  z: number;
}

export interface WorldAnchorTarget {
  readonly id: string;
  readonly element?: HTMLElement | null;
  readonly worldPosition: THREE.Vector3;
  readonly visibleWaypoints?: readonly DeadHookWaypointId[];
  readonly labelOffsetX?: number;
  readonly labelOffsetY?: number;
}

export interface ProjectedAnchorResult {
  readonly id: string;
  readonly anchorX: number;
  readonly anchorY: number;
  readonly ndcZ: number;
  readonly visible: boolean;
  readonly inViewport: boolean;
  readonly labelX?: number;
  readonly labelY?: number;
}

export interface ScrollFrameState {
  readonly uProgress: number;
  readonly splineT: number;
  readonly activeWaypoint: DeadHookWaypointId | null;
  readonly isTransitioning: boolean;
  readonly plungeVelocity: number;
  readonly plungeTransitionStrength: number;
  readonly cameraPosition: THREE.Vector3;
  readonly cameraLookAt: THREE.Vector3;
  readonly projectedAnchors: readonly ProjectedAnchorResult[];
}

export interface ScrollExperienceOptions {
  readonly camera: THREE.PerspectiveCamera;
  readonly scrollProxySelector?: string;
  readonly viewportStageSelector?: string;
  readonly onProgressUpdate?: (state: ScrollFrameState) => void;
  readonly cameraZMultiplier?: number;
  readonly prefersReducedMotion?: boolean;
}

export const DEADHOOK_WAYPOINTS: readonly WaypointPlateauSpec[] = [
  { id: 'wp-1', label: 'Hero: Atom Core & Emitters', min: 0.0, max: 0.22, center: 0.0 },
  { id: 'wp-2', label: 'Core Zoom: Encrypted Vault', min: 0.25, max: 0.47, center: 0.36 },
  { id: 'wp-3', label: 'Conduit Midsection: Smart Proxy', min: 0.5, max: 0.72, center: 0.61 },
  { id: 'wp-4', label: 'DLQ Torus: Retry & Replay', min: 0.75, max: 1.0, center: 0.875 },
] as const;

// Control points align directly with QUANTUM_STAGE_COORDS and MobileGpuAuditor depths.
const DEFAULT_POSITION_POINTS: readonly THREE.Vector3[] = [
  new THREE.Vector3(0.0, QUANTUM_STAGE_COORDS.CORE_Y + 1.4, 12.0),
  new THREE.Vector3(1.6, QUANTUM_STAGE_COORDS.CORE_Y + 0.9, 11.8),
  new THREE.Vector3(1.5, QUANTUM_STAGE_COORDS.CORE_Y + 0.6, 7.6),
  new THREE.Vector3(-1.4, QUANTUM_STAGE_COORDS.CORE_Y + 0.4, 7.6),
  new THREE.Vector3(3.4, QUANTUM_STAGE_COORDS.CONDUIT_TAP_Y + 9.0, 11.2),
  new THREE.Vector3(-3.0, QUANTUM_STAGE_COORDS.CONDUIT_TAP_Y - 7.0, 11.2),
  new THREE.Vector3(0.0, QUANTUM_STAGE_COORDS.DLQ_Y + 3.2, 12.2),
  new THREE.Vector3(0.0, QUANTUM_STAGE_COORDS.DLQ_Y + 1.6, 12.2),
];

const DEFAULT_LOOKAT_POINTS: readonly THREE.Vector3[] = [
  new THREE.Vector3(0.0, QUANTUM_STAGE_COORDS.CORE_Y, 0.0),
  new THREE.Vector3(0.0, QUANTUM_STAGE_COORDS.CORE_Y + 0.1, 0.0),
  new THREE.Vector3(0.0, QUANTUM_STAGE_COORDS.CORE_Y, 0.0),
  new THREE.Vector3(0.0, QUANTUM_STAGE_COORDS.CORE_Y - 0.1, 0.0),
  new THREE.Vector3(0.0, QUANTUM_STAGE_COORDS.CONDUIT_TAP_Y + 6.0, 0.0),
  new THREE.Vector3(0.0, QUANTUM_STAGE_COORDS.CONDUIT_TAP_Y - 6.0, 0.0),
  new THREE.Vector3(0.0, QUANTUM_STAGE_COORDS.DLQ_Y, 0.0),
  new THREE.Vector3(0.0, QUANTUM_STAGE_COORDS.DLQ_Y, 0.0),
];

function clamp01(value: number): number {
  if (!Number.isFinite(value)) return 0;
  return Math.max(0, Math.min(1, value));
}

function smoothstep01(edge0: number, edge1: number, x: number): number {
  if (edge1 === edge0) return x < edge0 ? 0 : 1;
  const t = clamp01((x - edge0) / (edge1 - edge0));
  return t * t * (3 - 2 * t);
}

/**
 * Resolve active waypoint ID only inside settled plateaus. Return null during plunges.
 */
export function resolveActiveWaypoint(uProgress: number): DeadHookWaypointId | null {
  const p = clamp01(uProgress);
  for (const wp of DEADHOOK_WAYPOINTS) {
    if (p >= wp.min && p <= wp.max) {
      return wp.id;
    }
  }
  return null;
}

/**
 * Project 3D world anchors to viewport pixels without allocating per call.
 */
export function projectWorldAnchorsToScreen(
  camera: THREE.Camera,
  anchors: readonly WorldAnchorTarget[],
  viewportWidth: number,
  viewportHeight: number,
  activeWaypoint: DeadHookWaypointId | null,
  isTransitioning: boolean,
  scratchVec: THREE.Vector3
): ProjectedAnchorResult[] {
  const w = Math.max(1, viewportWidth);
  const h = Math.max(1, viewportHeight);
  const results: ProjectedAnchorResult[] = [];

  for (let i = 0; i < anchors.length; i++) {
    const anchor = anchors[i];
    scratchVec.copy(anchor.worldPosition).project(camera);

    const anchorX = (scratchVec.x * 0.5 + 0.5) * w;
    const anchorY = (-scratchVec.y * 0.5 + 0.5) * h;

    const inFrustumDepth = scratchVec.z >= -1.0 && scratchVec.z <= 1.0;
    const inViewport =
      inFrustumDepth &&
      anchorX >= -48 &&
      anchorX <= w + 48 &&
      anchorY >= -48 &&
      anchorY <= h + 48;

    const waypointAllowed =
      activeWaypoint !== null &&
      (!anchor.visibleWaypoints || anchor.visibleWaypoints.includes(activeWaypoint));

    const visible = inViewport && waypointAllowed && !isTransitioning;

    const labelX =
      anchor.labelOffsetX !== undefined ? anchorX + anchor.labelOffsetX : undefined;
    const labelY =
      anchor.labelOffsetY !== undefined ? anchorY + anchor.labelOffsetY : undefined;

    results.push({
      id: anchor.id,
      anchorX,
      anchorY,
      ndcZ: scratchVec.z,
      visible,
      inViewport,
      labelX,
      labelY,
    });
  }

  return results;
}

/**
 * Synchronize the master ScrollTrigger track, spline camera rig, and 3D-to-2D callouts.
 */
export class ScrollExperienceController {
  private readonly camera: THREE.PerspectiveCamera;
  private readonly scrollProxyEl: HTMLElement;
  private readonly viewportStageEl: HTMLElement | null;
  private readonly onProgressUpdate?: (state: ScrollFrameState) => void;

  private readonly positionCurve: THREE.CatmullRomCurve3;
  private readonly lookAtCurve: THREE.CatmullRomCurve3;

  private masterTrigger: ScrollTrigger | null = null;
  private scrollProxyTween: gsap.core.Tween | null = null;
  private reducedMotionQuery: MediaQueryList | null = null;

  private viewportWidth: number;
  private viewportHeight: number;
  private cameraZMultiplier: number;
  private prefersReducedMotion: boolean;
  private readonly cameraOffset: CameraOffsetVector = { x: 0, y: 0, z: 0 };

  private targetPointerX = 0;
  private targetPointerY = 0;
  private smoothPointerX = 0;
  private smoothPointerY = 0;

  private uProgress = 0;
  private prevProgress = 0;
  private elapsedSeconds = 0;
  private lockedScrollY = 0;
  private isScrollLocked = false;
  private disposed = false;

  private readonly baseCamPos = new THREE.Vector3();
  private readonly baseLookAt = new THREE.Vector3();
  private readonly currentCamPos = new THREE.Vector3();
  private readonly currentLookAt = new THREE.Vector3();
  private readonly rightAxis = new THREE.Vector3();
  private readonly upAxis = new THREE.Vector3(0, 1, 0);
  private readonly viewDir = new THREE.Vector3();
  private readonly projectScratch = new THREE.Vector3();

  private readonly onPointerMoveBound: (ev: PointerEvent) => void;
  private readonly onPointerLeaveBound: () => void;
  private readonly onMotionChangeBound: (ev: MediaQueryListEvent) => void;

  public constructor(options: ScrollExperienceOptions) {
    this.camera = options.camera;
    this.onProgressUpdate = options.onProgressUpdate;
    this.cameraZMultiplier = options.cameraZMultiplier ?? 1.0;

    const proxySelector = options.scrollProxySelector ?? '.scroll-proxy';
    const stageSelector = options.viewportStageSelector ?? '.viewport-stage';
    const proxy = document.querySelector<HTMLElement>(proxySelector);
    if (!proxy) {
      throw new Error(`ScrollExperienceController: missing element "${proxySelector}"`);
    }
    this.scrollProxyEl = proxy;
    this.viewportStageEl = document.querySelector<HTMLElement>(stageSelector);

    this.viewportWidth = typeof window !== 'undefined' ? window.innerWidth : 1280;
    this.viewportHeight = typeof window !== 'undefined' ? window.innerHeight : 720;

    if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
      this.reducedMotionQuery = window.matchMedia('(prefers-reduced-motion: reduce)');
      this.prefersReducedMotion =
        options.prefersReducedMotion ?? this.reducedMotionQuery.matches;
    } else {
      this.prefersReducedMotion = Boolean(options.prefersReducedMotion);
    }

    this.positionCurve = new THREE.CatmullRomCurve3(
      DEFAULT_POSITION_POINTS.map((p) => p.clone()),
      false,
      'centripetal',
      0.5
    );
    this.lookAtCurve = new THREE.CatmullRomCurve3(
      DEFAULT_LOOKAT_POINTS.map((p) => p.clone()),
      false,
      'centripetal',
      0.5
    );

    this.onPointerMoveBound = (ev: PointerEvent) => {
      if (this.prefersReducedMotion || this.disposed) return;
      const w = Math.max(1, this.viewportWidth);
      const h = Math.max(1, this.viewportHeight);
      this.targetPointerX = clamp01(ev.clientX / w) * 2 - 1;
      this.targetPointerY = -(clamp01(ev.clientY / h) * 2 - 1);
    };

    this.onPointerLeaveBound = () => {
      this.targetPointerX = 0;
      this.targetPointerY = 0;
    };

    this.onMotionChangeBound = (ev: MediaQueryListEvent) => {
      this.prefersReducedMotion = ev.matches;
      this.rebuildScrollTrigger();
    };

    this.applyViewportArchitecture();
    this.initMasterScrollTrigger();
    this.bindInputEvents();

    // Place camera at initial waypoint immediately on frame zero.
    this.update(0, []);
  }

  private applyViewportArchitecture(): void {
    document.documentElement.style.overflowX = 'clip';
    this.scrollProxyEl.style.position = 'relative';
    this.scrollProxyEl.style.width = '100%';
    this.scrollProxyEl.style.height = '600vh';
    this.scrollProxyEl.style.pointerEvents = 'none';

    if (this.viewportStageEl) {
      // Pin with fixed positioning so overflow-x: clip cannot break scroll anchoring.
      this.viewportStageEl.style.position = 'fixed';
      this.viewportStageEl.style.inset = '0';
      this.viewportStageEl.style.width = '100vw';
      this.viewportStageEl.style.height = '100dvh';
      this.viewportStageEl.style.overflow = 'hidden';
    }
  }

  private initMasterScrollTrigger(): void {
    this.masterTrigger?.kill();
    this.masterTrigger = ScrollTrigger.create({
      trigger: this.scrollProxyEl,
      start: 'top top',
      end: 'bottom bottom',
      scrub: this.prefersReducedMotion ? false : 1.0,
      invalidateOnRefresh: true,
      onUpdate: (self) => {
        this.uProgress = clamp01(self.progress);
      },
    });
  }

  private rebuildScrollTrigger(): void {
    const preserved = this.uProgress;
    this.initMasterScrollTrigger();
    this.uProgress = preserved;
  }

  private bindInputEvents(): void {
    window.addEventListener('pointermove', this.onPointerMoveBound, { passive: true });
    window.addEventListener('pointerleave', this.onPointerLeaveBound, { passive: true });
    this.reducedMotionQuery?.addEventListener('change', this.onMotionChangeBound);
  }

  /**
   * Convert master progress [0..1] into spline curve parameter [0..1] with plateau dwells.
   */
  public mapProgressToSplineT(uProgress: number): number {
    const p = clamp01(uProgress);

    // Plateau 1 (0.00..0.22) -> t in [0.00..0.18]
    if (p <= 0.22) {
      return (p / 0.22) * 0.18;
    }
    // Dive 1 (0.22..0.25) -> t in [0.18..0.28]
    if (p < 0.25) {
      const k = smoothstep01(0.22, 0.25, p);
      return 0.18 + k * 0.1;
    }
    // Plateau 2 (0.25..0.47) -> t in [0.28..0.44]
    if (p <= 0.47) {
      return 0.28 + ((p - 0.25) / 0.22) * 0.16;
    }
    // Dive 2 (0.47..0.50) -> t in [0.44..0.58]
    if (p < 0.5) {
      const k = smoothstep01(0.47, 0.5, p);
      return 0.44 + k * 0.14;
    }
    // Plateau 3 (0.50..0.72) -> t in [0.58..0.74]
    if (p <= 0.72) {
      return 0.58 + ((p - 0.5) / 0.22) * 0.16;
    }
    // Dive 3 (0.72..0.75) -> t in [0.74..0.86]
    if (p < 0.75) {
      const k = smoothstep01(0.72, 0.75, p);
      return 0.74 + k * 0.12;
    }
    // Plateau 4 (0.75..1.00) -> t in [0.86..1.00]
    return 0.86 + ((p - 0.75) / 0.25) * 0.14;
  }

  public setViewportSize(width: number, height: number): void {
    this.viewportWidth = Math.max(1, width);
    this.viewportHeight = Math.max(1, height);
    ScrollTrigger.refresh();
  }

  public setCameraZMultiplier(zMult: number): void {
    if (Number.isFinite(zMult)) {
      this.cameraZMultiplier = Math.max(0.5, zMult);
    }
  }

  public setCameraOffsets(offsets: Partial<CameraOffsetVector>): void {
    if (offsets.x !== undefined && Number.isFinite(offsets.x)) this.cameraOffset.x = offsets.x;
    if (offsets.y !== undefined && Number.isFinite(offsets.y)) this.cameraOffset.y = offsets.y;
    if (offsets.z !== undefined && Number.isFinite(offsets.z)) this.cameraOffset.z = offsets.z;
  }

  public setCameraOffset(x: number, y: number, z: number): void {
    this.setCameraOffsets({ x, y, z });
  }

  public setScrollLocked(locked: boolean): void {
    if (this.isScrollLocked === locked) return;
    this.isScrollLocked = locked;

    if (locked) {
      this.lockedScrollY = window.scrollY || window.pageYOffset || 0;
      document.documentElement.style.overflow = 'hidden';
      this.masterTrigger?.disable(false);
    } else {
      document.documentElement.style.overflow = '';
      document.documentElement.style.overflowX = 'clip';
      this.masterTrigger?.enable(false);
      window.scrollTo({ top: this.lockedScrollY, behavior: 'auto' });
      ScrollTrigger.refresh();
    }
  }

  public scrollToWaypoint(waypointId: DeadHookWaypointId): void {
    const spec = DEADHOOK_WAYPOINTS.find((w) => w.id === waypointId);
    if (!spec) return;
    this.scrollToProgress(spec.center);
  }

  public scrollToProgress(targetProgress: number): void {
    if (this.disposed) return;
    const clamped = clamp01(targetProgress);
    const maxScroll = Math.max(1, this.scrollProxyEl.offsetHeight - window.innerHeight);
    const targetY = Math.round(maxScroll * clamped);

    this.scrollProxyTween?.kill();
    if (this.prefersReducedMotion) {
      window.scrollTo({ top: targetY, behavior: 'auto' });
      this.uProgress = clamped;
      return;
    }

    const proxyState = { y: window.scrollY || window.pageYOffset || 0 };
    this.scrollProxyTween = gsap.to(proxyState, {
      y: targetY,
      duration: 0.9,
      ease: 'power3.inOut',
      onUpdate: () => {
        window.scrollTo({ top: proxyState.y, behavior: 'auto' });
      },
    });
  }

  public getProgress(): number {
    return this.uProgress;
  }

  public update(
    dtSeconds: number,
    worldAnchors: readonly WorldAnchorTarget[] = []
  ): ScrollFrameState {
    const safeDt = Math.min(0.05, Math.max(0, dtSeconds));
    this.elapsedSeconds += safeDt;

    const p = this.uProgress;
    const splineT = this.mapProgressToSplineT(p);
    const activeWaypoint = resolveActiveWaypoint(p);
    const isTransitioning = activeWaypoint === null;

    // Sample centripetal spline position and look target.
    this.positionCurve.getPoint(splineT, this.baseCamPos);
    this.lookAtCurve.getPoint(splineT, this.baseLookAt);

    // Apply responsive Z distance pullback around current look target.
    const zMult = Math.max(0.5, this.cameraZMultiplier);
    if (Math.abs(zMult - 1.0) > 1e-4) {
      this.viewDir.subVectors(this.baseCamPos, this.baseLookAt);
      this.baseCamPos.copy(this.baseLookAt).addScaledVector(this.viewDir, zMult);
    }

    // Smooth mouse parallax in camera-right and world-up directions.
    const damp = 1 - Math.exp(-safeDt * 8.0);
    this.smoothPointerX += (this.targetPointerX - this.smoothPointerX) * damp;
    this.smoothPointerY += (this.targetPointerY - this.smoothPointerY) * damp;

    const motionMult = this.prefersReducedMotion || isTransitioning ? 0.0 : 1.0;
    const parallaxX = this.smoothPointerX * 0.42 * motionMult;
    const parallaxY = this.smoothPointerY * 0.24 * motionMult;
    const floatY = Math.sin(this.elapsedSeconds * 0.72) * 0.06 * motionMult;
    const floatX = Math.cos(this.elapsedSeconds * 0.48) * 0.04 * motionMult;

    this.viewDir.subVectors(this.baseLookAt, this.baseCamPos).normalize();
    this.rightAxis.crossVectors(this.viewDir, this.upAxis).normalize();

    this.currentCamPos
      .copy(this.baseCamPos)
      .addScaledVector(this.rightAxis, parallaxX + floatX)
      .addScaledVector(this.upAxis, parallaxY + floatY);

    this.currentCamPos.x += this.cameraOffset.x;
    this.currentCamPos.y += this.cameraOffset.y;
    this.currentCamPos.z += this.cameraOffset.z;

    this.currentLookAt.copy(this.baseLookAt);
    this.currentLookAt.x += this.cameraOffset.x * 0.5;
    this.currentLookAt.y += this.cameraOffset.y * 0.5;

    this.camera.position.copy(this.currentCamPos);
    this.camera.lookAt(this.currentLookAt);
    this.camera.updateMatrixWorld();

    // Measure scroll speed across gaps for LensTransitionShader intensity.
    const rawDelta = safeDt > 1e-4 ? Math.abs(p - this.prevProgress) / safeDt : 0;
    this.prevProgress = p;
    const plungeVelocity = Math.min(1, rawDelta * 1.4);

    let gapBell = 0;
    if (isTransitioning) {
      if (p > 0.22 && p < 0.25) gapBell = Math.sin(((p - 0.22) / 0.03) * Math.PI);
      else if (p > 0.47 && p < 0.5) gapBell = Math.sin(((p - 0.47) / 0.03) * Math.PI);
      else if (p > 0.72 && p < 0.75) gapBell = Math.sin(((p - 0.72) / 0.03) * Math.PI);
    }
    const plungeTransitionStrength = this.prefersReducedMotion
      ? 0
      : Math.min(1, Math.max(gapBell * 0.9, plungeVelocity * 0.35));

    const projectedAnchors = projectWorldAnchorsToScreen(
      this.camera,
      worldAnchors,
      this.viewportWidth,
      this.viewportHeight,
      activeWaypoint,
      isTransitioning,
      this.projectScratch
    );

    const frameState: ScrollFrameState = {
      uProgress: p,
      splineT,
      activeWaypoint,
      isTransitioning,
      plungeVelocity,
      plungeTransitionStrength,
      cameraPosition: this.currentCamPos.clone(),
      cameraLookAt: this.currentLookAt.clone(),
      projectedAnchors,
    };

    this.onProgressUpdate?.(frameState);
    return frameState;
  }

  public dispose(): void {
    if (this.disposed) return;
    this.disposed = true;

    this.scrollProxyTween?.kill();
    this.scrollProxyTween = null;

    this.masterTrigger?.kill();
    this.masterTrigger = null;

    if (this.isScrollLocked) {
      document.documentElement.style.overflow = '';
    }
    document.documentElement.style.overflowX = '';

    window.removeEventListener('pointermove', this.onPointerMoveBound);
    window.removeEventListener('pointerleave', this.onPointerLeaveBound);
    this.reducedMotionQuery?.removeEventListener('change', this.onMotionChangeBound);
  }
}

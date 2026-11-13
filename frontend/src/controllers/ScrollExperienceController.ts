// frontend/src/controllers/ScrollExperienceController.ts
import gsap from 'gsap';
import { ScrollTrigger } from 'gsap/ScrollTrigger';
import type { CompositorFrameInput } from './SceneCompositorController';

gsap.registerPlugin(ScrollTrigger);
ScrollTrigger.config({ ignoreMobileResize: true, limitCallbacks: true });

export type DeadHookWaypointId = 'wp-1' | 'wp-2' | 'wp-3' | 'wp-4';
export type LandingStageMode = 'part1' | 'transition' | 'part2';

export const PART2_CHANNELS_PROGRESS = 0.86;

export interface TelemetryPlateauSpec {
  readonly id: DeadHookWaypointId;
  readonly label: string;
  readonly min: number;
  readonly max: number;
  readonly center: number;
}

export interface ScrollFrameState {
  readonly uProgress: number;
  readonly activeWaypoint: DeadHookWaypointId | null;
  readonly stageMode: LandingStageMode;
  readonly isTransitioning: boolean;
  readonly compositorInput: CompositorFrameInput;
}

export interface ScrollExperienceOptions {
  readonly scrollProxySelector?: string;
  readonly scrollHeightVh?: number;
  readonly prefersReducedMotion?: boolean;
  readonly onProgressUpdate?: (state: ScrollFrameState) => void;
}

// Ranges lock to Part 1 animated hook callouts before transitioning to Part 2 social channels.
export const DEADHOOK_PLATEAUS: readonly TelemetryPlateauSpec[] = [
  { id: 'wp-1', label: 'Ingestion Buffer', min: 0.0, max: 0.14, center: 0.05 },
  { id: 'wp-2', label: 'HMAC Signature Lock', min: 0.14, max: 0.28, center: 0.21 },
  { id: 'wp-3', label: 'Downstream Proxy', min: 0.28, max: 0.42, center: 0.35 },
  { id: 'wp-4', label: 'DLQ Stasis', min: 0.42, max: 0.56, center: 0.49 },
] as const;

interface TimelineChannelState {
  part1Opacity: number;
  part1Scale: number;
  part2Opacity: number;
  part2Scale: number;
  holoOpacity: number;
  holoGlow: number;
  scrimStrength: number;
}

const SPRING_STIFFNESS = 110.0;
const SPRING_DAMPING = 18.5;
const SETTLE_EPSILON = 1e-4;

function clamp(val: number, min: number, max: number): number {
  if (!Number.isFinite(val)) return min;
  return Math.max(min, Math.min(max, val));
}

function clamp01(val: number): number {
  return clamp(val, 0, 1);
}

/** Resolve active Part 1 hook waypoint for scroll progress uProgress. */
export function resolveActivePlateau(uProgress: number): DeadHookWaypointId | null {
  const p = clamp01(uProgress);
  if (p >= 0.56) return null;
  for (const plateau of DEADHOOK_PLATEAUS) {
    if (p >= plateau.min && p < plateau.max) {
      return plateau.id;
    }
  }
  return 'wp-4';
}

/** Resolve stage phase across Part 1 Hook, Plunge Transition, and Part 2 Social Hologram. */
export function resolveStageMode(uProgress: number): LandingStageMode {
  const p = clamp01(uProgress);
  if (p < 0.56) return 'part1';
  if (p < 0.72) return 'transition';
  return 'part2';
}

/**
 * Drive ScrollTrigger over a 560vh runway and interpolate Part 1 to Part 2 frames.
 */
export class ScrollExperienceController {
  private readonly scrollProxyEl: HTMLElement;
  private readonly scrollHeightVh: number;
  private readonly onProgressUpdate?: (state: ScrollFrameState) => void;

  private readonly channels: TimelineChannelState = {
    part1Opacity: 1,
    part1Scale: 1,
    part2Opacity: 0,
    part2Scale: 1.08,
    holoOpacity: 0,
    holoGlow: 0.9,
    scrimStrength: 0.88,
  };

  private masterTimeline: gsap.core.Timeline | null = null;
  private masterTrigger: ScrollTrigger | null = null;
  private scrollProxyTween: gsap.core.Tween | null = null;
  private reducedMotionQuery: MediaQueryList | null = null;
  private coarsePointerQuery: MediaQueryList | null = null;

  private uProgress = 0;
  private targetPointerX = 0;
  private targetPointerY = 0;
  private posX = 0;
  private posY = 0;
  private velX = 0;
  private velY = 0;
  private tiltVelocityX = 0;
  private tiltVelocityY = 0;
  private lastSampledProgress = -1;
  private lastSampledPart1Opacity = -1;
  private lastSampledPart2Opacity = -1;
  private lastSampledHoloOpacity = -1;
  private lastSampledPart1Scale = -1;
  private lastSampledPart2Scale = -1;
  private channelsSettled = false;
  private dirty = true;

  private viewportWidth = 1280;
  private viewportHeight = 720;
  private lockedScrollY = 0;
  private isScrollLocked = false;
  private prefersReducedMotion: boolean;
  private isCoarsePointer: boolean;
  private disposed = false;

  private readonly onPointerMoveBound: (ev: PointerEvent) => void;
  private readonly onPointerLeaveBound: () => void;
  private readonly onMotionChangeBound: (ev: MediaQueryListEvent) => void;
  private readonly onPointerModeChangeBound: (ev: MediaQueryListEvent) => void;

  public constructor(options: ScrollExperienceOptions = {}) {
    const proxySelector = options.scrollProxySelector ?? '.scroll-proxy';
    const proxy = document.querySelector<HTMLElement>(proxySelector);
    if (!proxy) {
      throw new Error(`ScrollExperienceController: missing element "${proxySelector}"`);
    }

    this.scrollProxyEl = proxy;
    this.scrollHeightVh = Math.max(400, Math.min(600, options.scrollHeightVh ?? 560));
    this.onProgressUpdate = options.onProgressUpdate;

    if (typeof window !== 'undefined') {
      this.viewportWidth = Math.max(1, window.innerWidth);
      this.viewportHeight = Math.max(1, window.innerHeight);
    }

    if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
      this.reducedMotionQuery = window.matchMedia('(prefers-reduced-motion: reduce)');
      this.prefersReducedMotion = options.prefersReducedMotion ?? this.reducedMotionQuery.matches;
      this.coarsePointerQuery = window.matchMedia('(pointer: coarse)');
      this.isCoarsePointer = this.coarsePointerQuery.matches;
    } else {
      this.prefersReducedMotion = Boolean(options.prefersReducedMotion);
      this.isCoarsePointer = false;
    }

    this.onPointerMoveBound = (ev: PointerEvent) => {
      if (this.prefersReducedMotion || this.isCoarsePointer || this.disposed) return;
      this.targetPointerX = clamp01(ev.clientX / Math.max(1, this.viewportWidth)) * 2 - 1;
      this.targetPointerY = -(clamp01(ev.clientY / Math.max(1, this.viewportHeight)) * 2 - 1);
      this.markDirty();
    };

    this.onPointerLeaveBound = () => {
      this.targetPointerX = 0;
      this.targetPointerY = 0;
      this.markDirty();
    };

    this.onMotionChangeBound = (ev: MediaQueryListEvent) => {
      this.prefersReducedMotion = ev.matches;
      this.resetPointerSpring();
      this.markDirty();
      this.buildScrollTimeline();
    };

    this.onPointerModeChangeBound = (ev: MediaQueryListEvent) => {
      this.isCoarsePointer = ev.matches;
      if (ev.matches) {
        this.resetPointerSpring();
      }
      this.markDirty();
    };

    this.applyRunwayLayout();
    this.buildScrollTimeline();
    this.bindInputListeners();
  }

  private applyRunwayLayout(): void {
    document.documentElement.style.overflowX = 'clip';
    this.scrollProxyEl.style.position = 'relative';
    this.scrollProxyEl.style.width = '100%';
    this.scrollProxyEl.style.height = `${this.scrollHeightVh}vh`;
    this.scrollProxyEl.style.pointerEvents = 'none';
  }

  private buildScrollTimeline(): void {
    const preservedProgress = this.uProgress;
    this.masterTrigger?.kill();
    this.masterTimeline?.kill();

    const tl = gsap.timeline({ paused: true, defaults: { ease: 'none' } });

    // 0.00 -> 0.56: Tour 4 animated hook pipeline callouts with subtle organic scale drift.
    tl.to(this.channels, { part1Scale: 1.018, duration: 0.14 }, 0.0);
    tl.to(this.channels, { part1Scale: 1.032, duration: 0.14 }, 0.14);
    tl.to(this.channels, { part1Scale: 1.022, duration: 0.14 }, 0.28);
    tl.to(this.channels, { part1Scale: 1.04, duration: 0.14 }, 0.42);

    // 0.56 -> 0.68: Plunge transition from Part 1 Hook to Part 2 Social Hologram workshop.
    tl.to(
      this.channels,
      { part1Opacity: 0, part1Scale: 1.18, ease: 'power2.inOut', duration: 0.12 },
      0.56
    );
    tl.to(
      this.channels,
      { part2Opacity: 1, part2Scale: 1.0, ease: 'power2.out', duration: 0.12 },
      0.56
    );

    // 0.66 -> 0.75: Illuminate Layer 3 cyan hologram beam after Part 1 decoder pauses.
    tl.to(this.channels, { holoOpacity: 1, ease: 'power2.out', duration: 0.09 }, 0.66);

    // 0.75 -> 1.00: Subtle framing settle on Part 2 Social Hologram stage.
    tl.to(
      this.channels,
      { part2Scale: 1.02, scrimStrength: 0.94, holoGlow: 1.08, duration: 0.25 },
      0.75
    );

    // Anchor timeline length strictly to 1.00.
    tl.set({}, {}, 1.0);

    this.masterTimeline = tl;
    this.masterTrigger = ScrollTrigger.create({
      trigger: this.scrollProxyEl,
      start: 'top top',
      end: 'bottom bottom',
      scrub: this.prefersReducedMotion ? false : 0.85,
      animation: tl,
      invalidateOnRefresh: true,
      onUpdate: (self) => {
        this.uProgress = clamp01(self.progress);
        if (this.prefersReducedMotion) {
          tl.progress(this.uProgress);
        }
        this.markDirty();
        this.onProgressUpdate?.(this.buildState());
      },
    });

    tl.progress(preservedProgress);
    this.uProgress = preservedProgress;
    this.markDirty();
  }

  private bindInputListeners(): void {
    window.addEventListener('pointermove', this.onPointerMoveBound, { passive: true });
    window.addEventListener('pointerleave', this.onPointerLeaveBound, { passive: true });
    this.reducedMotionQuery?.addEventListener('change', this.onMotionChangeBound);
    this.coarsePointerQuery?.addEventListener('change', this.onPointerModeChangeBound);
  }

  private resetPointerSpring(): void {
    this.targetPointerX = 0;
    this.targetPointerY = 0;
    this.posX = 0;
    this.posY = 0;
    this.velX = 0;
    this.velY = 0;
    this.tiltVelocityX = 0;
    this.tiltVelocityY = 0;
  }

  public markDirty(): void {
    this.dirty = true;
    this.channelsSettled = false;
  }

  public isSettled(): boolean {
    if (this.dirty || !this.channelsSettled || this.scrollProxyTween?.isActive()) {
      return false;
    }
    if (this.prefersReducedMotion || this.isCoarsePointer) {
      return true;
    }
    return (
      Math.abs(this.targetPointerX - this.posX) < SETTLE_EPSILON &&
      Math.abs(this.targetPointerY - this.posY) < SETTLE_EPSILON &&
      Math.abs(this.velX) < SETTLE_EPSILON &&
      Math.abs(this.velY) < SETTLE_EPSILON
    );
  }

  public setViewportSize(width: number, height: number): void {
    this.viewportWidth = Math.max(1, width);
    this.viewportHeight = Math.max(1, height);
    ScrollTrigger.refresh();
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
    const spec = DEADHOOK_PLATEAUS.find((p) => p.id === waypointId);
    if (!spec) return;
    this.scrollToProgress(spec.center);
  }

  public scrollToPart2(): void {
    this.scrollToProgress(PART2_CHANNELS_PROGRESS);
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
      this.masterTimeline?.progress(clamped);
      this.markDirty();
      this.onProgressUpdate?.(this.buildState());
      return;
    }

    const proxy = { y: window.scrollY || window.pageYOffset || 0 };
    this.markDirty();
    this.scrollProxyTween = gsap.to(proxy, {
      y: targetY,
      duration: 0.9,
      ease: 'power3.inOut',
      onUpdate: () => {
        window.scrollTo({ top: proxy.y, behavior: 'auto' });
        this.markDirty();
      },
    });
  }

  public getProgress(): number {
    return this.uProgress;
  }

  public update(dtSeconds: number): ScrollFrameState {
    const safeDt = Math.min(0.05, Math.max(0, dtSeconds));
    const pointerActive = !this.prefersReducedMotion && !this.isCoarsePointer;

    if (!pointerActive) {
      this.posX = 0;
      this.posY = 0;
      this.velX = 0;
      this.velY = 0;
      this.tiltVelocityX = 0;
      this.tiltVelocityY = 0;
    } else if (safeDt > 0) {
      const ax = SPRING_STIFFNESS * (this.targetPointerX - this.posX) - SPRING_DAMPING * this.velX;
      const ay = SPRING_STIFFNESS * (this.targetPointerY - this.posY) - SPRING_DAMPING * this.velY;
      this.velX += ax * safeDt;
      this.velY += ay * safeDt;
      this.posX += this.velX * safeDt;
      this.posY += this.velY * safeDt;
      this.tiltVelocityX = clamp(this.velX * 0.35, -1.0, 1.0);
      this.tiltVelocityY = clamp(this.velY * 0.35, -1.0, 1.0);
    }

    const delta =
      Math.abs(this.uProgress - this.lastSampledProgress) +
      Math.abs(this.channels.part1Opacity - this.lastSampledPart1Opacity) +
      Math.abs(this.channels.part2Opacity - this.lastSampledPart2Opacity) +
      Math.abs(this.channels.holoOpacity - this.lastSampledHoloOpacity) +
      Math.abs(this.channels.part1Scale - this.lastSampledPart1Scale) +
      Math.abs(this.channels.part2Scale - this.lastSampledPart2Scale);

    this.lastSampledProgress = this.uProgress;
    this.lastSampledPart1Opacity = this.channels.part1Opacity;
    this.lastSampledPart2Opacity = this.channels.part2Opacity;
    this.lastSampledHoloOpacity = this.channels.holoOpacity;
    this.lastSampledPart1Scale = this.channels.part1Scale;
    this.lastSampledPart2Scale = this.channels.part2Scale;
    this.channelsSettled = delta < SETTLE_EPSILON;
    this.dirty = false;

    return this.buildState();
  }

  private buildState(): ScrollFrameState {
    const activeWaypoint = resolveActivePlateau(this.uProgress);
    const stageMode = resolveStageMode(this.uProgress);
    const isTransitioning = stageMode === 'transition';
    const shutterBoost = Math.sin(clamp01((this.uProgress - 0.56) / 0.16) * Math.PI);

    return {
      uProgress: this.uProgress,
      activeWaypoint,
      stageMode,
      isTransitioning,
      compositorInput: {
        uProgress: this.uProgress,
        part1Opacity: this.channels.part1Opacity,
        part1Scale: this.channels.part1Scale,
        part2Opacity: this.channels.part2Opacity,
        part2Scale: this.channels.part2Scale,
        holoOpacity: this.channels.holoOpacity,
        holoGlow: this.channels.holoGlow,
        scrimStrength: this.channels.scrimStrength,
        parallaxX: this.posX,
        parallaxY: this.posY,
        tiltVelocityX: this.tiltVelocityX,
        tiltVelocityY: this.tiltVelocityY,
        shutterBoost,
      },
    };
  }

  public dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.scrollProxyTween?.kill();
    this.masterTrigger?.kill();
    this.masterTimeline?.kill();
    if (this.isScrollLocked) {
      document.documentElement.style.overflow = '';
    }
    document.documentElement.style.overflowX = '';
    window.removeEventListener('pointermove', this.onPointerMoveBound);
    window.removeEventListener('pointerleave', this.onPointerLeaveBound);
    this.reducedMotionQuery?.removeEventListener('change', this.onMotionChangeBound);
    this.coarsePointerQuery?.removeEventListener('change', this.onPointerModeChangeBound);
  }
}

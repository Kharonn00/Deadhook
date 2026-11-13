// frontend/src/controllers/SceneMediaCoordinator.ts
import {
  DEFAULT_HOLOGRAM_CALIBRATION,
  applyHologramCalibrationCssVars,
  resolveSceneAssetConfig,
  type SceneAssetConfig,
} from '../config/sceneAssets';
import { MultiAssetPreloader } from '../preload/MultiAssetPreloader';
import { detectInitialFallbackTrigger } from '../renderers/CanvasCompositeRenderer';
import { HoloNanoSwarmRenderer } from '../renderers/HoloNanoSwarmRenderer';
import { AmbientAudioController } from '../utils/AmbientAudio';
import { TwoStageHudController } from '../ui/TwoStageHudController';
import { SceneCompositorController } from './SceneCompositorController';
import { ScrollExperienceController } from './ScrollExperienceController';
import type { AlignmentDebugOverlay } from '../debug/AlignmentDebugOverlay';

/**
 * Coordinate preloader, scroll choreography, video compositor, HUD, audio, and debug overlay.
 */
export class SceneMediaCoordinator {
  private readonly abortController = new AbortController();
  private readonly audio = new AmbientAudioController();
  private readonly assetConfig: SceneAssetConfig;
  private readonly frameEl: HTMLElement;
  private readonly stageEl: HTMLElement;

  private readonly compositor: SceneCompositorController;
  private readonly scrollController: ScrollExperienceController;
  private readonly hud: TwoStageHudController;
  private readonly preloader: MultiAssetPreloader;
  private readonly holoSlotEl: HTMLElement | null;
  private readonly holoSwarm: HoloNanoSwarmRenderer | null = null;

  private debugOverlay: AlignmentDebugOverlay | null = null;
  private resizeObserver: ResizeObserver | null = null;
  private motionQuery: MediaQueryList | null = null;

  private rafId: number | null = null;
  private lastTickMs = 0;
  private dossierOpen = false;
  private reducedMotion = false;
  private cloudsWarmed = false;
  private disposed = false;

  public constructor() {
    const stageEl = document.querySelector<HTMLElement>('.viewport-stage');
    const frameEl = document.querySelector<HTMLElement>('.scene-composition-frame');
    if (!stageEl || !frameEl) {
      throw new Error('SceneMediaCoordinator: missing viewport stage or composition frame');
    }
    this.stageEl = stageEl;
    this.frameEl = frameEl;
    this.holoSlotEl = document.querySelector<HTMLElement>('#dh-hologram-slot');

    this.assetConfig = resolveSceneAssetConfig(this.frameEl);
    applyHologramCalibrationCssVars(this.frameEl, DEFAULT_HOLOGRAM_CALIBRATION);

    this.motionQuery =
      typeof window.matchMedia === 'function'
        ? window.matchMedia('(prefers-reduced-motion: reduce)')
        : null;
    this.reducedMotion = this.motionQuery?.matches ?? false;

    const isMobile =
      window.innerWidth <= 768 || /iP(hone|ad|od)|Android/i.test(navigator.userAgent);

    const swarmCanvas = document.querySelector<HTMLCanvasElement>('#dh-part2-holo-swarm');
    if (swarmCanvas) {
      this.holoSwarm = new HoloNanoSwarmRenderer(swarmCanvas, isMobile);
      this.holoSwarm.setReducedMotion(this.reducedMotion);
    }

    this.compositor = new SceneCompositorController({
      stageSelector: '.viewport-stage',
      frameSelector: '.scene-composition-frame',
      hologramStartSec: this.assetConfig.hologramStartSec,
      blendMode: DEFAULT_HOLOGRAM_CALIBRATION.blendMode,
    });

    if (this.holoSwarm) {
      this.compositor.setHoloSwarmSource(
        this.holoSwarm.getCanvas(),
        () => this.holoSwarm?.getDesiredVideoMix() ?? 1
      );
    }

    this.hud = new TwoStageHudController({
      onSelectWaypoint: (waypointId) => {
        this.scrollController.scrollToWaypoint(waypointId);
        this.wakeLoop();
      },
      onSelectPart2: () => {
        this.holoSwarm?.warmClouds();
        this.cloudsWarmed = true;
        this.scrollController.scrollToPart2();
        this.wakeLoop();
      },
      onSocialChannelChange: (channelId) => {
        this.holoSwarm?.setTargetLogo(channelId);
        this.wakeLoop();
      },
      onDossierToggle: (open) => {
        this.dossierOpen = open;
        this.scrollController.setScrollLocked(open);
        this.compositor.setPausedByOverlay(open);
        if (open) {
          this.stopLoop();
        } else {
          this.syncFrameOnce();
          this.wakeLoop();
        }
      },
    });

    this.scrollController = new ScrollExperienceController({
      scrollProxySelector: '.scroll-proxy',
      scrollHeightVh: 560,
      prefersReducedMotion: this.reducedMotion,
      onProgressUpdate: (state) => {
        if (!this.cloudsWarmed && state.uProgress >= 0.45 && this.holoSwarm) {
          this.holoSwarm.warmClouds();
          this.cloudsWarmed = true;
        }
        this.wakeLoop();
      },
    });

    const part1PosterImg = this.requireEl<HTMLImageElement>('#dh-part1-poster');
    const part1Video = this.requireEl<HTMLVideoElement>('#dh-part1-video');
    const part2BaseImg = this.requireEl<HTMLImageElement>('#dh-part2-base');
    const part2BgVideo = this.requireEl<HTMLVideoElement>('#dh-part2-bg-video');
    const part2HoloVideo = this.requireEl<HTMLVideoElement>('#dh-part2-holo-video');

    this.preloader = new MultiAssetPreloader({
      config: this.assetConfig,
      elements: {
        part1PosterImg,
        part1Video,
        part2BaseImg,
        part2BgVideo,
        part2HoloVideo,
      },
      isMobile,
      onSetScrollLocked: (locked) => {
        this.scrollController.setScrollLocked(locked);
      },
    });

    this.bindControls();
    this.observeEnvironment();
    this.syncViewportSize();
    this.syncFrameOnce();
  }

  private requireEl<T extends HTMLElement>(selector: string): T {
    const el = document.querySelector<T>(selector);
    if (!el) {
      throw new Error(`SceneMediaCoordinator: missing required element "${selector}"`);
    }
    return el;
  }

  /** Start preloading assets, launch the frame loop, and check optional debug mode. */
  public async start(): Promise<void> {
    if (this.disposed) return;

    const preloadPromise = this.preloader.preloadAll();
    const debugPromise = this.maybeInitDebugOverlay();

    this.wakeLoop();
    await Promise.all([preloadPromise, debugPromise]);
    if (!this.disposed) {
      this.syncFrameOnce();
      this.wakeLoop();
    }
  }

  private async maybeInitDebugOverlay(): Promise<void> {
    const params = new URLSearchParams(window.location.search);
    if (params.get('debug') !== 'true') return;

    const { AlignmentDebugOverlay } = await import('../debug/AlignmentDebugOverlay');
    if (this.disposed) return;

    this.debugOverlay = new AlignmentDebugOverlay({
      frameEl: this.frameEl,
      initialCalibration: DEFAULT_HOLOGRAM_CALIBRATION,
      onRenderModeSelect: (mode) => {
        if (mode === 'auto') {
          const fallback = detectInitialFallbackTrigger();
          this.compositor.setRenderMode(fallback === 'none' ? 'dom' : 'canvas', fallback);
        } else {
          this.compositor.setRenderMode(mode, 'none');
        }
      },
    });
  }

  private bindControls(): void {
    const signal = this.abortController.signal;

    const soundBtn = document.querySelector<HTMLButtonElement>('#dh-sound-toggle');
    if (soundBtn) {
      soundBtn.addEventListener(
        'click',
        () => {
          const enabled = this.audio.toggle();
          const label = enabled ? 'Audio: On' : 'Audio: Off';
          soundBtn.setAttribute('aria-pressed', enabled ? 'true' : 'false');
          soundBtn.setAttribute('aria-label', label);
          const labelEl = soundBtn.querySelector<HTMLElement>('.dh-sound-label');
          if (labelEl) {
            labelEl.textContent = label;
          } else {
            soundBtn.textContent = label;
          }
        },
        { signal }
      );
    }

    const wakeOnInput = () => {
      this.scrollController.markDirty();
      this.wakeLoop();
    };
    window.addEventListener('scroll', wakeOnInput, { passive: true, signal });
    window.addEventListener('pointermove', wakeOnInput, { passive: true, signal });

    document.addEventListener(
      'visibilitychange',
      () => {
        if (document.hidden) {
          this.stopLoop();
        } else {
          this.scrollController.markDirty();
          this.syncFrameOnce();
          this.wakeLoop();
        }
      },
      { signal }
    );

    window.addEventListener(
      'pagehide',
      () => {
        this.dispose();
      },
      { once: true, signal }
    );
  }

  private observeEnvironment(): void {
    const signal = this.abortController.signal;

    const handleMotionChange = (evt: MediaQueryListEvent) => {
      this.reducedMotion = evt.matches;
      this.hud.setReducedMotion(evt.matches);
      this.compositor.setReducedMotion(evt.matches);
      this.holoSwarm?.setReducedMotion(evt.matches);
      if (evt.matches) {
        this.stopLoop();
        this.syncFrameOnce();
      } else {
        this.scrollController.markDirty();
        this.wakeLoop();
      }
    };
    this.motionQuery?.addEventListener('change', handleMotionChange, { signal });

    if (typeof ResizeObserver === 'function') {
      this.resizeObserver = new ResizeObserver(() => {
        this.syncViewportSize();
        this.scrollController.markDirty();
        this.syncFrameOnce();
        this.wakeLoop();
      });
      this.resizeObserver.observe(this.stageEl);
    } else {
      window.addEventListener(
        'resize',
        () => {
          this.syncViewportSize();
          this.scrollController.markDirty();
          this.syncFrameOnce();
          this.wakeLoop();
        },
        { passive: true, signal }
      );
    }
  }

  private syncViewportSize(): void {
    const w = Math.max(1, this.stageEl.clientWidth || window.innerWidth);
    const h = Math.max(1, this.stageEl.clientHeight || window.innerHeight);
    this.scrollController.setViewportSize(w, h);
    this.compositor.syncFrameGeometry();

    if (this.holoSwarm) {
      const slotW =
        this.holoSlotEl && this.holoSlotEl.clientWidth > 20
          ? this.holoSlotEl.clientWidth
          : Math.max(240, Math.round(this.frameEl.clientWidth * 0.248));
      const slotH =
        this.holoSlotEl && this.holoSlotEl.clientHeight > 20
          ? this.holoSlotEl.clientHeight
          : Math.max(320, Math.round(this.frameEl.clientHeight * 0.58));
      this.holoSwarm.syncSize(slotW, slotH);
    }
  }

  private syncFrameOnce(): void {
    if (this.disposed) return;
    const state = this.scrollController.update(0.016);
    if (!this.cloudsWarmed && state.uProgress >= 0.45 && this.holoSwarm) {
      this.holoSwarm.warmClouds();
      this.cloudsWarmed = true;
    }
    if (this.holoSwarm && (state.uProgress >= 0.55 || this.holoSwarm.isActive())) {
      this.holoSwarm.stepAndRender(0.016, {
        parallaxX: state.compositorInput.parallaxX,
        parallaxY: state.compositorInput.parallaxY,
        stageOpacity: state.compositorInput.part2Opacity * state.compositorInput.holoOpacity,
      });
    }
    this.compositor.tickFrame(0.016, state.compositorInput);
    this.hud.update(state);
  }

  private wakeLoop(): void {
    if (this.disposed || this.rafId !== null || this.dossierOpen || document.hidden) {
      return;
    }
    if (this.reducedMotion) {
      // Reduced motion runs no continuous loop. Paint one frame per input event.
      this.syncFrameOnce();
      return;
    }
    this.lastTickMs = performance.now();

    const tick = (nowMs: number) => {
      this.rafId = null;
      if (this.disposed || this.dossierOpen || this.reducedMotion || document.hidden) return;

      const dtSec = Math.min(0.05, Math.max(0, (nowMs - this.lastTickMs) * 0.001));
      this.lastTickMs = nowMs;

      const state = this.scrollController.update(dtSec);
      if (!this.cloudsWarmed && state.uProgress >= 0.45 && this.holoSwarm) {
        this.holoSwarm.warmClouds();
        this.cloudsWarmed = true;
      }
      if (this.holoSwarm && (state.uProgress >= 0.55 || this.holoSwarm.isActive())) {
        this.holoSwarm.stepAndRender(dtSec, {
          parallaxX: state.compositorInput.parallaxX,
          parallaxY: state.compositorInput.parallaxY,
          stageOpacity: state.compositorInput.part2Opacity * state.compositorInput.holoOpacity,
        });
      }
      this.compositor.tickFrame(dtSec, state.compositorInput);
      this.hud.update(state);

      const swarmBusy = this.holoSwarm?.isActive() ?? false;
      if (!this.scrollController.isSettled() || swarmBusy) {
        this.rafId = window.requestAnimationFrame(tick);
      }
    };

    this.rafId = window.requestAnimationFrame(tick);
  }

  private stopLoop(): void {
    if (this.rafId !== null) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
  }

  public dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.stopLoop();
    this.abortController.abort();
    this.resizeObserver?.disconnect();
    this.resizeObserver = null;
    this.debugOverlay?.dispose();
    this.debugOverlay = null;
    this.preloader.dispose();
    this.hud.dispose();
    this.scrollController.dispose();
    this.compositor.dispose();
    this.holoSwarm?.dispose();
    this.audio.dispose();

    document.querySelectorAll<HTMLVideoElement>('#dh-composition-frame video').forEach((v) => {
      v.pause();
      v.removeAttribute('src');
      v.load();
    });
  }
}

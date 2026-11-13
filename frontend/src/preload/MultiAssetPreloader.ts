// frontend/src/preload/MultiAssetPreloader.ts
import type { SceneAssetConfig } from '../config/sceneAssets';
import { awaitHeroFrameReady } from '../renderers/CanvasCompositeRenderer';

export type PreloadGroupId = 'part1Hero' | 'part2Base' | 'part2Bg' | 'part2Holo';
export type AssetReadinessStatus = 'pending' | 'ready' | 'degraded' | 'deferred' | 'error';

export interface PreloadReport {
  readonly status: 'ready' | 'degraded';
  readonly elapsedMs: number;
  readonly groupStatus: Readonly<Record<PreloadGroupId, AssetReadinessStatus>>;
}

export interface PreloaderMediaElements {
  readonly part1PosterImg: HTMLImageElement;
  readonly part1Video: HTMLVideoElement;
  readonly part2BaseImg: HTMLImageElement;
  readonly part2BgVideo: HTMLVideoElement;
  readonly part2HoloVideo: HTMLVideoElement;
}

export interface MultiAssetPreloaderOptions {
  readonly config: SceneAssetConfig;
  readonly elements: PreloaderMediaElements;
  readonly isMobile?: boolean;
  readonly softVideoTimeoutMs?: number;
  readonly hardTimeoutMs?: number;
  readonly onProgress?: (pct01: number) => void;
  readonly onSetScrollLocked?: (locked: boolean) => void;
}

interface NetworkInformationLike {
  readonly saveData?: boolean;
}

const GROUP_WEIGHTS: Readonly<Record<PreloadGroupId, number>> = {
  part1Hero: 0.35,
  part2Base: 0.25,
  part2Bg: 0.2,
  part2Holo: 0.2,
};

/**
 * Load poster images and bounded hero video state before unlocking page scroll.
 */
export class MultiAssetPreloader {
  private readonly options: MultiAssetPreloaderOptions;
  private readonly abortController = new AbortController();
  private readonly timerIds = new Set<number>();
  private readonly deferredVideos: HTMLVideoElement[] = [];

  private readonly elPreloader: HTMLElement | null;
  private readonly elFill: HTMLElement | null;
  private readonly elPct: HTMLElement | null;

  private readonly groupProgress: Record<PreloadGroupId, number> = {
    part1Hero: 0,
    part2Base: 0,
    part2Bg: 0,
    part2Holo: 0,
  };

  private readonly groupStatus: Record<PreloadGroupId, AssetReadinessStatus> = {
    part1Hero: 'pending',
    part2Base: 'pending',
    part2Bg: 'pending',
    part2Holo: 'pending',
  };

  private maxProgress01 = 0;
  private scrollLockedByPreloader = false;
  private disposed = false;

  public constructor(options: MultiAssetPreloaderOptions) {
    this.options = options;
    this.elPreloader = document.querySelector<HTMLElement>('#dh-preloader');
    this.elFill = document.querySelector<HTMLElement>('#dh-preloader-fill');
    this.elPct = document.querySelector<HTMLElement>('#dh-preloader-pct');
  }

  /** Lock document scroll while assets initialize. */
  public lockScroll(): void {
    if (this.disposed || this.scrollLockedByPreloader) return;
    this.scrollLockedByPreloader = true;
    document.documentElement.classList.add('dh-scroll-locked');
    document.documentElement.style.overflow = 'hidden';
    this.options.onSetScrollLocked?.(true);
  }

  /** Restore scroll access and fade out #dh-preloader. */
  public unlockScrollAndReveal(): void {
    if (this.disposed) return;

    if (this.scrollLockedByPreloader) {
      this.scrollLockedByPreloader = false;
      document.documentElement.classList.remove('dh-scroll-locked');
      document.documentElement.style.overflow = '';
      document.documentElement.style.overflowX = 'clip';
      this.options.onSetScrollLocked?.(false);
    }

    if (this.elPreloader) {
      this.elPreloader.classList.add('dh-is-hidden');
      this.elPreloader.setAttribute('aria-hidden', 'true');
    }
  }

  /** Preload critical frame-0 images and videos with iOS deadlock guards. */
  public async preloadAll(): Promise<PreloadReport> {
    const startMs = performance.now();
    this.lockScroll();
    this.emitProgress(0.03);

    const { config, elements } = this.options;
    const constrained = this.isConstrainedDevice();
    const softTimeout = this.options.softVideoTimeoutMs ?? (constrained ? 1800 : 4200);
    const hardTimeout = this.options.hardTimeoutMs ?? (constrained ? 2600 : 6200);

    // Harden mobile decoder attributes before loading any video URL.
    this.configureVideo(elements.part1Video, true);
    this.configureVideo(elements.part2BgVideo, !constrained);
    this.configureVideo(elements.part2HoloVideo, !constrained);

    let posterRatio = 0;
    let part1VidRatio = 0;
    const syncPart1Weight = () => {
      this.groupProgress.part1Hero = posterRatio * 0.4 + part1VidRatio * 0.6;
      this.recomputeTotalProgress();
    };

    const p1Poster = this.loadImage(
      elements.part1PosterImg,
      config.part1Poster,
      hardTimeout,
      (ratio) => {
        posterRatio = ratio;
        syncPart1Weight();
      }
    );

    const p2Base = this.loadImage(
      elements.part2BaseImg,
      config.part2BaseImage,
      hardTimeout,
      (ratio) => {
        this.groupProgress.part2Base = ratio;
        this.recomputeTotalProgress();
      }
    );

    const p1Video = this.loadHeroVideo(
      elements.part1Video,
      config.part1Video,
      constrained ? 1800 : softTimeout,
      (ratio) => {
        part1VidRatio = ratio;
        syncPart1Weight();
      }
    );

    // Preload Part 2 videos eagerly on desktop, metadata-first on mobile to protect <= 2 decoder cap.
    const p2Bg = constrained
      ? this.loadVideoMetadataOnly(elements.part2BgVideo, config.part2BgVideo, 0, softTimeout, (r) => {
          this.groupProgress.part2Bg = r;
          this.recomputeTotalProgress();
        })
      : this.loadVideoBuffered(
          elements.part2BgVideo,
          config.part2BgVideo,
          0,
          softTimeout,
          hardTimeout,
          (r) => {
            this.groupProgress.part2Bg = r;
            this.recomputeTotalProgress();
          }
        );

    const p2Holo = constrained
      ? this.loadVideoMetadataOnly(
          elements.part2HoloVideo,
          config.part2HologramVideo,
          config.hologramStartSec,
          softTimeout,
          (r) => {
            this.groupProgress.part2Holo = r;
            this.recomputeTotalProgress();
          }
        )
      : this.loadVideoBuffered(
          elements.part2HoloVideo,
          config.part2HologramVideo,
          config.hologramStartSec,
          softTimeout,
          hardTimeout,
          (r) => {
            this.groupProgress.part2Holo = r;
            this.recomputeTotalProgress();
          }
        );

    const [posterStatus, baseStatus, heroVidStatus, bgStatus, holoStatus] = await Promise.all([
      p1Poster,
      p2Base,
      p1Video,
      p2Bg,
      p2Holo,
    ]);

    this.groupStatus.part1Hero =
      posterStatus === 'ready' && heroVidStatus === 'ready'
        ? 'ready'
        : this.combineStatus(posterStatus, heroVidStatus);
    this.groupStatus.part2Base = baseStatus;
    this.groupStatus.part2Bg = bgStatus;
    this.groupStatus.part2Holo = holoStatus;

    if (this.deferredVideos.length > 0) {
      this.bindDeferredGestureResume();
    }

    this.emitProgress(1.0);
    await this.sleepBounded(120);

    if (!this.disposed) {
      this.unlockScrollAndReveal();
    }

    const anyDegraded = Object.values(this.groupStatus).some((s) => s !== 'ready');
    return {
      status: anyDegraded ? 'degraded' : 'ready',
      elapsedMs: Math.round(performance.now() - startMs),
      groupStatus: { ...this.groupStatus },
    };
  }

  private configureVideo(video: HTMLVideoElement, eagerPreload: boolean): void {
    video.muted = true;
    video.defaultMuted = true;
    video.playsInline = true;
    video.loop = true;
    video.disablePictureInPicture = true;
    video.disableRemotePlayback = true;
    video.setAttribute('muted', '');
    video.setAttribute('playsinline', '');
    video.setAttribute('webkit-playsinline', '');
    video.setAttribute('controlsList', 'nodownload nofullscreen noremoteplayback');
    video.preload = eagerPreload ? 'auto' : 'metadata';
  }

  private combineStatus(a: AssetReadinessStatus, b: AssetReadinessStatus): AssetReadinessStatus {
    if (a === 'error' || b === 'error') return 'error';
    if (a === 'deferred' || b === 'deferred') return 'deferred';
    return 'degraded';
  }

  private isConstrainedDevice(): boolean {
    if (this.options.isMobile) return true;
    if (typeof navigator === 'undefined') return false;
    const nav = navigator as Navigator & { connection?: NetworkInformationLike };
    if (nav.connection?.saveData) return true;
    return /iP(hone|ad|od)|Android/i.test(navigator.userAgent);
  }

  private recomputeTotalProgress(): void {
    const weighted =
      this.groupProgress.part1Hero * GROUP_WEIGHTS.part1Hero +
      this.groupProgress.part2Base * GROUP_WEIGHTS.part2Base +
      this.groupProgress.part2Bg * GROUP_WEIGHTS.part2Bg +
      this.groupProgress.part2Holo * GROUP_WEIGHTS.part2Holo;
    this.emitProgress(Math.min(0.99, Math.max(0.03, weighted)));
  }

  private emitProgress(pct01: number): void {
    if (this.disposed) return;
    const clamped = Math.min(1, Math.max(0, pct01));
    if (clamped < this.maxProgress01) return;
    this.maxProgress01 = clamped;

    const pctInt = Math.round(clamped * 100);
    if (this.elPct) {
      this.elPct.textContent = `${String(pctInt).padStart(3, '0')}%`;
    }
    if (this.elFill) {
      this.elFill.style.transform = `scaleX(${clamped.toFixed(4)})`;
    }
    this.options.onProgress?.(clamped);
  }

  private loadImage(
    img: HTMLImageElement,
    src: string,
    hardTimeoutMs: number,
    onRatio: (ratio: number) => void
  ): Promise<AssetReadinessStatus> {
    if (this.disposed) return Promise.resolve('deferred');

    return new Promise((resolve) => {
      let settled = false;
      const localAbort = new AbortController();
      const finish = (status: AssetReadinessStatus) => {
        if (settled) return;
        settled = true;
        localAbort.abort();
        onRatio(1);
        resolve(status);
      };

      const onAbort = () => finish('deferred');
      this.abortController.signal.addEventListener('abort', onAbort, { once: true });
      localAbort.signal.addEventListener(
        'abort',
        () => this.abortController.signal.removeEventListener('abort', onAbort),
        { once: true }
      );

      const timerId = window.setTimeout(() => {
        this.timerIds.delete(timerId);
        finish('deferred');
      }, hardTimeoutMs);
      this.timerIds.add(timerId);

      const clearHardTimer = () => {
        if (this.timerIds.has(timerId)) {
          window.clearTimeout(timerId);
          this.timerIds.delete(timerId);
        }
      };

      const decodeAndFinish = () => {
        clearHardTimer();
        if (img.naturalWidth <= 0) {
          finish('error');
          return;
        }
        onRatio(0.8);
        if (typeof img.decode === 'function') {
          void img
            .decode()
            .then(() => finish('ready'))
            .catch(() => finish('degraded'));
        } else {
          finish('ready');
        }
      };

      img.decoding = 'async';
      img.loading = 'eager';
      if (img.getAttribute('src') !== src) {
        img.src = src;
      }

      if (img.complete) {
        decodeAndFinish();
        return;
      }

      img.addEventListener('load', decodeAndFinish, { once: true, signal: localAbort.signal });
      img.addEventListener(
        'error',
        () => {
          clearHardTimer();
          finish('error');
        },
        { once: true, signal: localAbort.signal }
      );
    });
  }

  private async loadHeroVideo(
    video: HTMLVideoElement,
    src: string,
    timeoutMs: number,
    onRatio: (ratio: number) => void
  ): Promise<AssetReadinessStatus> {
    if (this.disposed) return 'deferred';
    if (video.getAttribute('src') !== src) {
      video.src = src;
      video.load();
    }
    onRatio(0.35);
    const result = await awaitHeroFrameReady(video, timeoutMs);
    onRatio(1);
    if (result === 'error') return 'error';
    if (result === 'timeout') {
      this.deferredVideos.push(video);
      return 'deferred';
    }
    return 'ready';
  }

  private loadVideoMetadataOnly(
    video: HTMLVideoElement,
    src: string,
    startSec: number,
    timeoutMs: number,
    onRatio: (ratio: number) => void
  ): Promise<AssetReadinessStatus> {
    if (this.disposed) return Promise.resolve('deferred');

    if (video.getAttribute('src') !== src) {
      video.src = src;
      video.load();
    }

    if (video.readyState >= HTMLMediaElement.HAVE_METADATA) {
      if (startSec > 0 && video.currentTime < startSec) {
        video.currentTime = startSec;
      }
      onRatio(1);
      return Promise.resolve('ready');
    }

    return new Promise((resolve) => {
      let settled = false;
      const finish = (status: AssetReadinessStatus) => {
        if (settled) return;
        settled = true;
        window.clearTimeout(timerId);
        video.removeEventListener('loadedmetadata', onMeta);
        video.removeEventListener('error', onErr);
        onRatio(1);
        resolve(status);
      };

      const onMeta = () => {
        if (startSec > 0) {
          try {
            video.currentTime = Math.min(startSec, Math.max(0, (video.duration || startSec) - 0.1));
          } catch {
            // Ignore unseekable stream state before playback starts.
          }
        }
        finish('ready');
      };
      const onErr = () => finish('error');
      const timerId = window.setTimeout(() => {
        this.timerIds.delete(timerId);
        this.deferredVideos.push(video);
        finish('deferred');
      }, timeoutMs);
      this.timerIds.add(timerId);

      video.addEventListener('loadedmetadata', onMeta, { once: true });
      video.addEventListener('error', onErr, { once: true });
    });
  }

  private loadVideoBuffered(
    video: HTMLVideoElement,
    src: string,
    startSec: number,
    softTimeoutMs: number,
    hardTimeoutMs: number,
    onRatio: (ratio: number) => void
  ): Promise<AssetReadinessStatus> {
    if (this.disposed) return Promise.resolve('deferred');

    return new Promise((resolve) => {
      let settled = false;
      let seekRequested = startSec <= 0;
      let seekCompleted = startSec <= 0;
      const localAbort = new AbortController();

      const softTimerId = window.setTimeout(() => {
        this.timerIds.delete(softTimerId);
        if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA && seekCompleted) {
          finish('degraded');
        }
      }, softTimeoutMs);

      const hardTimerId = window.setTimeout(() => {
        this.timerIds.delete(hardTimerId);
        if (video.readyState < HTMLMediaElement.HAVE_CURRENT_DATA) {
          this.deferredVideos.push(video);
          finish('deferred');
        } else {
          finish('degraded');
        }
      }, hardTimeoutMs);

      this.timerIds.add(softTimerId);
      this.timerIds.add(hardTimerId);

      const clearTimers = () => {
        for (const id of [softTimerId, hardTimerId]) {
          if (this.timerIds.has(id)) {
            window.clearTimeout(id);
            this.timerIds.delete(id);
          }
        }
      };

      const finish = (status: AssetReadinessStatus) => {
        if (settled) return;
        settled = true;
        clearTimers();
        localAbort.abort();
        onRatio(1);
        resolve(status);
      };

      const onAbort = () => finish('deferred');
      this.abortController.signal.addEventListener('abort', onAbort, { once: true });
      localAbort.signal.addEventListener(
        'abort',
        () => this.abortController.signal.removeEventListener('abort', onAbort),
        { once: true }
      );

      const evaluate = () => {
        if (settled) return;
        if (!seekRequested && video.readyState >= HTMLMediaElement.HAVE_METADATA) {
          seekRequested = true;
          const dur = Number.isFinite(video.duration) && video.duration > 0 ? video.duration : Infinity;
          try {
            video.currentTime = Math.min(startSec, Math.max(0, dur - 0.1));
          } catch {
            seekCompleted = true;
          }
        }

        const stateScore = Math.min(0.85, (video.readyState / 4) * 0.85);
        onRatio(Math.max(stateScore, 0.25));

        if (video.readyState >= HTMLMediaElement.HAVE_FUTURE_DATA && seekCompleted) {
          finish('ready');
        }
      };

      for (const evt of ['loadedmetadata', 'loadeddata', 'canplay', 'progress'] as const) {
        video.addEventListener(evt, evaluate, { passive: true, signal: localAbort.signal });
      }

      if (!seekCompleted) {
        video.addEventListener(
          'seeked',
          () => {
            seekCompleted = true;
            evaluate();
          },
          { once: true, signal: localAbort.signal }
        );
      }

      video.addEventListener('error', () => finish('error'), {
        once: true,
        signal: localAbort.signal,
      });

      if (video.getAttribute('src') !== src) {
        video.src = src;
        video.load();
      }
      evaluate();
    });
  }

  /** Resume deferred videos on the first user touch or pointer gesture. */
  private bindDeferredGestureResume(): void {
    const resumeAll = () => {
      for (const video of this.deferredVideos) {
        if (video.readyState === HTMLMediaElement.HAVE_NOTHING) {
          video.load();
        }
      }
      this.deferredVideos.length = 0;
    };

    window.addEventListener('pointerdown', resumeAll, {
      once: true,
      passive: true,
      signal: this.abortController.signal,
    });
    window.addEventListener('touchstart', resumeAll, {
      once: true,
      passive: true,
      signal: this.abortController.signal,
    });
  }

  private sleepBounded(ms: number): Promise<void> {
    return new Promise((resolve) => {
      const id = window.setTimeout(() => {
        this.timerIds.delete(id);
        resolve();
      }, ms);
      this.timerIds.add(id);
    });
  }

  /** Abort active loads, clear timers, and unlock scroll cleanly. */
  public dispose(): void {
    if (this.disposed) return;
    this.disposed = true;

    for (const id of this.timerIds) {
      window.clearTimeout(id);
    }
    this.timerIds.clear();
    this.deferredVideos.length = 0;
    this.abortController.abort();

    if (this.scrollLockedByPreloader) {
      this.scrollLockedByPreloader = false;
      document.documentElement.classList.remove('dh-scroll-locked');
      document.documentElement.style.overflow = '';
      document.documentElement.style.overflowX = 'clip';
      this.options.onSetScrollLocked?.(false);
    }
  }
}

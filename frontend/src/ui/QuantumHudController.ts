// frontend/src/ui/QuantumHudController.ts
import type { DeadHookWaypointId } from '../controllers/ScrollExperienceController';

export type WaypointId = DeadHookWaypointId;
export type CalloutId =
  | 'stripe'
  | 'shopify'
  | 'github'
  | 'twilio'
  | 'core'
  | 'proxy'
  | 'dlq';

export interface WaypointSpec {
  readonly id: WaypointId;
  readonly index: 0 | 1 | 2 | 3;
  readonly progressRange: readonly [number, number];
  readonly jumpProgress: number;
  readonly code: string;
  readonly watermark: string;
  readonly title: string;
  readonly description: string;
  readonly baseVoltageKv: number;
  readonly baseLatencyMs: number;
  readonly hmacStatus: string;
  readonly dossierParagraphs: readonly string[];
  readonly dossierSpecs: readonly string[];
}

// Bounds stay synchronized with DEADHOOK_WAYPOINTS in ScrollExperienceController.
export const WAYPOINT_SPECS: readonly WaypointSpec[] = [
  {
    id: 'wp-1',
    index: 0,
    progressRange: [0.0, 0.22],
    jumpProgress: 0.0,
    code: 'WP-01 // INGEST GATEWAY',
    watermark: 'INGEST',
    title: '202 Accepted Edge Capture',
    description:
      'Webhooks hit DeadHook first. The gateway checks signatures, blocks duplicate events, and returns 202 Accepted fast.',
    baseVoltageKv: 14.8,
    baseLatencyMs: 29,
    hmacStatus: 'HMAC_VERIFIED',
    dossierParagraphs: [
      'Webhook emitters enforce short timeout limits. Target server deployments often trigger dropped events.',
      'DeadHook checks Stripe, Shopify, GitHub, and Twilio signatures at the edge and blocks duplicate keys.',
      'Raw payload bytes save to LargeBinary columns so the gateway answers HTTP 202 Accepted in 29 ms.',
    ],
    dossierSpecs: [
      'Streaming 1 MB body limit with SSRF DNS IP pinning',
      '120 req/min per-IP inbound limiter with 30s ingress cache',
      'SHA-256 payload, header, or JSON-path deduplication checks',
    ],
  },
  {
    id: 'wp-2',
    index: 1,
    progressRange: [0.25, 0.47],
    jumpProgress: 0.36,
    code: 'WP-02 // QUANTUM BUFFER',
    watermark: 'BUFFER',
    title: 'Zero-Drift Encrypted Vault',
    description:
      'DeadHook encrypts raw bytes with AES-256-GCM inside monthly partitions. Workers send exact bytes without JSON drift.',
    baseVoltageKv: 18.4,
    baseLatencyMs: 4,
    hmacStatus: 'DHG1_SEALED',
    dossierParagraphs: [
      'JSON re-serialization changes whitespace, key order, and float precision. Those edits break downstream HMAC verification.',
      'DeadHook seals raw payloads, headers, proxy URLs, and mTLS keys inside DHG1 AES-256-GCM envelopes.',
      'PostgreSQL partitions webhook_events monthly by created_at. Decoupled workers claim rows with FOR UPDATE SKIP LOCKED.',
    ],
    dossierSpecs: [
      'Exact byte forwarding via httpx(content=event.raw_payload)',
      'Composite (id, created_at) monthly range partitions',
      'Asynchronous payload schema drift monitor (256 KB, depth 8)',
    ],
  },
  {
    id: 'wp-3',
    index: 2,
    progressRange: [0.5, 0.72],
    jumpProgress: 0.61,
    code: 'WP-03 // SMART PROXY',
    watermark: 'PROXY',
    title: 'Adaptive Retry & Circuit',
    description:
      'Workers retry failures with exponential backoff and full jitter. Circuit breakers protect weak downstream targets.',
    baseVoltageKv: 22.6,
    baseLatencyMs: 18,
    hmacStatus: 'CIRCUIT_CLOSED',
    dossierParagraphs: [
      'Timeout, 429, and 5xx responses start exponential backoff with full jitter to stop retry storms.',
      'Each endpoint runs a 3-state circuit breaker. Flapping cooldowns double up to 1,800 seconds maximum.',
      'Workers hold a 510-second default lease, cap local concurrency at 10, and throttle each domain.',
    ],
    dossierSpecs: [
      'CLOSED -> OPEN (5 failures) -> HALF_OPEN (30s cooldown, 1 probe)',
      'Multi-destination fan-out with declarative payload transforms',
      'Per-endpoint mTLS client certificates and encrypted egress proxies',
    ],
  },
  {
    id: 'wp-4',
    index: 3,
    progressRange: [0.75, 1.0],
    jumpProgress: 0.875,
    code: 'WP-04 // DLQ & REPLAY',
    watermark: 'REPLAY',
    title: 'Deterministic DLQ Replay',
    description:
      'Exhausted events enter the Dead-Letter Queue with Slack alerts. Operators replay up to 1,000 events cleanly.',
    baseVoltageKv: 26.2,
    baseLatencyMs: 12,
    hmacStatus: 'DLQ_ARMED',
    dossierParagraphs: [
      'Non-transient 4xx errors and exhausted retries enter dead_letter status immediately to save worker capacity.',
      'Operators inspect raw headers, 4 KB response bodies, and attempt logs, or replay events via CLI.',
      'Batch replay filters time windows and destinations for 1 to 1,000 events with paced scheduling.',
    ],
    dossierSpecs: [
      'Batch DLQ replay (1 to 1,000 events) with circuit enforcement',
      'Encrypted JSONL cold archival (14d delivered, 90d DLQ)',
      'W3C traceparent propagation, OTLP export, and Prometheus /metrics',
    ],
  },
] as const;

export interface ProjectedCalloutAnchor {
  readonly id: CalloutId;
  readonly anchorX: number;
  readonly anchorY: number;
  readonly labelX?: number;
  readonly labelY?: number;
  readonly visible?: boolean;
  readonly voltageKv?: number;
  readonly latencyMs?: number;
}

export interface LeaderLineSegment {
  readonly x1: number;
  readonly y1: number;
  readonly x2: number;
  readonly y2: number;
  readonly label?: string;
  readonly intensity?: number;
}

export interface QuantumTelemetryInput {
  readonly uProgress: number;
  readonly activeWaypoint?: WaypointId | null;
  readonly isTransitioning?: boolean;
  readonly coords?: {
    readonly x: number;
    readonly y: number;
    readonly z: number;
  };
  readonly voltageKv?: number;
  readonly latencyMs?: number;
  readonly hmacStatus?: string;
  readonly callouts?: readonly ProjectedCalloutAnchor[];
  readonly leaderLines?: readonly LeaderLineSegment[];
}

export interface QuantumHudCallbacks {
  readonly onToggleSound?: () => boolean;
  readonly onJumpWaypoint?: (waypointId: WaypointId, targetProgress: number) => void;
  readonly onDossierOpenChange?: (isOpen: boolean, waypointId: WaypointId | null) => void;
  readonly onSelectSocial?: (socialId: string) => void;
}

interface SocialEntry {
  readonly id: string;
  readonly label: string;
  readonly handle: string;
  readonly href: string;
}

const SOCIAL_ENTRIES: readonly SocialEntry[] = [
  { id: 'electron', label: 'Core', handle: 'DeadHook Engine', href: '/register' },
  { id: 'github', label: 'GitHub', handle: 'Kharonn00/Deadhook', href: 'https://github.com/Kharonn00/Deadhook' },
  { id: 'x', label: 'X', handle: '@deadhook_dev', href: 'https://x.com/deadhook_dev' },
  { id: 'linkedin', label: 'LinkedIn', handle: 'company/deadhook', href: 'https://www.linkedin.com/company/deadhook' },
  { id: 'discord', label: 'Discord', handle: 'DeadHook Community', href: 'https://discord.gg/deadhook' },
] as const;

const CALLOUT_IDS: readonly CalloutId[] = [
  'stripe',
  'shopify',
  'github',
  'twilio',
  'core',
  'proxy',
  'dlq',
] as const;

const SCRAMBLE_CHARS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/_:-+*';

interface ScrambleJob {
  readonly element: HTMLElement;
  readonly target: string;
  readonly startMs: number;
  readonly durationMs: number;
}

class TextScramble {
  private readonly jobs = new Map<HTMLElement, ScrambleJob>();
  private rafId: number | null = null;
  private prefersReducedMotion = false;
  private disposed = false;

  public setReducedMotion(reduced: boolean): void {
    this.prefersReducedMotion = reduced;
  }

  public trigger(element: HTMLElement, target: string, durationMs = 280): void {
    if (this.disposed) return;

    if (this.prefersReducedMotion) {
      this.jobs.delete(element);
      if (element.textContent !== target) {
        element.textContent = target;
      }
      return;
    }

    this.jobs.set(element, {
      element,
      target,
      startMs: performance.now(),
      durationMs: Math.max(80, durationMs),
    });

    this.ensureTick();
  }

  public step(nowMs: number): void {
    if (this.jobs.size === 0) return;

    const frameSeed = Math.floor(nowMs / 16);
    for (const [el, job] of this.jobs.entries()) {
      const elapsed = nowMs - job.startMs;
      const ratio = Math.min(1, Math.max(0, elapsed / job.durationMs));
      const len = job.target.length;
      const settled = Math.floor(ratio * len);

      let out = '';
      for (let i = 0; i < len; i++) {
        const ch = job.target[i];
        if (i < settled || ch === ' ') {
          out += ch;
        } else {
          const idx = (i * 19 + frameSeed * 7) % SCRAMBLE_CHARS.length;
          out += SCRAMBLE_CHARS[idx];
        }
      }

      if (el.textContent !== out) {
        el.textContent = out;
      }

      if (ratio >= 1) {
        el.textContent = job.target;
        this.jobs.delete(el);
      }
    }
  }

  private ensureTick(): void {
    if (this.rafId !== null || this.disposed) return;
    const tick = (now: number) => {
      this.rafId = null;
      if (this.disposed) return;
      this.step(now);
      if (this.jobs.size > 0) {
        this.rafId = window.requestAnimationFrame(tick);
      }
    };
    this.rafId = window.requestAnimationFrame(tick);
  }

  public dispose(): void {
    this.disposed = true;
    if (this.rafId !== null) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
    this.jobs.clear();
  }
}

/**
 * Drive the brutalist HUD grid, telemetry counters, 2D callouts, and dossier modal.
 */
export class QuantumHudController {
  private readonly callbacks: QuantumHudCallbacks;
  private readonly scrambler = new TextScramble();

  private readonly elPreloader: HTMLElement;
  private readonly elPreloaderPct: HTMLElement;
  private readonly elPreloaderFill: HTMLElement;
  private readonly elWebglFallback: HTMLElement | null;

  private readonly elWatermark: HTMLElement;
  private readonly elLeaderSvg: SVGSVGElement;
  private readonly calloutMap = new Map<CalloutId, HTMLElement>();

  private readonly elCoordX: HTMLElement;
  private readonly elCoordY: HTMLElement;
  private readonly elCoordZ: HTMLElement;

  private readonly elWpKicker: HTMLElement;
  private readonly elWpTitle: HTMLElement;
  private readonly elWpBody: HTMLElement;
  private readonly elWpVoltage: HTMLElement;
  private readonly elWpLatency: HTMLElement;
  private readonly elWpHmac: HTMLElement;
  private readonly elWpExplore: HTMLButtonElement;
  private readonly elWpPrev: HTMLButtonElement | null;
  private readonly elWpNext: HTMLButtonElement | null;

  private readonly elRailButtons: HTMLButtonElement[];
  private readonly elScrollPrompt: HTMLElement;
  private readonly elSoundBtn: HTMLButtonElement;

  private readonly elTeleProgress: HTMLElement;
  private readonly elTeleVoltage: HTMLElement;
  private readonly elTeleLatency: HTMLElement;
  private readonly elTeleHmac: HTMLElement;

  private readonly elDossierModal: HTMLElement;
  private readonly elDossierClose: HTMLButtonElement;
  private readonly elDossierKicker: HTMLElement;
  private readonly elDossierTitle: HTMLElement;
  private readonly elDossierMetric: HTMLElement;
  private readonly elDossierBody: HTMLElement;
  private readonly elDossierSpecs: HTMLElement;

  private readonly elSocialCarousel: HTMLElement;
  private readonly elSocialPrev: HTMLButtonElement;
  private readonly elSocialNext: HTMLButtonElement;
  private readonly elSocialButtons: HTMLButtonElement[];
  private readonly elSocialActiveHandle: HTMLElement;
  private readonly elSocialVisitLink: HTMLAnchorElement;

  private motionQuery: MediaQueryList | null = null;
  private prefersReducedMotion = false;
  private activeWaypointIdx: 0 | 1 | 2 | 3 = 0;
  private currentProgress = 0;
  private currentSocialIdx = 0;
  private dossierOpen = false;
  private soundEnabled = false;
  private previousFocusEl: HTMLElement | null = null;
  private cleanupFns: Array<() => void> = [];
  private disposed = false;

  public constructor(callbacks: QuantumHudCallbacks = {}) {
    this.callbacks = callbacks;

    this.elPreloader = this.q('#dh-preloader');
    this.elPreloaderPct = this.q('#dh-preloader-pct');
    this.elPreloaderFill = this.q('#dh-preloader-fill');
    this.elWebglFallback = document.querySelector<HTMLElement>('#dh-webgl-fallback');

    this.elWatermark = this.q('#dh-stage-watermark');
    this.elLeaderSvg = this.qSvg('#dh-leader-svg');

    for (const cid of CALLOUT_IDS) {
      const node = document.querySelector<HTMLElement>(`#dh-callout-${cid}`);
      if (node) {
        this.calloutMap.set(cid, node);
      }
    }

    this.elCoordX = this.q('#dh-coord-x');
    this.elCoordY = this.q('#dh-coord-y');
    this.elCoordZ = this.q('#dh-coord-z');

    this.elWpKicker = this.q('#dh-wp-kicker');
    this.elWpTitle = this.q('#dh-wp-title');
    this.elWpBody = this.q('#dh-wp-body');
    this.elWpVoltage = this.q('#dh-wp-voltage');
    this.elWpLatency = this.q('#dh-wp-latency');
    this.elWpHmac = this.q('#dh-wp-hmac');
    this.elWpExplore = this.q<HTMLButtonElement>('#dh-wp-explore');
    this.elWpPrev = document.querySelector<HTMLButtonElement>('#dh-wp-prev');
    this.elWpNext = document.querySelector<HTMLButtonElement>('#dh-wp-next');

    this.elRailButtons = Array.from(
      document.querySelectorAll<HTMLButtonElement>('#dh-hud-rail [data-waypoint]')
    );
    this.elScrollPrompt = this.q('#dh-scroll-prompt');
    this.elSoundBtn = this.q<HTMLButtonElement>('#dh-sound-toggle');

    this.elTeleProgress = this.q('#dh-tele-progress');
    this.elTeleVoltage = this.q('#dh-tele-voltage');
    this.elTeleLatency = this.q('#dh-tele-latency');
    this.elTeleHmac = this.q('#dh-tele-hmac');

    this.elDossierModal = this.q('#dh-dossier-modal');
    this.elDossierClose = this.q<HTMLButtonElement>('#dh-dossier-close');
    this.elDossierKicker = this.q('#dh-dossier-kicker');
    this.elDossierTitle = this.q('#dh-dossier-title');
    this.elDossierMetric = this.q('#dh-dossier-metric');
    this.elDossierBody = this.q('#dh-dossier-body');
    this.elDossierSpecs = this.q('#dh-dossier-specs');

    this.elSocialCarousel = this.q('#dh-social-carousel');
    this.elSocialPrev = this.q<HTMLButtonElement>('#dh-social-prev');
    this.elSocialNext = this.q<HTMLButtonElement>('#dh-social-next');
    this.elSocialButtons = Array.from(
      document.querySelectorAll<HTMLButtonElement>('#dh-social-carousel [data-social-id]')
    );
    this.elSocialActiveHandle = this.q('#dh-social-active-handle');
    this.elSocialVisitLink = this.q<HTMLAnchorElement>('#dh-social-visit-link');

    this.bindReducedMotion();
    this.bindInteractions();
    this.applyWaypointUi(WAYPOINT_SPECS[0], false);
    this.update({ uProgress: 0 });
  }

  private q<T extends HTMLElement = HTMLElement>(selector: string): T {
    const el = document.querySelector<T>(selector);
    if (!el) {
      throw new Error(`QuantumHudController: missing element "${selector}"`);
    }
    return el;
  }

  private qSvg(selector: string): SVGSVGElement {
    const el = document.querySelector<SVGSVGElement>(selector);
    if (!el) {
      throw new Error(`QuantumHudController: missing SVG element "${selector}"`);
    }
    return el;
  }

  private bindReducedMotion(): void {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return;
    }
    this.motionQuery = window.matchMedia('(prefers-reduced-motion: reduce)');
    this.prefersReducedMotion = this.motionQuery.matches;
    this.scrambler.setReducedMotion(this.prefersReducedMotion);

    const onMotionChange = (ev: MediaQueryListEvent) => {
      this.prefersReducedMotion = ev.matches;
      this.scrambler.setReducedMotion(this.prefersReducedMotion);
    };
    this.motionQuery.addEventListener('change', onMotionChange);
    this.cleanupFns.push(() => {
      this.motionQuery?.removeEventListener('change', onMotionChange);
    });
  }

  private bindInteractions(): void {
    const onSoundClick = () => {
      this.soundEnabled = this.callbacks.onToggleSound
        ? this.callbacks.onToggleSound()
        : !this.soundEnabled;
      this.elSoundBtn.setAttribute('aria-pressed', this.soundEnabled ? 'true' : 'false');
      this.scrambler.trigger(
        this.elSoundBtn,
        this.soundEnabled ? '+ Sound: On' : '+ Sound: Off',
        200
      );
    };
    this.elSoundBtn.addEventListener('click', onSoundClick);
    this.cleanupFns.push(() => this.elSoundBtn.removeEventListener('click', onSoundClick));

    const onExploreClick = () => {
      this.openDossier(this.activeWaypointIdx);
    };
    this.elWpExplore.addEventListener('click', onExploreClick);
    this.cleanupFns.push(() => this.elWpExplore.removeEventListener('click', onExploreClick));

    const stepWaypoint = (delta: -1 | 1) => {
      const nextIdx = Math.max(0, Math.min(3, this.activeWaypointIdx + delta)) as 0 | 1 | 2 | 3;
      const spec = WAYPOINT_SPECS[nextIdx];
      this.jumpToSpec(spec);
    };

    if (this.elWpPrev) {
      const onPrev = () => stepWaypoint(-1);
      this.elWpPrev.addEventListener('click', onPrev);
      this.cleanupFns.push(() => this.elWpPrev?.removeEventListener('click', onPrev));
    }
    if (this.elWpNext) {
      const onNext = () => stepWaypoint(1);
      this.elWpNext.addEventListener('click', onNext);
      this.cleanupFns.push(() => this.elWpNext?.removeEventListener('click', onNext));
    }

    const onCloseClick = () => this.closeDossier();
    this.elDossierClose.addEventListener('click', onCloseClick);
    this.cleanupFns.push(() => this.elDossierClose.removeEventListener('click', onCloseClick));

    const onBackdropClick = (e: MouseEvent) => {
      if (e.target === this.elDossierModal) {
        this.closeDossier();
      }
    };
    this.elDossierModal.addEventListener('click', onBackdropClick);
    this.cleanupFns.push(() => this.elDossierModal.removeEventListener('click', onBackdropClick));

    const onKeyDown = (e: KeyboardEvent) => {
      if (!this.dossierOpen) return;
      if (e.key === 'Escape') {
        this.closeDossier();
        return;
      }
      if (e.key === 'Tab') {
        const focusables = Array.from(
          this.elDossierModal.querySelectorAll<HTMLElement>(
            'button:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])'
          )
        );
        if (focusables.length === 0) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    this.cleanupFns.push(() => window.removeEventListener('keydown', onKeyDown));

    for (const btn of this.elRailButtons) {
      const handler = () => {
        const wpId = btn.dataset.waypoint as WaypointId | undefined;
        const spec = WAYPOINT_SPECS.find((w) => w.id === wpId);
        if (spec) {
          this.jumpToSpec(spec);
        }
      };
      btn.addEventListener('click', handler);
      this.cleanupFns.push(() => btn.removeEventListener('click', handler));
    }

    const selectSocial = (nextIdx: number) => {
      const len = SOCIAL_ENTRIES.length;
      this.currentSocialIdx = ((nextIdx % len) + len) % len;
      const entry = SOCIAL_ENTRIES[this.currentSocialIdx];
      this.callbacks.onSelectSocial?.(entry.id);
      this.syncSocialUi();
    };

    const onPrevSocial = () => selectSocial(this.currentSocialIdx - 1);
    const onNextSocial = () => selectSocial(this.currentSocialIdx + 1);
    this.elSocialPrev.addEventListener('click', onPrevSocial);
    this.elSocialNext.addEventListener('click', onNextSocial);
    this.cleanupFns.push(() => {
      this.elSocialPrev.removeEventListener('click', onPrevSocial);
      this.elSocialNext.removeEventListener('click', onNextSocial);
    });

    this.elSocialButtons.forEach((btn, idx) => {
      const handler = () => selectSocial(idx);
      btn.addEventListener('click', handler);
      this.cleanupFns.push(() => btn.removeEventListener('click', handler));
    });

    const scrambleTargets = Array.from(
      document.querySelectorAll<HTMLElement>('[data-dh-scramble]')
    );
    for (const el of scrambleTargets) {
      const initial = el.dataset.dhScramble || el.textContent || '';
      el.dataset.dhScramble = initial;
      const onEnter = () => {
        const text = el.dataset.dhScramble || el.textContent || '';
        this.scrambler.trigger(el, text, 220);
      };
      el.addEventListener('mouseenter', onEnter);
      this.cleanupFns.push(() => el.removeEventListener('mouseenter', onEnter));
    }

    this.syncSocialUi();
  }

  private jumpToSpec(spec: WaypointSpec): void {
    if (this.callbacks.onJumpWaypoint) {
      this.callbacks.onJumpWaypoint(spec.id, spec.jumpProgress);
    } else {
      this.scrollToProgress(spec.jumpProgress);
    }
  }

  private scrollToProgress(target01: number): void {
    const track =
      document.querySelector<HTMLElement>('.scroll-proxy') ??
      document.querySelector<HTMLElement>('#dh-scroll-track');
    if (!track) return;
    const clamped = Math.min(1, Math.max(0, target01));
    const maxScroll = Math.max(1, track.offsetHeight - window.innerHeight);
    window.scrollTo({
      top: Math.round(maxScroll * clamped),
      behavior: this.prefersReducedMotion ? 'auto' : 'smooth',
    });
  }

  private syncSocialUi(): void {
    const active = SOCIAL_ENTRIES[this.currentSocialIdx];
    this.elSocialButtons.forEach((btn, idx) => {
      const isSelected = idx === this.currentSocialIdx;
      btn.classList.toggle('dh-is-active', isSelected);
      btn.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
    });

    this.elSocialActiveHandle.textContent = active.handle;
    this.elSocialVisitLink.href = active.href;
    if (active.href.startsWith('http')) {
      this.elSocialVisitLink.target = '_blank';
      this.elSocialVisitLink.rel = 'noopener noreferrer';
    } else {
      this.elSocialVisitLink.removeAttribute('target');
      this.elSocialVisitLink.removeAttribute('rel');
    }

    const actionText =
      active.id === 'electron' ? '[ Start Free -> ]' : `[ Open ${active.label} -> ]`;
    this.scrambler.trigger(this.elSocialVisitLink, actionText, 220);
    this.scrambler.trigger(this.elSocialActiveHandle, active.handle, 240);
  }

  public setPreloaderProgress(pct01: number): void {
    if (this.disposed) return;
    const clamped = Math.min(1, Math.max(0, pct01));
    const pctInt = Math.round(clamped * 100);
    this.elPreloaderPct.textContent = `${String(pctInt).padStart(3, '0')}%`;
    this.elPreloaderFill.style.transform = `scaleX(${clamped.toFixed(4)})`;
  }

  public hidePreloader(): void {
    if (this.disposed) return;
    this.elPreloader.classList.add('dh-is-hidden');
    this.elPreloader.setAttribute('aria-hidden', 'true');
  }

  public showWebGlFallback(message = 'WebGL2 acceleration is unavailable in this browser.'): void {
    this.hidePreloader();
    if (!this.elWebglFallback) return;
    const msgEl = this.elWebglFallback.querySelector<HTMLElement>('[data-dh-fallback-msg]');
    if (msgEl) {
      msgEl.textContent = message;
    }
    this.elWebglFallback.classList.add('dh-is-visible');
    this.elWebglFallback.setAttribute('aria-hidden', 'false');
  }

  public setProgress(uProgress: number): void {
    this.update({ uProgress });
  }

  public update(input: QuantumTelemetryInput): void {
    if (this.disposed) return;

    this.scrambler.step(performance.now());

    const p = Math.min(1, Math.max(0, Number.isFinite(input.uProgress) ? input.uProgress : 0));
    this.currentProgress = p;

    const wpIdx = this.resolveWaypointIndex(p, input.activeWaypoint);
    const spec = WAYPOINT_SPECS[wpIdx];

    if (wpIdx !== this.activeWaypointIdx) {
      this.activeWaypointIdx = wpIdx;
      this.applyWaypointUi(spec, true);
    }

    this.syncStepButtons();
    this.elScrollPrompt.style.opacity = p < 0.06 ? '1' : '0';

    this.elRailButtons.forEach((btn) => {
      const isCurrent = btn.dataset.waypoint === spec.id;
      btn.classList.toggle('dh-is-active', isCurrent);
      if (isCurrent) {
        btn.setAttribute('aria-current', 'step');
      } else {
        btn.removeAttribute('aria-current');
      }
    });

    const pctStr = (p * 100).toFixed(1).padStart(5, '0');
    this.elTeleProgress.textContent = `${pctStr}%`;

    const coords = input.coords ?? {
      x: 0,
      y: 0,
      z: 12.0,
    };
    this.elCoordX.textContent = this.formatSignedCoord(coords.x);
    this.elCoordY.textContent = this.formatSignedCoord(coords.y);
    this.elCoordZ.textContent = this.formatSignedCoord(coords.z);

    const voltageKv =
      input.voltageKv !== undefined
        ? input.voltageKv
        : spec.baseVoltageKv + Math.sin(p * Math.PI * 4) * 0.4;
    const voltageStr = `${voltageKv >= 0 ? '+' : ''}${voltageKv.toFixed(1)} kV`;
    this.elWpVoltage.textContent = `${voltageKv.toFixed(1)} kV`;
    this.elTeleVoltage.textContent = voltageStr;

    const latencyMs = input.latencyMs !== undefined ? input.latencyMs : spec.baseLatencyMs;
    const latencyStr = `${String(Math.max(0, Math.round(latencyMs))).padStart(3, '0')} ms`;
    this.elWpLatency.textContent = latencyStr;
    this.elTeleLatency.textContent = latencyStr;

    const hmacStatus = input.hmacStatus ?? spec.hmacStatus;
    this.elWpHmac.textContent = hmacStatus;
    this.elTeleHmac.textContent = hmacStatus;

    const showFinale = p >= 0.84 && !this.dossierOpen;
    this.elSocialCarousel.classList.toggle('dh-is-visible', showFinale);

    if (this.dossierOpen || input.isTransitioning) {
      this.hideAllCallouts();
      this.clearLeaderSvg();
    } else {
      this.syncCalloutsAndLeaders(input.callouts ?? [], input.leaderLines ?? []);
    }
  }

  private resolveWaypointIndex(p: number, explicit?: WaypointId | null): 0 | 1 | 2 | 3 {
    if (explicit) {
      const found = WAYPOINT_SPECS.find((w) => w.id === explicit);
      if (found) return found.index;
    }
    if (p < 0.25) return 0;
    if (p < 0.5) return 1;
    if (p < 0.75) return 2;
    return 3;
  }

  private syncStepButtons(): void {
    if (this.elWpPrev) {
      const atStart = this.activeWaypointIdx === 0;
      this.elWpPrev.disabled = atStart;
      this.elWpPrev.setAttribute('aria-disabled', atStart ? 'true' : 'false');
    }
    if (this.elWpNext) {
      const atEnd = this.activeWaypointIdx === 3;
      this.elWpNext.disabled = atEnd;
      this.elWpNext.setAttribute('aria-disabled', atEnd ? 'true' : 'false');
    }
  }

  private applyWaypointUi(spec: WaypointSpec, animateScramble: boolean): void {
    this.elWatermark.textContent = spec.watermark;
    this.elWpBody.textContent = spec.description;

    this.elWpKicker.dataset.dhScramble = spec.code;
    this.elWpTitle.dataset.dhScramble = spec.title;

    if (animateScramble) {
      this.scrambler.trigger(this.elWpKicker, spec.code, 240);
      this.scrambler.trigger(this.elWpTitle, spec.title, 280);
    } else {
      this.elWpKicker.textContent = spec.code;
      this.elWpTitle.textContent = spec.title;
    }
  }

  private formatSignedCoord(val: number): string {
    const sign = val >= 0 ? '+' : '-';
    const absStr = Math.abs(val).toFixed(2).padStart(5, '0');
    return `${sign}${absStr}`;
  }

  private hideAllCallouts(): void {
    for (const el of this.calloutMap.values()) {
      el.classList.remove('dh-is-visible');
    }
  }

  private clearLeaderSvg(): void {
    if (this.elLeaderSvg.childElementCount > 0) {
      this.elLeaderSvg.innerHTML = '';
    }
  }

  private syncCalloutsAndLeaders(
    callouts: readonly ProjectedCalloutAnchor[],
    extraLines: readonly LeaderLineSegment[]
  ): void {
    const vw = typeof window !== 'undefined' ? window.innerWidth : 1280;
    const vh = typeof window !== 'undefined' ? window.innerHeight : 720;
    const isDesktop = vw > 768;

    const seenIds = new Set<CalloutId>();
    const svgParts: string[] = [];

    const chipWidth = 158;
    const chipHeight = 42;
    const minY = 132;
    const maxY = Math.max(minY, vh - chipHeight - 130);
    const minGapY = chipHeight + 12;

    interface PlacedChip {
      item: ProjectedCalloutAnchor;
      el: HTMLElement;
      labelX: number;
      labelY: number;
      isRight: boolean;
    }

    const leftChips: PlacedChip[] = [];
    const rightChips: PlacedChip[] = [];

    for (const item of callouts) {
      const el = this.calloutMap.get(item.id);
      if (!el || item.visible === false || !isDesktop) continue;
      if (!Number.isFinite(item.anchorX) || !Number.isFinite(item.anchorY)) continue;

      seenIds.add(item.id);

      const kvEl = el.querySelector<HTMLElement>('.dh-callout__kv');
      const msEl = el.querySelector<HTMLElement>('.dh-callout__ms');
      if (kvEl && item.voltageKv !== undefined) {
        kvEl.textContent = `${item.voltageKv >= 0 ? '+' : ''}${item.voltageKv.toFixed(1)} kV`;
      }
      if (msEl && item.latencyMs !== undefined) {
        msEl.textContent = `${String(Math.max(0, Math.round(item.latencyMs))).padStart(3, '0')} ms`;
      }

      // Place desktop callout boxes outside the central 45% safe zone.
      const pushRight = item.anchorX >= vw * 0.5;
      const rawLabelX =
        item.labelX !== undefined
          ? item.labelX
          : pushRight
            ? Math.max(vw * 0.73, item.anchorX + 64)
            : Math.min(vw * 0.27 - chipWidth, item.anchorX - chipWidth - 64);
      const rawLabelY =
        item.labelY !== undefined
          ? item.labelY
          : item.anchorY < vh * 0.5
            ? item.anchorY - 36
            : item.anchorY + 12;

      const labelX = Math.max(20, Math.min(vw - chipWidth - 20, Math.round(rawLabelX)));
      const labelY = Math.max(minY, Math.min(maxY, Math.round(rawLabelY)));

      const entry: PlacedChip = { item, el, labelX, labelY, isRight: pushRight };
      if (pushRight) rightChips.push(entry);
      else leftChips.push(entry);
    }

    // Separate stacked callout chips per side to eliminate overlap.
    const resolveColumnStack = (chips: PlacedChip[]) => {
      chips.sort((a, b) => a.labelY - b.labelY);
      for (let i = 1; i < chips.length; i++) {
        if (chips[i].labelY < chips[i - 1].labelY + minGapY) {
          chips[i].labelY = chips[i - 1].labelY + minGapY;
        }
      }
      for (let i = chips.length - 1; i >= 0; i--) {
        const cap = i === chips.length - 1 ? maxY : chips[i + 1].labelY - minGapY;
        if (chips[i].labelY > cap) {
          chips[i].labelY = Math.max(minY, cap);
        }
      }
    };
    resolveColumnStack(leftChips);
    resolveColumnStack(rightChips);

    for (const placed of [...leftChips, ...rightChips]) {
      const { item, el, labelX, labelY } = placed;
      el.style.transform = `translate3d(${labelX}px, ${labelY}px, 0)`;
      el.classList.add('dh-is-visible');

      const attachX = labelX < item.anchorX ? labelX + chipWidth : labelX;
      const attachY = labelY + Math.round(chipHeight * 0.5);
      const elbowX = item.anchorX + (attachX - item.anchorX) * 0.45;
      const elbowY = attachY;

      svgParts.push(
        `<polyline points="${item.anchorX.toFixed(1)},${item.anchorY.toFixed(1)} ${elbowX.toFixed(1)},${elbowY.toFixed(1)} ${attachX.toFixed(1)},${attachY.toFixed(1)}" fill="none" stroke="rgba(56,232,255,0.48)" stroke-width="1"/>` +
          `<circle cx="${item.anchorX.toFixed(1)}" cy="${item.anchorY.toFixed(1)}" r="3" fill="#38E8FF"/>` +
          `<circle cx="${item.anchorX.toFixed(1)}" cy="${item.anchorY.toFixed(1)}" r="7" fill="none" stroke="rgba(232,241,250,0.32)" stroke-width="0.8"/>`
      );
    }

    for (const [cid, el] of this.calloutMap.entries()) {
      if (!seenIds.has(cid)) {
        el.classList.remove('dh-is-visible');
      }
    }

    for (const seg of extraLines) {
      const alpha = Math.min(0.85, Math.max(0.2, seg.intensity ?? 0.5));
      svgParts.push(
        `<line x1="${seg.x1.toFixed(1)}" y1="${seg.y1.toFixed(1)}" x2="${seg.x2.toFixed(1)}" y2="${seg.y2.toFixed(1)}" stroke="rgba(232,241,250,${alpha.toFixed(2)})" stroke-width="1"/>` +
          `<rect x="${(seg.x1 - 2.5).toFixed(1)}" y="${(seg.y1 - 2.5).toFixed(1)}" width="5" height="5" fill="#E8F1FA"/>`
      );
      if (seg.label) {
        svgParts.push(
          `<text x="${(seg.x1 + 8).toFixed(1)}" y="${(seg.y1 - 6).toFixed(1)}" fill="rgba(232,241,250,0.85)" font-family="JetBrains Mono,monospace" font-size="9.5">${this.escapeXml(seg.label)}</text>`
        );
      }
    }

    if (svgParts.length > 0) {
      this.elLeaderSvg.innerHTML = svgParts.join('');
    } else {
      this.clearLeaderSvg();
    }
  }

  private escapeXml(raw: string): string {
    return raw
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  public openDossier(target?: WaypointId | 0 | 1 | 2 | 3): void {
    if (this.disposed) return;

    let spec: WaypointSpec = WAYPOINT_SPECS[this.activeWaypointIdx];
    if (typeof target === 'number') {
      spec = WAYPOINT_SPECS[target] ?? spec;
    } else if (typeof target === 'string') {
      spec = WAYPOINT_SPECS.find((w) => w.id === target) ?? spec;
    }

    this.previousFocusEl =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    this.dossierOpen = true;
    this.elDossierModal.classList.add('dh-is-open');
    this.elDossierModal.setAttribute('aria-hidden', 'false');

    const metricLine = `P50: ${String(spec.baseLatencyMs).padStart(3, '0')} MS // +${spec.baseVoltageKv.toFixed(1)} KV // ${spec.hmacStatus}`;
    this.elDossierKicker.textContent = `${spec.id.toUpperCase()} // TECHNICAL DOSSIER`;
    this.scrambler.trigger(this.elDossierTitle, spec.title, 260);
    this.scrambler.trigger(this.elDossierMetric, metricLine, 240);

    this.elDossierBody.innerHTML = '';
    for (const pText of spec.dossierParagraphs) {
      const p = document.createElement('p');
      p.textContent = pText;
      this.elDossierBody.appendChild(p);
    }

    this.elDossierSpecs.innerHTML = '';
    for (const line of spec.dossierSpecs) {
      const li = document.createElement('li');
      li.textContent = line;
      this.elDossierSpecs.appendChild(li);
    }

    this.hideAllCallouts();
    this.clearLeaderSvg();
    this.elSocialCarousel.classList.remove('dh-is-visible');
    this.elDossierClose.focus();

    this.callbacks.onDossierOpenChange?.(true, spec.id);
  }

  public closeDossier(): void {
    if (!this.dossierOpen) return;
    this.dossierOpen = false;
    this.elDossierModal.classList.remove('dh-is-open');
    this.elDossierModal.setAttribute('aria-hidden', 'true');

    if (this.previousFocusEl && this.previousFocusEl.isConnected) {
      this.previousFocusEl.focus();
    }
    this.previousFocusEl = null;

    this.update({ uProgress: this.currentProgress });
    this.callbacks.onDossierOpenChange?.(false, null);
  }

  public isDossierOpen(): boolean {
    return this.dossierOpen;
  }

  public dispose(): void {
    if (this.disposed) return;
    this.disposed = true;

    for (const fn of this.cleanupFns) {
      fn();
    }
    this.cleanupFns = [];

    this.scrambler.dispose();
    this.hideAllCallouts();
    this.clearLeaderSvg();
  }
}

// frontend/src/ui/TwoStageHudController.ts
import type { DeadHookWaypointId, ScrollFrameState } from '../controllers/ScrollExperienceController';
import type { HoloChannelId } from '../renderers/HoloNanoSwarmRenderer';

export interface WaypointHudSpec {
  readonly id: DeadHookWaypointId;
  readonly index: string;
  readonly title: string;
  readonly stageCode: string;
  readonly anchorXPct: number;
  readonly anchorYPct: number;
  readonly corner: 'top-left' | 'top-right' | 'bottom-right' | 'bottom-left';
  readonly metricLabel: string;
  readonly metricValue: string;
  readonly summary: string;
  readonly dossierSpec: readonly { readonly k: string; readonly v: string }[];
}

export interface SocialChannelSpec {
  readonly id: HoloChannelId;
  readonly title: string;
  readonly protocol: string;
  readonly handle: string;
  readonly description: string;
  readonly href: string;
  readonly isExternal: boolean;
}

export const WAYPOINT_HUD_SPECS: readonly WaypointHudSpec[] = [
  {
    id: 'wp-1',
    index: '01',
    title: 'Ingestion Buffer',
    stageCode: 'STAGE 01 // BUFFER',
    anchorXPct: 41.8,
    anchorYPct: 45.5,
    corner: 'top-left',
    metricLabel: 'ACK LATENCY',
    metricValue: '29ms P50 // 202',
    summary: 'Accept raw webhook bytes on the left ingress fluke before downstream workers run.',
    dossierSpec: [
      { k: 'STORAGE TYPE', v: 'LargeBinary BLOB' },
      { k: 'HTTP RESPONSE', v: '202 Accepted' },
      { k: 'INGEST CAP', v: '1.0 MB stream limit' },
      { k: 'DEDUP GATE', v: 'SHA-256 / Idempotency key' },
    ],
  },
  {
    id: 'wp-2',
    index: '02',
    title: 'HMAC Signature Lock',
    stageCode: 'STAGE 02 // CRYPTO',
    anchorXPct: 67.5,
    anchorYPct: 33.5,
    corner: 'top-right',
    metricLabel: 'VERIFY MODE',
    metricValue: 'AES-GCM + HMAC',
    summary: 'Validate Stripe, GitHub, Shopify, and Twilio digests at the encrypted upper crown lock.',
    dossierSpec: [
      { k: 'ENVELOPE', v: 'DHG1 AES-256-GCM' },
      { k: 'FAIL POSTURE', v: 'Fail closed 500 on error' },
      { k: 'OUTBOUND SIGN', v: 'X-DeadHook-Signature' },
      { k: 'SECRET SCOPE', v: 'Dedicated signing_secret' },
    ],
  },
  {
    id: 'wp-3',
    index: '03',
    title: 'Downstream Proxy',
    stageCode: 'STAGE 03 // EGRESS',
    anchorXPct: 64.0,
    anchorYPct: 73.5,
    corner: 'bottom-right',
    metricLabel: 'DISPATCH GUARD',
    metricValue: 'CIRCUIT + PINNED IP',
    summary: 'Pin DNS away from private CIDRs and dispatch outbound fiber traffic at domain speed caps.',
    dossierSpec: [
      { k: 'WORKER LEASE', v: '510s safety window' },
      { k: 'DOMAIN LIMIT', v: '1200/min // burst 50' },
      { k: 'CIRCUIT TRIP', v: '5 fails -> 30s cooldown' },
      { k: 'CLIENT AUTH', v: 'Encrypted mTLS + Proxy' },
    ],
  },
  {
    id: 'wp-4',
    index: '04',
    title: 'DLQ Stasis',
    stageCode: 'STAGE 04 // STASIS',
    anchorXPct: 47.5,
    anchorYPct: 80.0,
    corner: 'bottom-left',
    metricLabel: 'RECOVERY PATH',
    metricValue: 'BATCH REPLAY 1-1000',
    summary: 'Hold dead-lettered webhooks in the bottom core well and replay batches at controlled pace.',
    dossierSpec: [
      { k: 'BACKOFF', v: 'Exponential + full jitter' },
      { k: 'MAX RETRY AGE', v: '86400s sweep ceiling' },
      { k: 'REPLAY GUARD', v: 'Token-bucket paced batch' },
      { k: 'SCHEMA DRIFT', v: 'Async path + type audit' },
    ],
  },
] as const;

const IDLE_SOCIAL_READOUT = {
  stage: 'HOLO CORE // IDLE',
  title: 'DeadHook Channels',
  handle: 'SWARM READY // HOVER A LINK',
  description: 'Hover LinkedIn, X, GitHub, Discord, or Email to materialize nano-machines in the projector beam.',
} as const;

export interface TwoStageHudOptions {
  readonly onSelectWaypoint: (waypointId: DeadHookWaypointId) => void;
  readonly onSelectPart2: () => void;
  readonly onSocialChannelChange?: (channelId: HoloChannelId | null) => void;
  readonly onDossierToggle?: (open: boolean) => void;
}

const SCRAMBLE_GLYPHS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/+-:#';
const HOLO_EMITTER_ANCHOR_X_PCT = 53.2;
const HOLO_EMITTER_ANCHOR_Y_PCT = 69.5;

/** Compute orthogonal dogleg SVG points from scene anchor to card edge. */
export function computeLeaderPoints(
  anchorX: number,
  anchorY: number,
  cardEdgeX: number,
  cardEdgeY: number,
  direction: 'left' | 'right' | 'bottom'
): string {
  if (direction === 'bottom') {
    const elbowY = anchorY + (cardEdgeY - anchorY) * 0.45;
    return [
      `${anchorX.toFixed(1)},${anchorY.toFixed(1)}`,
      `${anchorX.toFixed(1)},${elbowY.toFixed(1)}`,
      `${cardEdgeX.toFixed(1)},${elbowY.toFixed(1)}`,
      `${cardEdgeX.toFixed(1)},${cardEdgeY.toFixed(1)}`,
    ].join(' ');
  }

  const horizBias = direction === 'left' ? -34 : 34;
  const elbowX = anchorX + (cardEdgeX - anchorX) * 0.42 + horizBias;
  return [
    `${anchorX.toFixed(1)},${anchorY.toFixed(1)}`,
    `${elbowX.toFixed(1)},${anchorY.toFixed(1)}`,
    `${elbowX.toFixed(1)},${cardEdgeY.toFixed(1)}`,
    `${cardEdgeX.toFixed(1)},${cardEdgeY.toFixed(1)}`,
  ].join(' ');
}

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

class TextScramble {
  private readonly el: HTMLElement;
  private rafId: number | null = null;
  private targetText = '';

  public constructor(el: HTMLElement) {
    this.el = el;
  }

  public setText(nextText: string, reducedMotion: boolean): void {
    if (nextText === this.targetText) return;
    this.targetText = nextText;

    if (this.rafId !== null) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }

    if (reducedMotion || nextText.length === 0) {
      this.el.textContent = nextText;
      return;
    }

    const startMs = performance.now();
    const durationMs = 260;
    const len = nextText.length;

    const tick = (nowMs: number) => {
      const progress = clamp01((nowMs - startMs) / durationMs);
      const revealed = Math.floor(progress * len);
      let out = '';
      for (let i = 0; i < len; i++) {
        const ch = nextText[i];
        if (ch === ' ' || i < revealed) {
          out += ch;
        } else {
          out += SCRAMBLE_GLYPHS[(i + Math.floor(nowMs / 35)) % SCRAMBLE_GLYPHS.length];
        }
      }
      this.el.textContent = out;

      if (progress < 1) {
        this.rafId = window.requestAnimationFrame(tick);
      } else {
        this.rafId = null;
        this.el.textContent = nextText;
      }
    };

    this.rafId = window.requestAnimationFrame(tick);
  }

  public dispose(): void {
    if (this.rafId !== null) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
  }
}

/**
 * Manage Part 1 animated hook callouts, Part 2 social hologram dock, SVG leaders, and dossier modal.
 */
export class TwoStageHudController {
  private readonly options: TwoStageHudOptions;
  private readonly abortController = new AbortController();

  private readonly frameEl: HTMLElement | null;
  private readonly hudLayerEl: HTMLElement | null;
  private readonly part1HudEl: HTMLElement | null;
  private readonly part2HudEl: HTMLElement | null;
  private readonly scrollCueEl: HTMLElement | null;
  private readonly stageBadgeEl: HTMLElement | null;
  private readonly statusEl: HTMLElement | null;
  private readonly progressEl: HTMLElement | null;
  private readonly fillEl: HTMLElement | null;
  private readonly leaderSvgEl: SVGSVGElement | null;
  private readonly leaderLineEl: SVGPolylineElement | null;
  private readonly leaderRingEl: SVGCircleElement | null;
  private readonly leaderDotEl: SVGCircleElement | null;

  private readonly modalEl: HTMLElement | null;
  private readonly modalCloseBtn: HTMLButtonElement | null;
  private readonly modalTitleEl: HTMLElement | null;
  private readonly modalIndexEl: HTMLElement | null;
  private readonly modalSummaryEl: HTMLElement | null;
  private readonly modalSpecListEl: HTMLElement | null;

  private readonly socialDockEl: HTMLElement | null;
  private readonly socialReadoutStageEl: HTMLElement | null;
  private readonly socialReadoutTitleEl: HTMLElement | null;
  private readonly socialReadoutHandleEl: HTMLElement | null;
  private readonly socialReadoutDescEl: HTMLElement | null;

  private readonly mobileStagePipelineEl: HTMLElement | null;
  private readonly mobileStageSocialEl: HTMLElement | null;
  private readonly mobileIndexEl: HTMLElement | null;
  private readonly mobileTitleEl: HTMLElement | null;
  private readonly mobileMetricEl: HTMLElement | null;
  private readonly mobileSummaryEl: HTMLElement | null;
  private readonly mobileInspectBtn: HTMLButtonElement | null;
  private readonly mobileSocialTitleEl: HTMLElement | null;
  private readonly mobileSocialHandleEl: HTMLElement | null;
  private readonly mobileSocialOpenLink: HTMLAnchorElement | null;

  private readonly cardsByWaypoint = new Map<DeadHookWaypointId, HTMLElement>();
  private readonly navBtnsByWaypoint = new Map<DeadHookWaypointId, HTMLButtonElement>();
  private readonly navPart2Btn: HTMLButtonElement | null;
  private readonly mobileTabsByWaypoint = new Map<DeadHookWaypointId, HTMLButtonElement>();
  private readonly socialCardsById = new Map<HoloChannelId, HTMLAnchorElement>();
  private readonly socialLinksOrdered: HTMLAnchorElement[] = [];
  private readonly socialSpecsById = new Map<HoloChannelId, SocialChannelSpec>();
  private readonly mobileSocialBtns = new Map<HoloChannelId, HTMLButtonElement>();
  private readonly scramblers: TextScramble[] = [];

  private cachedFrameRect: DOMRect | null = null;
  private readonly cachedCardRects = new Map<DeadHookWaypointId, DOMRect>();
  private readonly cachedSocialRects = new Map<HoloChannelId, DOMRect>();
  private cachedViewportW = 1280;
  private cachedViewportH = 720;

  private readonly stageScrambler: TextScramble | null = null;
  private readonly statusScrambler: TextScramble | null = null;
  private readonly socialStageScrambler: TextScramble | null = null;
  private readonly socialTitleScrambler: TextScramble | null = null;
  private readonly socialHandleScrambler: TextScramble | null = null;

  private resizeObserver: ResizeObserver | null = null;
  private scrollWaypoint: DeadHookWaypointId | null = 'wp-1';
  private hoveredWaypoint: DeadHookWaypointId | null = null;
  private hoveredSocial: HoloChannelId | null = null;
  private mobileSelectedSocial: HoloChannelId | null = null;
  private lastProgress = 0;
  private lastStageBucket: 'part1' | 'transition' | 'part2' = 'part1';
  private isReducedMotion = false;
  private isModalOpen = false;
  private lastFocusedTrigger: HTMLElement | null = null;
  private disposed = false;

  public constructor(options: TwoStageHudOptions) {
    this.options = options;

    this.frameEl = document.querySelector<HTMLElement>('.scene-composition-frame');
    this.hudLayerEl = document.querySelector<HTMLElement>('.hud-layer');
    this.part1HudEl = document.querySelector<HTMLElement>('#dh-part1-hud');
    this.part2HudEl = document.querySelector<HTMLElement>('#dh-part2-hud');
    this.scrollCueEl = document.querySelector<HTMLElement>('#dh-scroll-cue');
    this.stageBadgeEl = document.querySelector<HTMLElement>('#dh-telemetry-stage');
    this.statusEl = document.querySelector<HTMLElement>('#dh-telemetry-status');
    this.progressEl = document.querySelector<HTMLElement>('#dh-telemetry-progress');
    this.fillEl = document.querySelector<HTMLElement>('#dh-scroll-rail-fill');
    this.leaderSvgEl = document.querySelector<SVGSVGElement>('#dh-leader-svg');
    this.leaderLineEl = document.querySelector<SVGPolylineElement>('#dh-leader-line');
    this.leaderRingEl = document.querySelector<SVGCircleElement>('#dh-leader-anchor-ring');
    this.leaderDotEl = document.querySelector<SVGCircleElement>('#dh-leader-anchor-dot');
    this.navPart2Btn = document.querySelector<HTMLButtonElement>('[data-dh-nav-part2]');

    this.socialDockEl = document.querySelector<HTMLElement>('#dh-part2-social-dock');
    this.socialReadoutStageEl = document.querySelector<HTMLElement>('#dh-social-readout-stage');
    this.socialReadoutTitleEl = document.querySelector<HTMLElement>('#dh-social-readout-title');
    this.socialReadoutHandleEl = document.querySelector<HTMLElement>('#dh-social-readout-handle');
    this.socialReadoutDescEl = document.querySelector<HTMLElement>('#dh-social-readout-desc');

    this.mobileStagePipelineEl = document.querySelector<HTMLElement>('#dh-mobile-stage-pipeline');
    this.mobileStageSocialEl = document.querySelector<HTMLElement>('#dh-mobile-stage-social');
    this.mobileIndexEl = document.querySelector<HTMLElement>('#dh-mobile-index');
    this.mobileTitleEl = document.querySelector<HTMLElement>('#dh-mobile-title');
    this.mobileMetricEl = document.querySelector<HTMLElement>('#dh-mobile-metric');
    this.mobileSummaryEl = document.querySelector<HTMLElement>('#dh-mobile-summary');
    this.mobileInspectBtn = document.querySelector<HTMLButtonElement>('#dh-mobile-inspect');
    this.mobileSocialTitleEl = document.querySelector<HTMLElement>('#dh-mobile-social-title');
    this.mobileSocialHandleEl = document.querySelector<HTMLElement>('#dh-mobile-social-handle');
    this.mobileSocialOpenLink = document.querySelector<HTMLAnchorElement>('#dh-mobile-social-open');

    this.modalEl = document.querySelector<HTMLElement>('#dh-dossier-modal');
    this.modalCloseBtn = document.querySelector<HTMLButtonElement>('#dh-dossier-close');
    this.modalTitleEl = document.querySelector<HTMLElement>('#dh-dossier-title');
    this.modalIndexEl = document.querySelector<HTMLElement>('#dh-dossier-index');
    this.modalSummaryEl = document.querySelector<HTMLElement>('#dh-dossier-summary');
    this.modalSpecListEl = document.querySelector<HTMLElement>('#dh-dossier-specs');

    this.stageScrambler = this.registerScrambler(this.stageBadgeEl);
    this.statusScrambler = this.registerScrambler(this.statusEl);
    this.socialStageScrambler = this.registerScrambler(this.socialReadoutStageEl);
    this.socialTitleScrambler = this.registerScrambler(this.socialReadoutTitleEl);
    this.socialHandleScrambler = this.registerScrambler(this.socialReadoutHandleEl);

    this.isReducedMotion =
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    this.indexElements();
    this.bindInteractions();
    this.observeResize();
    this.refreshCachedRects();
    this.syncWaypointState();
    this.syncSocialReadout(null);
  }

  private registerScrambler(el: HTMLElement | null): TextScramble | null {
    if (!el) return null;
    const scrambler = new TextScramble(el);
    this.scramblers.push(scrambler);
    return scrambler;
  }

  private indexElements(): void {
    document.querySelectorAll<HTMLElement>('.dh-callout-card[data-waypoint]').forEach((card) => {
      const id = card.dataset.waypoint as DeadHookWaypointId | undefined;
      if (id) this.cardsByWaypoint.set(id, card);
    });

    document
      .querySelectorAll<HTMLButtonElement>('[data-dh-nav-waypoint]')
      .forEach((btn) => {
        const id = btn.dataset.dhNavWaypoint as DeadHookWaypointId | undefined;
        if (id) this.navBtnsByWaypoint.set(id, btn);
      });

    document
      .querySelectorAll<HTMLButtonElement>('[data-dh-mobile-tab]')
      .forEach((btn) => {
        const id = btn.dataset.dhMobileTab as DeadHookWaypointId | undefined;
        if (id) this.mobileTabsByWaypoint.set(id, btn);
      });

    document
      .querySelectorAll<HTMLAnchorElement>('.dh-social-card[data-social-channel]')
      .forEach((link, idx) => {
        const id = link.dataset.socialChannel as HoloChannelId | undefined;
        if (!id) return;
        link.setAttribute('tabindex', idx === 0 ? '0' : '-1');
        this.socialLinksOrdered.push(link);
        this.socialCardsById.set(id, link);
        this.socialSpecsById.set(id, {
          id,
          title: link.dataset.socialTitle ?? id.toUpperCase(),
          protocol: link.dataset.socialProtocol ?? `${id.toUpperCase()} // LINK`,
          handle: link.dataset.socialHandle ?? '',
          description: link.dataset.socialDesc ?? '',
          href: link.getAttribute('href') ?? '#',
          isExternal: (link.getAttribute('target') ?? '') === '_blank',
        });
      });

    document
      .querySelectorAll<HTMLButtonElement>('[data-dh-mobile-social]')
      .forEach((btn) => {
        const id = btn.dataset.dhMobileSocial as HoloChannelId | undefined;
        if (id) this.mobileSocialBtns.set(id, btn);
      });
  }

  private bindInteractions(): void {
    const signal = this.abortController.signal;

    this.navBtnsByWaypoint.forEach((btn, id) => {
      btn.addEventListener('click', () => this.options.onSelectWaypoint(id), { signal });
    });

    this.navPart2Btn?.addEventListener('click', () => this.options.onSelectPart2(), { signal });

    document.querySelectorAll<HTMLElement>('[data-dh-scroll-part2]').forEach((btn) => {
      btn.addEventListener('click', () => this.options.onSelectPart2(), { signal });
    });

    document.querySelectorAll<HTMLElement>('[data-dh-scroll-part1]').forEach((btn) => {
      btn.addEventListener('click', () => this.options.onSelectWaypoint('wp-1'), { signal });
    });

    this.cardsByWaypoint.forEach((card, id) => {
      card.addEventListener(
        'pointerenter',
        () => {
          this.hoveredWaypoint = id;
          this.refreshCachedRects();
          this.syncWaypointState();
          this.syncTelemetryStrings();
          this.updateLeaderGeometry();
        },
        { signal }
      );
      card.addEventListener(
        'pointerleave',
        () => {
          if (this.hoveredWaypoint === id) {
            this.hoveredWaypoint = null;
            this.refreshCachedRects();
            this.syncWaypointState();
            this.syncTelemetryStrings();
            this.updateLeaderGeometry();
          }
        },
        { signal }
      );
      card.addEventListener(
        'click',
        (evt) => {
          const target = evt.target as HTMLElement | null;
          if (target?.closest('[data-dh-open-dossier]')) return;
          this.options.onSelectWaypoint(id);
        },
        { signal }
      );
    });

    this.mobileTabsByWaypoint.forEach((btn, id) => {
      btn.addEventListener('click', () => this.options.onSelectWaypoint(id), { signal });
    });

    this.socialCardsById.forEach((link, id) => {
      const activate = () => {
        this.setRovingSocialTab(link);
        this.setActiveSocialChannel(id);
      };
      link.addEventListener('pointerenter', activate, { signal });
      link.addEventListener('focusin', activate, { signal });
    });

    this.socialDockEl?.addEventListener(
      'keydown',
      (evt) => {
        const len = this.socialLinksOrdered.length;
        if (len === 0) return;
        let nextIdx = -1;
        const curIdx = this.socialLinksOrdered.indexOf(
          document.activeElement as HTMLAnchorElement
        );
        const baseIdx = curIdx >= 0 ? curIdx : 0;

        if (evt.key === 'ArrowRight') {
          nextIdx = (baseIdx + 1) % len;
        } else if (evt.key === 'ArrowLeft') {
          nextIdx = (baseIdx - 1 + len) % len;
        } else if (evt.key === 'Home') {
          nextIdx = 0;
        } else if (evt.key === 'End') {
          nextIdx = len - 1;
        } else {
          return;
        }

        evt.preventDefault();
        const nextLink = this.socialLinksOrdered[nextIdx];
        const channelId = nextLink.dataset.socialChannel as HoloChannelId | undefined;
        this.setRovingSocialTab(nextLink);
        nextLink.focus();
        if (channelId) {
          this.setActiveSocialChannel(channelId);
        }
      },
      { signal }
    );

    this.socialDockEl?.addEventListener(
      'pointerleave',
      () => this.setActiveSocialChannel(null),
      { signal }
    );

    this.socialDockEl?.addEventListener(
      'focusout',
      (evt) => {
        const nextFocus = evt.relatedTarget as Node | null;
        if (!nextFocus || !this.socialDockEl?.contains(nextFocus)) {
          this.setActiveSocialChannel(null);
        }
      },
      { signal }
    );

    this.mobileSocialBtns.forEach((btn, id) => {
      btn.addEventListener(
        'click',
        () => {
          const next = this.mobileSelectedSocial === id ? null : id;
          this.mobileSelectedSocial = next;
          this.setActiveSocialChannel(next);
          this.syncMobileSocialDock(next);
        },
        { signal }
      );
    });

    document.querySelectorAll<HTMLButtonElement>('[data-dh-open-dossier]').forEach((btn) => {
      btn.addEventListener(
        'click',
        () => {
          const wp = (btn.dataset.dhOpenDossier as DeadHookWaypointId | undefined) ?? 'wp-1';
          this.openDossier(wp, btn);
        },
        { signal }
      );
    });

    this.modalCloseBtn?.addEventListener('click', () => this.closeDossier(), { signal });

    this.modalEl?.addEventListener(
      'click',
      (evt) => {
        if (evt.target === this.modalEl) {
          this.closeDossier();
        }
      },
      { signal }
    );

    window.addEventListener(
      'keydown',
      (evt) => {
        if (!this.isModalOpen) return;
        if (evt.key === 'Escape') {
          this.closeDossier();
          return;
        }
        if (evt.key === 'Tab' && this.modalEl) {
          const focusables = Array.from(
            this.modalEl.querySelectorAll<HTMLElement>(
              'button:not([disabled]), [href], input:not([disabled]), [tabindex]:not([tabindex="-1"])'
            )
          ).filter((el) => el.offsetParent !== null);
          if (focusables.length === 0) return;
          const first = focusables[0];
          const last = focusables[focusables.length - 1];
          const active = document.activeElement as HTMLElement | null;
          if (evt.shiftKey && (active === first || !this.modalEl.contains(active))) {
            evt.preventDefault();
            last.focus();
          } else if (!evt.shiftKey && (active === last || !this.modalEl.contains(active))) {
            evt.preventDefault();
            first.focus();
          }
        }
      },
      { signal }
    );
  }

  private setRovingSocialTab(activeLink: HTMLAnchorElement): void {
    for (const link of this.socialLinksOrdered) {
      link.setAttribute('tabindex', link === activeLink ? '0' : '-1');
    }
  }

  private setActiveSocialChannel(channelId: HoloChannelId | null): void {
    const effective = this.lastProgress >= 0.64 ? channelId : null;
    if (effective !== this.hoveredSocial) {
      this.hoveredSocial = effective;
      this.options.onSocialChannelChange?.(effective);
      this.syncSocialReadout(effective);
      this.syncTelemetryStrings();
    }
    this.socialCardsById.forEach((el, id) => {
      el.setAttribute('data-active', id === effective ? 'true' : 'false');
    });
    this.updateLeaderGeometry();
  }

  private syncSocialReadout(channelId: HoloChannelId | null): void {
    const spec = channelId ? this.socialSpecsById.get(channelId) : undefined;
    if (!spec) {
      this.socialStageScrambler?.setText(IDLE_SOCIAL_READOUT.stage, this.isReducedMotion);
      this.socialTitleScrambler?.setText(IDLE_SOCIAL_READOUT.title, this.isReducedMotion);
      this.socialHandleScrambler?.setText(IDLE_SOCIAL_READOUT.handle, this.isReducedMotion);
      if (this.socialReadoutDescEl) {
        this.socialReadoutDescEl.textContent = IDLE_SOCIAL_READOUT.description;
      }
      return;
    }

    this.socialStageScrambler?.setText(spec.protocol, this.isReducedMotion);
    this.socialTitleScrambler?.setText(spec.title, this.isReducedMotion);
    this.socialHandleScrambler?.setText(spec.handle, this.isReducedMotion);
    if (this.socialReadoutDescEl) {
      this.socialReadoutDescEl.textContent = spec.description;
    }
  }

  private syncMobileSocialDock(channelId: HoloChannelId | null): void {
    this.mobileSocialBtns.forEach((btn, id) => {
      const active = id === channelId;
      btn.setAttribute('data-active', active ? 'true' : 'false');
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });

    const spec = channelId
      ? this.socialSpecsById.get(channelId)
      : this.socialSpecsById.get('github');
    if (!spec) return;

    if (this.mobileSocialTitleEl) {
      this.mobileSocialTitleEl.textContent = channelId ? spec.title : 'Tap any channel to morph core';
    }
    if (this.mobileSocialHandleEl) {
      this.mobileSocialHandleEl.textContent = channelId ? spec.handle : 'NANO-SWARM READY';
    }
    if (this.mobileSocialOpenLink) {
      this.mobileSocialOpenLink.href = spec.href;
      this.mobileSocialOpenLink.textContent = `Open ${spec.title}`;
      if (spec.isExternal) {
        this.mobileSocialOpenLink.target = '_blank';
        this.mobileSocialOpenLink.rel = 'noopener noreferrer';
      } else {
        this.mobileSocialOpenLink.removeAttribute('target');
        this.mobileSocialOpenLink.removeAttribute('rel');
      }
    }
  }

  private refreshCachedRects(): void {
    this.cachedViewportW = window.innerWidth;
    this.cachedViewportH = window.innerHeight;
    this.cachedFrameRect = this.frameEl ? this.frameEl.getBoundingClientRect() : null;

    this.cardsByWaypoint.forEach((card, id) => {
      this.cachedCardRects.set(id, card.getBoundingClientRect());
    });
    this.socialCardsById.forEach((link, id) => {
      this.cachedSocialRects.set(id, link.getBoundingClientRect());
    });
  }

  private observeResize(): void {
    if (typeof ResizeObserver === 'function') {
      this.resizeObserver = new ResizeObserver(() => {
        this.refreshCachedRects();
        this.updateLeaderGeometry();
      });
      if (this.frameEl) this.resizeObserver.observe(this.frameEl);
      if (this.part1HudEl) this.resizeObserver.observe(this.part1HudEl);
      if (this.socialDockEl) this.resizeObserver.observe(this.socialDockEl);
    }
    window.addEventListener(
      'resize',
      () => {
        this.refreshCachedRects();
        this.updateLeaderGeometry();
      },
      { passive: true, signal: this.abortController.signal }
    );
  }

  public setReducedMotion(reduced: boolean): void {
    this.isReducedMotion = reduced;
  }

  /** Update Part 1 and Part 2 HUD opacities, active callout cards, social state, and leader lines. */
  public update(state: ScrollFrameState): void {
    if (this.disposed) return;

    const p = clamp01(state.uProgress);
    this.lastProgress = p;

    const part1Opacity = 1 - smoothstep(0.55, 0.66, p);
    const part2Opacity = smoothstep(0.68, 0.78, p);

    if (this.part1HudEl) {
      this.part1HudEl.style.opacity = part1Opacity.toFixed(4);
      this.part1HudEl.style.pointerEvents = part1Opacity > 0.25 ? 'auto' : 'none';
      this.part1HudEl.setAttribute('aria-hidden', part1Opacity < 0.05 ? 'true' : 'false');
    }

    if (this.part2HudEl) {
      this.part2HudEl.style.opacity = part2Opacity.toFixed(4);
      this.part2HudEl.style.pointerEvents = part2Opacity > 0.25 ? 'auto' : 'none';
      this.part2HudEl.setAttribute('aria-hidden', part2Opacity < 0.05 ? 'true' : 'false');
    }

    if (this.scrollCueEl) {
      const cueVisible = p <= 0.05;
      this.scrollCueEl.style.opacity = cueVisible ? '0.85' : '0';
      this.scrollCueEl.setAttribute('aria-hidden', cueVisible ? 'false' : 'true');
    }

    if (this.hudLayerEl) {
      const { parallaxX, parallaxY, tiltVelocityX, tiltVelocityY } = state.compositorInput;
      const tiltX = this.isReducedMotion
        ? 0
        : clamp(parallaxX * 1.6 + tiltVelocityX * 2.2, -3.5, 3.5);
      const tiltY = this.isReducedMotion
        ? 0
        : clamp(-parallaxY * 1.4 - tiltVelocityY * 1.8, -2.8, 2.8);
      this.hudLayerEl.style.setProperty('--hud-tilt-x', `${tiltX.toFixed(3)}deg`);
      this.hudLayerEl.style.setProperty('--hud-tilt-y', `${tiltY.toFixed(3)}deg`);
    }

    const inPart2 = p >= 0.62;
    this.mobileStagePipelineEl?.setAttribute('data-visible', inPart2 ? 'false' : 'true');
    this.mobileStageSocialEl?.setAttribute('data-visible', inPart2 ? 'true' : 'false');

    if (this.navPart2Btn) {
      this.navPart2Btn.setAttribute('data-active', state.stageMode === 'part2' ? 'true' : 'false');
      this.navPart2Btn.setAttribute('aria-current', state.stageMode === 'part2' ? 'step' : 'false');
    }

    if (this.progressEl) {
      const pct = Math.round(p * 100);
      this.progressEl.textContent = `${String(pct).padStart(2, '0')}%`;
    }

    if (this.fillEl) {
      this.fillEl.style.transform = `scaleY(${Math.max(0.04, p).toFixed(4)})`;
    }

    if (p < 0.62 && this.hoveredSocial !== null) {
      this.setActiveSocialChannel(null);
    }

    const wpChanged = state.activeWaypoint !== this.scrollWaypoint;
    const stageChanged = state.stageMode !== this.lastStageBucket;
    if (wpChanged || stageChanged) {
      this.scrollWaypoint = state.activeWaypoint;
      this.lastStageBucket = state.stageMode;
      if (inPart2) {
        this.hoveredWaypoint = null;
      }
      this.refreshCachedRects();
      this.syncWaypointState();
      this.syncTelemetryStrings();
    }

    this.updateLeaderGeometry();
  }

  private getEffectiveWaypoint(): DeadHookWaypointId | null {
    if (this.lastProgress >= 0.56) return null;
    return this.hoveredWaypoint ?? this.scrollWaypoint ?? 'wp-1';
  }

  private syncTelemetryStrings(): void {
    const p = this.lastProgress;
    if (p >= 0.56 && p < 0.72) {
      this.stageScrambler?.setText('TRANSIT // CORE DIVE', this.isReducedMotion);
      this.statusScrambler?.setText('HOLOGRAM SYNC', this.isReducedMotion);
      return;
    }

    if (p >= 0.72) {
      if (this.hoveredSocial) {
        const spec = this.socialSpecsById.get(this.hoveredSocial);
        this.stageScrambler?.setText(spec?.protocol ?? 'PART 02 // CHANNELS', this.isReducedMotion);
        this.statusScrambler?.setText(spec?.handle ?? 'SWARM LOCKED', this.isReducedMotion);
      } else {
        this.stageScrambler?.setText('PART 02 // CHANNELS', this.isReducedMotion);
        this.statusScrambler?.setText('NANO-SWARM IDLE', this.isReducedMotion);
      }
      return;
    }

    const activeWp = this.getEffectiveWaypoint();
    const spec = WAYPOINT_HUD_SPECS.find((s) => s.id === activeWp) ?? WAYPOINT_HUD_SPECS[0];
    this.stageScrambler?.setText(spec.stageCode, this.isReducedMotion);
    this.statusScrambler?.setText(spec.metricValue, this.isReducedMotion);
  }

  private syncWaypointState(): void {
    const activeWp = this.getEffectiveWaypoint();

    this.cardsByWaypoint.forEach((card, id) => {
      const isActive = id === activeWp;
      card.setAttribute('data-active', isActive ? 'true' : 'false');
    });

    this.navBtnsByWaypoint.forEach((btn, id) => {
      const isActive = id === activeWp;
      btn.setAttribute('aria-current', isActive ? 'step' : 'false');
      btn.setAttribute('data-active', isActive ? 'true' : 'false');
    });

    this.mobileTabsByWaypoint.forEach((btn, id) => {
      const isActive = id === activeWp;
      btn.setAttribute('aria-selected', isActive ? 'true' : 'false');
      btn.setAttribute('data-active', isActive ? 'true' : 'false');
    });

    const spec = WAYPOINT_HUD_SPECS.find((s) => s.id === (activeWp ?? 'wp-1'));
    if (spec) {
      if (this.mobileIndexEl) this.mobileIndexEl.textContent = spec.index;
      if (this.mobileTitleEl) this.mobileTitleEl.textContent = spec.title;
      if (this.mobileMetricEl) this.mobileMetricEl.textContent = spec.metricValue;
      if (this.mobileSummaryEl) this.mobileSummaryEl.textContent = spec.summary;
      if (this.mobileInspectBtn) this.mobileInspectBtn.dataset.dhOpenDossier = spec.id;
    }
  }

  private updateLeaderGeometry(): void {
    if (!this.leaderSvgEl || !this.leaderLineEl || !this.leaderDotEl || !this.frameEl) return;

    const vw = this.cachedViewportW;
    const vh = this.cachedViewportH;
    const isPortraitOrMobile = vw <= 768 || vh > vw * 1.05;
    if (isPortraitOrMobile) {
      this.leaderSvgEl.style.opacity = '0';
      return;
    }

    const frameRect = this.cachedFrameRect;
    if (!frameRect || frameRect.width <= 1) {
      this.leaderSvgEl.style.opacity = '0';
      return;
    }

    // Part 2 active hovered social card -> point up to hologram projector core base.
    if (this.lastProgress >= 0.72 && this.hoveredSocial) {
      const cardRect = this.cachedSocialRects.get(this.hoveredSocial);
      if (!cardRect || cardRect.width <= 1) {
        this.leaderSvgEl.style.opacity = '0';
        return;
      }

      this.leaderSvgEl.setAttribute('viewBox', `0 0 ${vw} ${vh}`);
      const anchorX = frameRect.left + (HOLO_EMITTER_ANCHOR_X_PCT / 100) * frameRect.width;
      const anchorY = frameRect.top + (HOLO_EMITTER_ANCHOR_Y_PCT / 100) * frameRect.height;
      const edgeX = cardRect.left + cardRect.width * 0.5;
      const edgeY = cardRect.top;

      this.leaderLineEl.setAttribute(
        'points',
        computeLeaderPoints(anchorX, anchorY, edgeX, edgeY, 'bottom')
      );
      this.leaderDotEl.setAttribute('cx', anchorX.toFixed(1));
      this.leaderDotEl.setAttribute('cy', anchorY.toFixed(1));
      this.leaderRingEl?.setAttribute('cx', anchorX.toFixed(1));
      this.leaderRingEl?.setAttribute('cy', anchorY.toFixed(1));
      this.leaderSvgEl.style.opacity = smoothstep(0.68, 0.78, this.lastProgress).toFixed(4);
      return;
    }

    // Part 1 active hook waypoint -> point directly at part of the animated hook.
    const activeWp = this.getEffectiveWaypoint();
    if (!activeWp || this.lastProgress >= 0.56) {
      this.leaderSvgEl.style.opacity = '0';
      return;
    }

    const spec = WAYPOINT_HUD_SPECS.find((s) => s.id === activeWp);
    const cardRect = spec ? this.cachedCardRects.get(spec.id) : undefined;
    if (!spec || !cardRect || cardRect.width <= 1) {
      this.leaderSvgEl.style.opacity = '0';
      return;
    }

    this.leaderSvgEl.setAttribute('viewBox', `0 0 ${vw} ${vh}`);
    const anchorX = frameRect.left + (spec.anchorXPct / 100) * frameRect.width;
    const anchorY = frameRect.top + (spec.anchorYPct / 100) * frameRect.height;
    const cardIsRight = spec.corner === 'top-right' || spec.corner === 'bottom-right';
    const cardEdgeX = cardIsRight ? cardRect.left : cardRect.right;
    const cardEdgeY = cardRect.top + cardRect.height * 0.42;

    this.leaderLineEl.setAttribute(
      'points',
      computeLeaderPoints(anchorX, anchorY, cardEdgeX, cardEdgeY, cardIsRight ? 'right' : 'left')
    );
    this.leaderDotEl.setAttribute('cx', anchorX.toFixed(1));
    this.leaderDotEl.setAttribute('cy', anchorY.toFixed(1));
    this.leaderRingEl?.setAttribute('cx', anchorX.toFixed(1));
    this.leaderRingEl?.setAttribute('cy', anchorY.toFixed(1));

    const fadeOut = 1 - smoothstep(0.5, 0.56, this.lastProgress);
    this.leaderSvgEl.style.opacity = clamp01(fadeOut).toFixed(4);
  }

  private openDossier(waypointId: DeadHookWaypointId, triggerEl: HTMLElement): void {
    const spec = WAYPOINT_HUD_SPECS.find((s) => s.id === waypointId);
    if (!spec || !this.modalEl) return;

    this.lastFocusedTrigger = triggerEl;
    this.isModalOpen = true;

    if (this.modalIndexEl) this.modalIndexEl.textContent = `NODE // ${spec.index}`;
    if (this.modalTitleEl) this.modalTitleEl.textContent = spec.title;
    if (this.modalSummaryEl) this.modalSummaryEl.textContent = spec.summary;

    if (this.modalSpecListEl) {
      this.modalSpecListEl.replaceChildren();
      for (const item of spec.dossierSpec) {
        const dt = document.createElement('dt');
        dt.className = 'dh-dossier-term';
        dt.textContent = item.k;

        const dd = document.createElement('dd');
        dd.className = 'dh-dossier-val';
        dd.textContent = item.v;

        this.modalSpecListEl.append(dt, dd);
      }
    }

    this.modalEl.setAttribute('data-open', 'true');
    this.modalEl.setAttribute('aria-hidden', 'false');
    this.options.onDossierToggle?.(true);
    this.modalCloseBtn?.focus();
  }

  private closeDossier(): void {
    if (!this.modalEl || !this.isModalOpen) return;
    this.isModalOpen = false;
    this.modalEl.setAttribute('data-open', 'false');
    this.modalEl.setAttribute('aria-hidden', 'true');
    this.options.onDossierToggle?.(false);
    this.lastFocusedTrigger?.focus();
    this.lastFocusedTrigger = null;
  }

  public dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.abortController.abort();
    this.resizeObserver?.disconnect();
    this.resizeObserver = null;
    for (const scrambler of this.scramblers) {
      scrambler.dispose();
    }
    this.scramblers.length = 0;
  }
}

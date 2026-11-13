// frontend/src/debug/AlignmentDebugOverlay.ts
import {
  DEFAULT_HOLOGRAM_CALIBRATION,
  applyHologramCalibrationCssVars,
  type HologramBlendMode,
  type HologramCalibration,
} from '../config/sceneAssets';
import type { RenderMode } from '../controllers/SceneCompositorController';

export interface AlignmentDebugOverlayOptions {
  readonly frameEl: HTMLElement;
  readonly initialCalibration?: Readonly<HologramCalibration>;
  readonly onCalibrationChange?: (cal: HologramCalibration) => void;
  readonly onRenderModeSelect?: (mode: RenderMode | 'auto') => void;
}

interface SliderField {
  readonly key: keyof Omit<HologramCalibration, 'blendMode'>;
  readonly label: string;
  readonly min: number;
  readonly max: number;
  readonly step: number;
  readonly unit: string;
}

const SLIDER_FIELDS: readonly SliderField[] = [
  { key: 'left', label: 'Hologram Left', min: 10, max: 70, step: 0.1, unit: '%' },
  { key: 'top', label: 'Hologram Top', min: 0, max: 50, step: 0.1, unit: '%' },
  { key: 'width', label: 'Hologram Width', min: 8, max: 50, step: 0.1, unit: '%' },
  { key: 'height', label: 'Hologram Height', min: 20, max: 90, step: 0.1, unit: '%' },
  { key: 'scale', label: 'Hologram Scale', min: 0.5, max: 1.6, step: 0.01, unit: 'x' },
  { key: 'opacity', label: 'Hologram Opacity', min: 0, max: 1, step: 0.02, unit: '' },
  { key: 'feather', label: 'Mask Feather', min: 55, max: 100, step: 0.5, unit: '%' },
];

/**
 * Render a lazy-loaded ?debug=true calibration panel for Part 2 mask and hologram bounds.
 */
export class AlignmentDebugOverlay {
  private readonly options: AlignmentDebugOverlayOptions;
  private readonly abortController = new AbortController();
  private readonly panelEl: HTMLElement;
  private readonly inputs = new Map<keyof Omit<HologramCalibration, 'blendMode'>, HTMLInputElement>();
  private readonly valueLabels = new Map<
    keyof Omit<HologramCalibration, 'blendMode'>,
    HTMLElement
  >();
  private blendSelectEl: HTMLSelectElement | null = null;
  private modeSelectEl: HTMLSelectElement | null = null;
  private calibration: HologramCalibration;
  private disposed = false;

  public constructor(options: AlignmentDebugOverlayOptions) {
    this.options = options;
    this.calibration = {
      ...(options.initialCalibration ?? DEFAULT_HOLOGRAM_CALIBRATION),
    };

    this.panelEl = document.createElement('aside');
    this.panelEl.id = 'dh-debug-panel';
    this.panelEl.className = 'dh-debug-panel';
    this.panelEl.setAttribute('aria-label', 'Scene Alignment Debug Overlay');

    this.buildDom();
    document.body.appendChild(this.panelEl);
    applyHologramCalibrationCssVars(this.options.frameEl, this.calibration);
  }

  private buildDom(): void {
    const signal = this.abortController.signal;

    const header = document.createElement('div');
    header.className = 'dh-debug-header';

    const title = document.createElement('span');
    title.className = 'dh-debug-title';
    title.textContent = 'COMPOSITE CALIBRATION';

    const guideBtn = document.createElement('button');
    guideBtn.type = 'button';
    guideBtn.className = 'dh-debug-btn';
    guideBtn.textContent = 'Guides';
    guideBtn.addEventListener(
      'click',
      () => {
        const next = this.options.frameEl.getAttribute('data-debug-guides') !== 'true';
        this.options.frameEl.setAttribute('data-debug-guides', next ? 'true' : 'false');
      },
      { signal }
    );

    header.append(title, guideBtn);
    this.panelEl.appendChild(header);

    const layerRow = document.createElement('div');
    layerRow.className = 'dh-debug-layers';
    const layerDefs: readonly { readonly layer: string; readonly label: string }[] = [
      { layer: 'p1', label: 'P1 FX' },
      { layer: '1', label: 'L1 BG' },
      { layer: '2', label: 'L2 Base' },
      { layer: '3', label: 'L3 Holo' },
    ];
    for (const def of layerDefs) {
      const wrap = document.createElement('label');
      wrap.className = 'dh-debug-check';
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.checked = true;
      cb.addEventListener(
        'change',
        () => {
          document.querySelectorAll<HTMLElement>(`[data-dh-layer="${def.layer}"]`).forEach((el) => {
            el.setAttribute('data-debug-hidden', cb.checked ? 'false' : 'true');
          });
        },
        { signal }
      );
      const span = document.createElement('span');
      span.textContent = def.label;
      wrap.append(cb, span);
      layerRow.appendChild(wrap);
    }
    this.panelEl.appendChild(layerRow);

    for (const field of SLIDER_FIELDS) {
      const row = document.createElement('div');
      row.className = 'dh-debug-row';

      const meta = document.createElement('div');
      meta.className = 'dh-debug-row-meta';

      const lbl = document.createElement('label');
      lbl.textContent = field.label;

      const valEl = document.createElement('span');
      valEl.className = 'dh-debug-val';
      valEl.textContent = `${this.calibration[field.key]}${field.unit}`;

      meta.append(lbl, valEl);

      const input = document.createElement('input');
      input.type = 'range';
      input.min = String(field.min);
      input.max = String(field.max);
      input.step = String(field.step);
      input.value = String(this.calibration[field.key]);

      input.addEventListener(
        'input',
        () => {
          const num = Number(input.value);
          this.calibration[field.key] = num;
          valEl.textContent = `${num}${field.unit}`;
          applyHologramCalibrationCssVars(this.options.frameEl, this.calibration);
          this.options.onCalibrationChange?.({ ...this.calibration });
        },
        { signal }
      );

      this.inputs.set(field.key, input);
      this.valueLabels.set(field.key, valEl);
      row.append(meta, input);
      this.panelEl.appendChild(row);
    }

    const selectGrid = document.createElement('div');
    selectGrid.className = 'dh-debug-selects';

    const blendSelect = document.createElement('select');
    blendSelect.className = 'dh-debug-select';
    for (const mode of ['screen', 'plus-lighter'] as const) {
      const opt = document.createElement('option');
      opt.value = mode;
      opt.textContent = `Blend: ${mode}`;
      opt.selected = this.calibration.blendMode === mode;
      blendSelect.appendChild(opt);
    }
    blendSelect.addEventListener(
      'change',
      () => {
        this.calibration.blendMode = blendSelect.value as HologramBlendMode;
        applyHologramCalibrationCssVars(this.options.frameEl, this.calibration);
        this.options.onCalibrationChange?.({ ...this.calibration });
      },
      { signal }
    );
    this.blendSelectEl = blendSelect;

    const modeSelect = document.createElement('select');
    modeSelect.className = 'dh-debug-select';
    for (const rm of ['auto', 'dom', 'canvas'] as const) {
      const opt = document.createElement('option');
      opt.value = rm;
      opt.textContent = `Render: ${rm}`;
      modeSelect.appendChild(opt);
    }
    modeSelect.addEventListener(
      'change',
      () => {
        this.options.onRenderModeSelect?.(modeSelect.value as RenderMode | 'auto');
      },
      { signal }
    );
    this.modeSelectEl = modeSelect;

    selectGrid.append(blendSelect, modeSelect);
    this.panelEl.appendChild(selectGrid);

    const actions = document.createElement('div');
    actions.className = 'dh-debug-actions';

    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'dh-debug-btn';
    copyBtn.textContent = 'Copy CSS';
    copyBtn.addEventListener(
      'click',
      async () => {
        const cssBlock = [
          `--holo-left: ${this.calibration.left}%;`,
          `--holo-top: ${this.calibration.top}%;`,
          `--holo-width: ${this.calibration.width}%;`,
          `--holo-height: ${this.calibration.height}%;`,
          `--holo-scale: ${this.calibration.scale};`,
          `--holo-opacity: ${this.calibration.opacity};`,
          `--holo-feather: ${this.calibration.feather}%;`,
          `--holo-blend: ${this.calibration.blendMode};`,
        ].join('\n');
        try {
          await navigator.clipboard.writeText(cssBlock);
          copyBtn.textContent = 'Copied';
          window.setTimeout(() => {
            if (!this.disposed) copyBtn.textContent = 'Copy CSS';
          }, 1200);
        } catch {
          copyBtn.textContent = 'Logged';
        }
      },
      { signal }
    );

    const resetBtn = document.createElement('button');
    resetBtn.type = 'button';
    resetBtn.className = 'dh-debug-btn';
    resetBtn.textContent = 'Reset';
    resetBtn.addEventListener(
      'click',
      () => {
        this.calibration = { ...DEFAULT_HOLOGRAM_CALIBRATION };
        for (const field of SLIDER_FIELDS) {
          const inp = this.inputs.get(field.key);
          const lbl = this.valueLabels.get(field.key);
          if (inp) inp.value = String(this.calibration[field.key]);
          if (lbl) lbl.textContent = `${this.calibration[field.key]}${field.unit}`;
        }
        if (this.blendSelectEl) this.blendSelectEl.value = this.calibration.blendMode;
        if (this.modeSelectEl) this.modeSelectEl.value = 'auto';
        document.querySelectorAll<HTMLElement>('[data-dh-layer]').forEach((el) => {
          el.setAttribute('data-debug-hidden', 'false');
        });
        applyHologramCalibrationCssVars(this.options.frameEl, this.calibration);
        this.options.onCalibrationChange?.({ ...this.calibration });
      },
      { signal }
    );

    actions.append(copyBtn, resetBtn);
    this.panelEl.appendChild(actions);
  }

  public dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.abortController.abort();
    this.options.frameEl.removeAttribute('data-debug-guides');
    document.querySelectorAll<HTMLElement>('[data-dh-layer]').forEach((el) => {
      el.removeAttribute('data-debug-hidden');
    });
    this.panelEl.remove();
  }
}

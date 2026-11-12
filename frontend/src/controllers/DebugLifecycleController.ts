// frontend/src/controllers/DebugLifecycleController.ts
import * as THREE from 'three';
import type GUI from 'lil-gui';
import type { DeadHookWaypointId } from './ScrollExperienceController';

export type DebugWaypointId = DeadHookWaypointId;

export interface QuantumDebugState {
  atomCoreIor: number;
  coreDispersion: number;
  glassTransmission: number;
  plasmaFbmSpeed: number;
  arcJitterAmplitude: number;
  bloomStrength: number;
  bloomThreshold: number;
  bloomRadius: number;
  cameraOffsetX: number;
  cameraOffsetY: number;
  cameraOffsetZ: number;
  activeWaypoint: DebugWaypointId;
}

export const DEFAULT_QUANTUM_DEBUG_STATE: Readonly<QuantumDebugState> = {
  atomCoreIor: 1.65,
  coreDispersion: 0.08,
  glassTransmission: 0.96,
  plasmaFbmSpeed: 1.0,
  arcJitterAmplitude: 0.28,
  bloomStrength: 1.15,
  bloomThreshold: 0.85,
  bloomRadius: 0.45,
  cameraOffsetX: 0.0,
  cameraOffsetY: 0.0,
  cameraOffsetZ: 0.0,
  activeWaypoint: 'wp-1',
};

export interface DebugLifecycleCallbacks {
  readonly onShaderParamChange?: (state: QuantumDebugState) => void;
  readonly onBloomParamChange?: (state: QuantumDebugState) => void;
  readonly onCameraOffsetChange?: (x: number, y: number, z: number) => void;
  readonly onJumpWaypoint?: (waypointId: DebugWaypointId) => void;
  readonly onResetDefaults?: (state: QuantumDebugState) => void;
}

interface BloomPassLike {
  dispose?: () => void;
  materialHighPassFilter?: THREE.Material;
  compositeMaterial?: THREE.Material;
  separableBlurMaterials?: THREE.Material[];
  renderTargetsHorizontal?: THREE.WebGLRenderTarget[];
  renderTargetsVertical?: THREE.WebGLRenderTarget[];
  renderTargetBright?: THREE.WebGLRenderTarget;
}

interface PassLike {
  dispose?: () => void;
  material?: THREE.Material;
  fsQuad?: { dispose?: () => void; material?: THREE.Material };
}

export interface GpuDisposalTarget {
  readonly scene?: THREE.Scene | null;
  readonly renderer?: THREE.WebGLRenderer | null;
  readonly composer?: { dispose?: () => void; passes?: unknown[] } | null;
  readonly envRenderTarget?: THREE.WebGLRenderTarget | null;
  readonly composerRenderTarget?: THREE.WebGLRenderTarget | null;
  readonly pmremGenerator?: THREE.PMREMGenerator | null;
  readonly bloomPass?: BloomPassLike | null;
  readonly extraDisposables?: ReadonlyArray<{ dispose: () => void } | null | undefined>;
}

const TEXTURE_PROP_KEYS = [
  'map',
  'alphaMap',
  'aoMap',
  'bumpMap',
  'displacementMap',
  'emissiveMap',
  'envMap',
  'lightMap',
  'metalnessMap',
  'normalMap',
  'roughnessMap',
  'specularColorMap',
  'specularIntensityMap',
  'thicknessMap',
  'transmissionMap',
  'clearcoatMap',
  'clearcoatNormalMap',
  'clearcoatRoughnessMap',
  'iridescenceMap',
  'iridescenceThicknessMap',
  'sheenColorMap',
  'sheenRoughnessMap',
] as const;

function disposeMaterialAndTextures(mat: THREE.Material, seen: Set<unknown>): void {
  if (seen.has(mat)) return;
  seen.add(mat);

  const rec = mat as unknown as Record<string, unknown>;
  for (const key of TEXTURE_PROP_KEYS) {
    const tex = rec[key];
    if (tex instanceof THREE.Texture && !seen.has(tex)) {
      seen.add(tex);
      tex.dispose();
    }
  }

  if (mat instanceof THREE.ShaderMaterial && mat.uniforms) {
    for (const uniform of Object.values(mat.uniforms)) {
      if (uniform && uniform.value instanceof THREE.Texture && !seen.has(uniform.value)) {
        seen.add(uniform.value);
        uniform.value.dispose();
      }
    }
  }

  mat.dispose();
}

/**
 * Manage the ?debug=true lil-gui panel and strict Three r170 GPU cleanup.
 */
export class DebugLifecycleController {
  private readonly callbacks: DebugLifecycleCallbacks;
  private readonly state: QuantumDebugState = { ...DEFAULT_QUANTUM_DEBUG_STATE };
  private readonly disposalTasks: Array<() => void> = [];
  private gui: GUI | null = null;
  private disposed = false;

  public constructor(callbacks: DebugLifecycleCallbacks = {}) {
    this.callbacks = callbacks;
  }

  public isDebugEnabled(): boolean {
    if (typeof window === 'undefined') return false;
    return new URLSearchParams(window.location.search).get('debug') === 'true';
  }

  public getState(): Readonly<QuantumDebugState> {
    return this.state;
  }

  public setActiveWaypointSync(wpId: DebugWaypointId | null): void {
    if (wpId) {
      this.state.activeWaypoint = wpId;
    }
  }

  public registerDisposalTask(task: () => void): void {
    if (!this.disposed) {
      this.disposalTasks.push(task);
    }
  }

  public async init(): Promise<void> {
    if (this.disposed || !this.isDebugEnabled()) {
      return;
    }

    const mod = await import('lil-gui');
    if (this.disposed) return;

    const GuiCtor = mod.default;
    const gui = new GuiCtor({ title: 'DeadHook // Quantum Lab', width: 300 });
    this.gui = gui;

    const emitShader = () => this.callbacks.onShaderParamChange?.({ ...this.state });
    const emitBloom = () => this.callbacks.onBloomParamChange?.({ ...this.state });
    const emitOffset = () =>
      this.callbacks.onCameraOffsetChange?.(
        this.state.cameraOffsetX,
        this.state.cameraOffsetY,
        this.state.cameraOffsetZ
      );

    const fCore = gui.addFolder('Atom Core & Glass');
    fCore.add(this.state, 'atomCoreIor', 1.1, 2.4, 0.01).name('Atom Core IOR').onChange(emitShader);
    fCore
      .add(this.state, 'coreDispersion', 0.0, 0.4, 0.01)
      .name('Core Dispersion')
      .onChange(emitShader);
    fCore
      .add(this.state, 'glassTransmission', 0.5, 1.0, 0.01)
      .name('Glass Transmission')
      .onChange(emitShader);
    fCore
      .add(this.state, 'plasmaFbmSpeed', 0.1, 3.0, 0.05)
      .name('Plasma fBm Speed')
      .onChange(emitShader);
    fCore
      .add(this.state, 'arcJitterAmplitude', 0.0, 1.0, 0.02)
      .name('Arc Jitter Amplitude')
      .onChange(emitShader);

    const fBloom = gui.addFolder('UnrealBloom');
    fBloom
      .add(this.state, 'bloomStrength', 0.0, 3.0, 0.05)
      .name('Bloom Strength')
      .onChange(emitBloom);
    fBloom
      .add(this.state, 'bloomThreshold', 0.2, 1.5, 0.02)
      .name('Bloom Threshold')
      .onChange(emitBloom);
    fBloom
      .add(this.state, 'bloomRadius', 0.0, 1.5, 0.02)
      .name('Bloom Radius')
      .onChange(emitBloom);

    const fCam = gui.addFolder('Camera Waypoint Offsets');
    fCam
      .add(this.state, 'cameraOffsetX', -6.0, 6.0, 0.1)
      .name('Offset X')
      .onChange(emitOffset);
    fCam
      .add(this.state, 'cameraOffsetY', -6.0, 6.0, 0.1)
      .name('Offset Y')
      .onChange(emitOffset);
    fCam
      .add(this.state, 'cameraOffsetZ', -8.0, 8.0, 0.1)
      .name('Offset Z')
      .onChange(emitOffset);

    const actions = {
      jumpWp1: () => this.jumpTo('wp-1'),
      jumpWp2: () => this.jumpTo('wp-2'),
      jumpWp3: () => this.jumpTo('wp-3'),
      jumpWp4: () => this.jumpTo('wp-4'),
      reset: () => this.resetToDefaults(),
    };
    fCam.add(actions, 'jumpWp1').name('Jump WP-01 (Hero)');
    fCam.add(actions, 'jumpWp2').name('Jump WP-02 (Core)');
    fCam.add(actions, 'jumpWp3').name('Jump WP-03 (Conduit)');
    fCam.add(actions, 'jumpWp4').name('Jump WP-04 (DLQ)');
    gui.add(actions, 'reset').name('Reset Defaults');

    gui.close();
  }

  private jumpTo(wpId: DebugWaypointId): void {
    this.state.activeWaypoint = wpId;
    this.callbacks.onJumpWaypoint?.(wpId);
    this.gui?.controllersRecursive().forEach((c) => c.updateDisplay());
  }

  private resetToDefaults(): void {
    Object.assign(this.state, DEFAULT_QUANTUM_DEBUG_STATE);
    const snapshot = { ...this.state };
    this.callbacks.onShaderParamChange?.(snapshot);
    this.callbacks.onBloomParamChange?.(snapshot);
    this.callbacks.onCameraOffsetChange?.(
      snapshot.cameraOffsetX,
      snapshot.cameraOffsetY,
      snapshot.cameraOffsetZ
    );
    this.callbacks.onResetDefaults?.(snapshot);
    this.gui?.controllersRecursive().forEach((c) => c.updateDisplay());
  }

  /**
   * Release Three r170 render targets, leaked UnrealBloomPass materials, and textures.
   */
  public static disposeAllGpuResources(targets: GpuDisposalTarget): void {
    const seen = new Set<unknown>();

    if (targets.extraDisposables) {
      for (const item of targets.extraDisposables) {
        if (item && !seen.has(item)) {
          seen.add(item);
          item.dispose();
        }
      }
    }

    const bloom = targets.bloomPass;
    if (bloom) {
      bloom.materialHighPassFilter?.dispose();
      bloom.compositeMaterial?.dispose();
      bloom.separableBlurMaterials?.forEach((m) => m.dispose());
      bloom.renderTargetsHorizontal?.forEach((rt) => rt.dispose());
      bloom.renderTargetsVertical?.forEach((rt) => rt.dispose());
      bloom.renderTargetBright?.dispose();
      bloom.dispose?.();
    }

    const composer = targets.composer;
    if (composer) {
      if (Array.isArray(composer.passes)) {
        for (const rawPass of composer.passes) {
          const pass = rawPass as PassLike | null;
          if (!pass || seen.has(pass)) continue;
          seen.add(pass);
          if (pass.material) disposeMaterialAndTextures(pass.material, seen);
          if (pass.fsQuad?.material) disposeMaterialAndTextures(pass.fsQuad.material, seen);
          pass.fsQuad?.dispose?.();
          pass.dispose?.();
        }
      }
      composer.dispose?.();
    }

    targets.composerRenderTarget?.dispose();
    targets.envRenderTarget?.dispose();
    targets.pmremGenerator?.dispose();

    const scene = targets.scene;
    if (scene) {
      scene.traverse((obj) => {
        const mesh = obj as {
          geometry?: THREE.BufferGeometry;
          material?: THREE.Material | THREE.Material[];
        };
        if (mesh.geometry && !seen.has(mesh.geometry)) {
          seen.add(mesh.geometry);
          mesh.geometry.dispose();
        }
        if (mesh.material) {
          const list = Array.isArray(mesh.material) ? mesh.material : [mesh.material];
          for (const mat of list) {
            disposeMaterialAndTextures(mat, seen);
          }
        }
      });

      if (scene.environment instanceof THREE.Texture && !seen.has(scene.environment)) {
        seen.add(scene.environment);
        scene.environment.dispose();
      }
      scene.environment = null;
      if (scene.background instanceof THREE.Texture && !seen.has(scene.background)) {
        seen.add(scene.background);
        scene.background.dispose();
      }
      scene.clear();
    }

    if (targets.renderer) {
      targets.renderer.renderLists?.dispose();
      targets.renderer.dispose();
    }
  }

  public dispose(): void {
    if (this.disposed) return;
    this.disposed = true;

    for (const task of this.disposalTasks) {
      try {
        task();
      } catch {
        // Ignore teardown exceptions during page unload
      }
    }
    this.disposalTasks.length = 0;

    if (this.gui) {
      this.gui.destroy();
      this.gui = null;
    }
  }
}

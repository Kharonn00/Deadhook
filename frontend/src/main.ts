// frontend/src/main.ts
import * as THREE from 'three';
import { EffectComposer } from 'three/examples/jsm/postprocessing/EffectComposer.js';
import { RenderPass } from 'three/examples/jsm/postprocessing/RenderPass.js';
import { UnrealBloomPass } from 'three/examples/jsm/postprocessing/UnrealBloomPass.js';
import { ShaderPass } from 'three/examples/jsm/postprocessing/ShaderPass.js';
import { OutputPass } from 'three/examples/jsm/postprocessing/OutputPass.js';

import { MobileGpuAuditor, type MobileLodConfig } from './utils/MobileGpuAuditor';
import { AmbientAudioController } from './utils/AmbientAudio';
import { LensTransitionShader } from './shaders/QuantumShaders';
import { QuantumAtomSystem, VOID_BACKGROUND_HEX } from './systems/QuantumAtomSystem';
import {
  ScrollExperienceController,
  type WorldAnchorTarget,
} from './controllers/ScrollExperienceController';
import {
  DebugLifecycleController,
  type QuantumDebugState,
} from './controllers/DebugLifecycleController';
import {
  QuantumHudController,
  type CalloutId,
  type ProjectedCalloutAnchor,
} from './ui/QuantumHudController';

const FP16_TIME_WRAP_SEC = 3600.0;

/**
 * Coordinate the DeadHook WebGL2 canvas, shaders, scroll rig, and brutalist HUD.
 */
export class DeadHookQuantumExperience {
  private readonly hud: QuantumHudController;
  private readonly audio = new AmbientAudioController();
  private readonly debugController: DebugLifecycleController;

  private auditor: MobileGpuAuditor | null = null;
  private currentLod: MobileLodConfig | null = null;

  private renderer: THREE.WebGLRenderer | null = null;
  private scene: THREE.Scene | null = null;
  private camera: THREE.PerspectiveCamera | null = null;
  private atomSystem: QuantumAtomSystem | null = null;
  private scrollController: ScrollExperienceController | null = null;

  private composer: EffectComposer | null = null;
  private composerTarget: THREE.WebGLRenderTarget | null = null;
  private bloomPass: UnrealBloomPass | null = null;
  private lensPass: ShaderPass | null = null;

  private readonly raycaster = new THREE.Raycaster();
  private readonly pointerNdc = new THREE.Vector2(-10, -10);
  private pointerActive = false;

  private rafId: number | null = null;
  private preloaderTimerId: number | null = null;
  private resizeRafId: number | null = null;
  private lastTickMs = 0;
  private wrappedTimeSec = 0;
  private wasHoveringInteractive = false;
  private disposed = false;

  // Pre-allocated world anchor descriptors updated in place every frame.
  private readonly anchorTargets: readonly WorldAnchorTarget[] = [
    { id: 'stripe', worldPosition: new THREE.Vector3(), visibleWaypoints: ['wp-1'] },
    { id: 'shopify', worldPosition: new THREE.Vector3(), visibleWaypoints: ['wp-1'] },
    { id: 'github', worldPosition: new THREE.Vector3(), visibleWaypoints: ['wp-1'] },
    { id: 'twilio', worldPosition: new THREE.Vector3(), visibleWaypoints: ['wp-1'] },
    { id: 'core', worldPosition: new THREE.Vector3(), visibleWaypoints: ['wp-1', 'wp-2'] },
    { id: 'proxy', worldPosition: new THREE.Vector3(), visibleWaypoints: ['wp-3'] },
    { id: 'dlq', worldPosition: new THREE.Vector3(), visibleWaypoints: ['wp-4'] },
  ];

  public constructor() {
    this.hud = new QuantumHudController({
      onToggleSound: () => this.audio.toggle(),
      onJumpWaypoint: (_wpId, targetProgress) => {
        this.scrollController?.scrollToProgress(targetProgress);
      },
      onDossierOpenChange: (isOpen) => {
        this.scrollController?.setScrollLocked(isOpen);
        if (isOpen) {
          this.stopLoop();
        } else {
          this.startLoop();
        }
      },
    });

    this.debugController = new DebugLifecycleController({
      onShaderParamChange: (state) => this.applyDebugShaderState(state),
      onBloomParamChange: (state) => this.applyDebugBloomState(state),
      onCameraOffsetChange: (x, y, z) => {
        this.scrollController?.setCameraOffset(x, y, z);
      },
      onJumpWaypoint: (wpId) => {
        this.scrollController?.scrollToWaypoint(wpId);
      },
      onResetDefaults: (state) => {
        this.applyDebugShaderState(state);
        this.applyDebugBloomState(state);
        this.scrollController?.setCameraOffset(0, 0, 0);
      },
    });

    void this.bootstrap();
  }

  private async bootstrap(): Promise<void> {
    const canvas = document.querySelector<HTMLCanvasElement>('#dh-webgl-canvas');
    if (!canvas) {
      this.hud.showWebGlFallback('Canvas element #dh-webgl-canvas is missing.');
      return;
    }

    const glCheck = canvas.getContext('webgl2', {
      antialias: true,
      alpha: false,
      powerPreference: 'high-performance',
    });
    if (!glCheck) {
      this.hud.showWebGlFallback('WebGL2 acceleration is unavailable in this browser.');
      return;
    }

    try {
      this.hud.setPreloaderProgress(0.15);

      this.auditor = new MobileGpuAuditor({
        onVisibilityChange: (hidden) => {
          if (hidden) {
            this.stopLoop();
          } else if (!this.hud.isDossierOpen()) {
            this.startLoop();
          }
        },
      });
      const initialLod = this.auditor.getLodConfig();
      this.currentLod = initialLod;

      const renderer = new THREE.WebGLRenderer({
        canvas,
        context: glCheck,
        antialias: !initialLod.isMobile,
        powerPreference: 'high-performance',
        alpha: false,
      });
      renderer.setPixelRatio(initialLod.clampedDpr);
      renderer.setSize(initialLod.viewportWidth, initialLod.viewportHeight, false);
      renderer.setClearColor(new THREE.Color(VOID_BACKGROUND_HEX), 1.0);
      renderer.outputColorSpace = THREE.SRGBColorSpace;
      renderer.toneMapping = THREE.ACESFilmicToneMapping;
      renderer.toneMappingExposure = 1.1;
      this.renderer = renderer;

      const scene = new THREE.Scene();
      scene.background = new THREE.Color(VOID_BACKGROUND_HEX);
      scene.fog = new THREE.FogExp2(VOID_BACKGROUND_HEX, 0.018);
      this.scene = scene;

      const camera = new THREE.PerspectiveCamera(
        initialLod.verticalFovDeg,
        initialLod.aspect,
        0.1,
        220
      );
      camera.position.set(0, 1.4, 12.0);
      camera.lookAt(0, 0, 0);
      this.camera = camera;

      this.hud.setPreloaderProgress(0.35);

      this.atomSystem = new QuantumAtomSystem(renderer, scene, initialLod);
      this.hud.setPreloaderProgress(0.65);

      this.setupComposer(renderer, scene, camera, initialLod);

      // Compile scene programs during the preloader curtain so frame one stays smooth.
      renderer.compile(scene, camera);
      this.hud.setPreloaderProgress(0.85);

      this.scrollController = new ScrollExperienceController({
        camera,
        scrollProxySelector: '.scroll-proxy',
        viewportStageSelector: '.viewport-stage',
        cameraZMultiplier: initialLod.cameraPullbackMultiplier,
        prefersReducedMotion: initialLod.prefersReducedMotion,
      });

      this.bindRuntimeListeners(canvas);
      await this.debugController.init();
      this.hud.setPreloaderProgress(1.0);

      // Render one complete initial frame before lifting the curtain.
      this.renderSingleStep(performance.now(), true);

      this.preloaderTimerId = window.setTimeout(() => {
        this.preloaderTimerId = null;
        this.hud.hidePreloader();
      }, 180);

      this.startLoop();
    } catch {
      this.hud.showWebGlFallback('Unable to initialize WebGL2 shader pipeline.');
    }
  }

  private setupComposer(
    renderer: THREE.WebGLRenderer,
    scene: THREE.Scene,
    camera: THREE.PerspectiveCamera,
    lod: MobileLodConfig
  ): void {
    const w = Math.max(1, lod.viewportWidth);
    const h = Math.max(1, lod.viewportHeight);

    // Keep target dimensions in CSS pixels so EffectComposer applies pixelRatio once.
    const rt = new THREE.WebGLRenderTarget(w, h, {
      type: THREE.HalfFloatType,
      samples: lod.isMobile ? 0 : 4,
    });
    this.composerTarget = rt;

    const composer = new EffectComposer(renderer, rt);
    composer.setPixelRatio(lod.clampedDpr);
    composer.setSize(w, h);
    this.composer = composer;

    const renderPass = new RenderPass(scene, camera);
    composer.addPass(renderPass);

    const bloomW = Math.max(1, Math.floor(w * lod.bloomResolutionScale));
    const bloomH = Math.max(1, Math.floor(h * lod.bloomResolutionScale));
    const bloomPass = new UnrealBloomPass(
      new THREE.Vector2(bloomW, bloomH),
      1.15,
      0.45,
      0.85
    );
    bloomPass.enabled = lod.postProcessing.bloomEnabled;
    composer.addPass(bloomPass);
    this.bloomPass = bloomPass;

    const lensPass = new ShaderPass(LensTransitionShader);
    lensPass.uniforms.uTransition.value = 0.0;
    lensPass.uniforms.uTime.value = 0.0;
    composer.addPass(lensPass);
    this.lensPass = lensPass;

    const outputPass = new OutputPass();
    composer.addPass(outputPass);
  }

  private bindRuntimeListeners(canvas: HTMLCanvasElement): void {
    const onPointerMove = (ev: PointerEvent) => {
      if (this.disposed || this.currentLod?.isMobile) return;
      const w = Math.max(1, window.innerWidth);
      const h = Math.max(1, window.innerHeight);
      this.pointerNdc.x = (ev.clientX / w) * 2 - 1;
      this.pointerNdc.y = -(ev.clientY / h) * 2 + 1;
      this.pointerActive = ev.pointerType !== 'touch';
    };

    const onPointerLeave = () => {
      this.pointerActive = false;
      this.pointerNdc.set(-10, -10);
    };

    const onResize = () => {
      if (this.resizeRafId !== null || this.disposed) return;
      this.resizeRafId = window.requestAnimationFrame(() => {
        this.resizeRafId = null;
        this.handleResize();
      });
    };

    const onContextLost = (ev: Event) => {
      ev.preventDefault();
      this.stopLoop();
      this.hud.showWebGlFallback('Graphics device context lost. Reload to restore 3D view.');
    };

    const onUnload = () => this.dispose();

    window.addEventListener('pointermove', onPointerMove, { passive: true });
    window.addEventListener('pointerleave', onPointerLeave, { passive: true });
    window.addEventListener('resize', onResize, { passive: true });
    window.addEventListener('scroll', onResize, { passive: true, once: false });
    canvas.addEventListener('webglcontextlost', onContextLost);
    window.addEventListener('pagehide', onUnload);

    this.debugController.registerDisposalTask(() => {
      window.removeEventListener('pointermove', onPointerMove);
      window.removeEventListener('pointerleave', onPointerLeave);
      window.removeEventListener('resize', onResize);
      window.removeEventListener('scroll', onResize);
      canvas.removeEventListener('webglcontextlost', onContextLost);
      window.removeEventListener('pagehide', onUnload);
    });
  }

  private handleResize(): void {
    if (
      this.disposed ||
      !this.auditor ||
      !this.renderer ||
      !this.camera ||
      !this.composer
    ) {
      return;
    }

    const lod = this.auditor.getLodConfig();
    const prev = this.currentLod;
    const dimsChanged =
      !prev ||
      prev.viewportWidth !== lod.viewportWidth ||
      prev.viewportHeight !== lod.viewportHeight ||
      prev.clampedDpr !== lod.clampedDpr;

    this.currentLod = lod;

    if (!dimsChanged) {
      // Ensure scroll motion still triggers one render frame under reduced-motion mode.
      if (lod.prefersReducedMotion && !this.hud.isDossierOpen()) {
        this.renderSingleStep(performance.now(), true);
      }
      return;
    }

    this.camera.fov = lod.verticalFovDeg;
    this.camera.aspect = lod.aspect;
    this.camera.updateProjectionMatrix();

    this.renderer.setPixelRatio(lod.clampedDpr);
    this.renderer.setSize(lod.viewportWidth, lod.viewportHeight, false);

    this.composer.setPixelRatio(lod.clampedDpr);
    this.composer.setSize(lod.viewportWidth, lod.viewportHeight);

    if (this.bloomPass) {
      this.bloomPass.enabled = lod.postProcessing.bloomEnabled;
      this.bloomPass.resolution.set(
        Math.max(1, Math.floor(lod.viewportWidth * lod.bloomResolutionScale)),
        Math.max(1, Math.floor(lod.viewportHeight * lod.bloomResolutionScale))
      );
    }

    this.scrollController?.setViewportSize(lod.viewportWidth, lod.viewportHeight);
    this.scrollController?.setCameraZMultiplier(lod.cameraPullbackMultiplier);
    this.atomSystem?.applyLod(lod);
  }

  private applyDebugShaderState(state: QuantumDebugState): void {
    if (!this.atomSystem) return;
    this.atomSystem.setAtomCoreIor(state.atomCoreIor);
    this.atomSystem.setCoreDispersion(state.coreDispersion);
    this.atomSystem.setGlassTransmission(state.glassTransmission);
    this.atomSystem.setPlasmaFbmSpeed(state.plasmaFbmSpeed);
    this.atomSystem.setArcJitterAmplitude(state.arcJitterAmplitude);
  }

  private applyDebugBloomState(state: QuantumDebugState): void {
    if (!this.bloomPass) return;
    this.bloomPass.strength = state.bloomStrength;
    this.bloomPass.threshold = state.bloomThreshold;
    this.bloomPass.radius = state.bloomRadius;
  }

  private startLoop(): void {
    if (this.disposed || this.rafId !== null) return;
    this.lastTickMs = performance.now();

    const frame = (nowMs: number) => {
      this.rafId = null;
      if (this.disposed) return;

      this.renderSingleStep(nowMs, false);

      if (!this.auditor?.isPaused() && !this.hud.isDossierOpen()) {
        this.rafId = window.requestAnimationFrame(frame);
      }
    };

    this.rafId = window.requestAnimationFrame(frame);
  }

  private stopLoop(): void {
    if (this.rafId !== null) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
  }

  private renderSingleStep(nowMs: number, forceRender: boolean): void {
    if (
      this.disposed ||
      !this.auditor ||
      !this.atomSystem ||
      !this.scrollController ||
      !this.composer ||
      !this.camera
    ) {
      return;
    }

    if (!forceRender && !this.auditor.shouldRenderFrame(nowMs)) {
      return;
    }

    const dtRaw = this.lastTickMs > 0 ? (nowMs - this.lastTickMs) * 0.001 : 0.016;
    this.lastTickMs = nowMs;
    const dt = Math.min(0.05, Math.max(0, dtRaw));
    const motionScale = this.currentLod?.shaderUniforms.motionScale ?? 1.0;

    this.wrappedTimeSec = (this.wrappedTimeSec + dt * motionScale) % FP16_TIME_WRAP_SEC;

    if (this.pointerActive && !this.hud.isDossierOpen()) {
      this.raycaster.setFromCamera(this.pointerNdc, this.camera);
    }

    this.atomSystem.update(
      dt,
      this.wrappedTimeSec,
      this.pointerActive ? this.raycaster : undefined,
      this.pointerActive
    );

    const hoveringNow = this.atomSystem.isHoveringInteractive();
    if (hoveringNow && !this.wasHoveringInteractive) {
      this.audio.playMagneticTick(0.6);
    }
    this.wasHoveringInteractive = hoveringNow;

    const worldAnchors = this.atomSystem.getWaypointWorldAnchors();
    this.anchorTargets[0].worldPosition.copy(worldAnchors.emitters.stripe);
    this.anchorTargets[1].worldPosition.copy(worldAnchors.emitters.shopify);
    this.anchorTargets[2].worldPosition.copy(worldAnchors.emitters.github);
    this.anchorTargets[3].worldPosition.copy(worldAnchors.emitters.twilio);
    this.anchorTargets[4].worldPosition.copy(worldAnchors.coreLock);
    this.anchorTargets[5].worldPosition.copy(worldAnchors.conduitTap);
    this.anchorTargets[6].worldPosition.copy(worldAnchors.dlqTorus);

    const frameState = this.scrollController.update(dt, this.anchorTargets);

    if (this.lensPass) {
      this.lensPass.uniforms.uTransition.value = frameState.plungeTransitionStrength;
      this.lensPass.uniforms.uTime.value = this.wrappedTimeSec;
    }

    const callouts: ProjectedCalloutAnchor[] = frameState.projectedAnchors.map((a) => ({
      id: a.id as CalloutId,
      anchorX: a.anchorX,
      anchorY: a.anchorY,
      labelX: a.labelX,
      labelY: a.labelY,
      visible: a.visible,
    }));

    this.hud.update({
      uProgress: frameState.uProgress,
      activeWaypoint: frameState.activeWaypoint,
      isTransitioning: frameState.isTransitioning,
      coords: {
        x: frameState.cameraPosition.x,
        y: frameState.cameraPosition.y,
        z: frameState.cameraPosition.z,
      },
      callouts,
    });

    this.debugController.setActiveWaypointSync(frameState.activeWaypoint);
    this.composer.render();
  }

  public dispose(): void {
    if (this.disposed) return;
    this.disposed = true;

    this.stopLoop();
    if (this.preloaderTimerId !== null) {
      window.clearTimeout(this.preloaderTimerId);
      this.preloaderTimerId = null;
    }
    if (this.resizeRafId !== null) {
      window.cancelAnimationFrame(this.resizeRafId);
      this.resizeRafId = null;
    }

    this.debugController.dispose();
    this.scrollController?.dispose();
    this.hud.dispose();
    this.audio.dispose();
    this.auditor?.dispose();

    const envRt = this.atomSystem?.envRenderTarget ?? null;
    this.atomSystem?.dispose();

    DebugLifecycleController.disposeAllGpuResources({
      scene: this.scene,
      renderer: this.renderer,
      composer: this.composer,
      composerRenderTarget: this.composerTarget,
      envRenderTarget: envRt,
      bloomPass: this.bloomPass,
    });

    this.atomSystem = null;
    this.scrollController = null;
    this.composer = null;
    this.composerTarget = null;
    this.bloomPass = null;
    this.lensPass = null;
    this.scene = null;
    this.camera = null;
    this.renderer = null;
  }
}

let activeInstance: DeadHookQuantumExperience | null = null;

function mountQuantumExperience(): void {
  if (activeInstance) return;
  activeInstance = new DeadHookQuantumExperience();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', mountQuantumExperience, { once: true });
} else {
  mountQuantumExperience();
}

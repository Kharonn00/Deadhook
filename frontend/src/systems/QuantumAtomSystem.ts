// frontend/src/systems/QuantumAtomSystem.ts
import * as THREE from 'three';
import { RoomEnvironment } from 'three/examples/jsm/environments/RoomEnvironment.js';
import {
  CONDUIT_RIBBON_FRAGMENT_SHADER,
  CONDUIT_RIBBON_VERTEX_SHADER,
  DLQ_TORUS_FRAGMENT_SHADER,
  DLQ_TORUS_VERTEX_SHADER,
  DLQ_VORTEX_PARTICLE_FRAGMENT_SHADER,
  DLQ_VORTEX_PARTICLE_VERTEX_SHADER,
  ELECTRIC_ARC_FRAGMENT_SHADER,
  ELECTRIC_ARC_VERTEX_SHADER,
  EMITTER_CORONA_FRAGMENT_SHADER,
  EMITTER_CORONA_VERTEX_SHADER,
  PLASMA_NUCLEUS_FRAGMENT_SHADER,
  PLASMA_NUCLEUS_VERTEX_SHADER,
} from '../shaders/QuantumShaders';
import type { MobileLodConfig } from '../utils/MobileGpuAuditor';

export type EmitterProviderId = 'stripe' | 'shopify' | 'github' | 'twilio';

export const QUANTUM_STAGE_COORDS = {
  CORE_Y: 0.0,
  CONDUIT_TAP_Y: -28.0,
  DLQ_Y: -58.0,
} as const;

export interface QuantumUniformParams {
  readonly fbmSpeed: number;
  readonly arcJitterAmplitude: number;
  readonly coreIor: number;
  readonly coreDispersion: number;
  readonly glassTransmission: number;
  readonly progress: number;
  readonly hoverIntensity: number;
  readonly octaves: number;
}

export interface QuantumAtomOptions {
  readonly coreY?: number;
  readonly conduitTapY?: number;
  readonly dlqY?: number;
}

export interface WaypointWorldAnchors {
  readonly emitters: Record<EmitterProviderId, THREE.Vector3>;
  readonly coreLock: THREE.Vector3;
  readonly conduitTap: THREE.Vector3;
  readonly dlqTorus: THREE.Vector3;
}

interface EmitterSpec {
  readonly id: EmitterProviderId;
  readonly ringRadius: number;
  readonly ringTube: number;
  readonly tiltEuler: readonly [number, number, number];
  readonly initialAngle: number;
  readonly angularSpeed: number;
  readonly accentHex: string;
}

interface EmitterRuntime {
  readonly spec: EmitterSpec;
  readonly ringGroup: THREE.Group;
  readonly ringMesh: THREE.Mesh;
  readonly nodePivot: THREE.Group;
  readonly coreMesh: THREE.Mesh;
  readonly coreMaterial: THREE.MeshStandardMaterial;
  readonly coronaMaterial: THREE.ShaderMaterial;
  readonly gimbalMesh: THREE.Mesh;
  readonly arcCurve: THREE.CatmullRomCurve3;
  readonly arcGeometry: THREE.TubeGeometry;
  readonly arcMaterial: THREE.ShaderMaterial;
  readonly arcMesh: THREE.Mesh;
  angle: number;
  hoverFactor: number;
}

interface ConduitRuntime {
  readonly material: THREE.ShaderMaterial;
  readonly mesh: THREE.Mesh;
}

export const VOID_BACKGROUND_HEX = '#030508';
const ARC_TUBE_RADIUS = 0.052;
const CONDUIT_TUBE_RADIUS = 0.068;

// Keep outer emitter ring at 4.85m to match MobileGpuAuditor clearance bounds.
const EMITTER_SPECS: readonly EmitterSpec[] = [
  {
    id: 'stripe',
    ringRadius: 3.95,
    ringTube: 0.034,
    tiltEuler: [0.62, 0.25, 0.18],
    initialAngle: 0.35,
    angularSpeed: 0.42,
    accentHex: '#635BFF',
  },
  {
    id: 'shopify',
    ringRadius: 4.25,
    ringTube: 0.032,
    tiltEuler: [-0.74, 0.48, -0.32],
    initialAngle: 1.92,
    angularSpeed: -0.36,
    accentHex: '#38E8FF',
  },
  {
    id: 'github',
    ringRadius: 4.55,
    ringTube: 0.030,
    tiltEuler: [0.38, -0.82, 0.56],
    initialAngle: 3.48,
    angularSpeed: 0.31,
    accentHex: '#1E6BFF',
  },
  {
    id: 'twilio',
    ringRadius: 4.85,
    ringTube: 0.030,
    tiltEuler: [-0.46, -0.52, -0.78],
    initialAngle: 5.05,
    angularSpeed: -0.27,
    accentHex: '#8B5CF6',
  },
] as const;

/**
 * Configure PMREM RoomEnvironment and bind #030508 void background.
 */
export function configureQuantumEnvironment(
  renderer: THREE.WebGLRenderer,
  scene: THREE.Scene
): THREE.WebGLRenderTarget {
  const pmremGenerator = new THREE.PMREMGenerator(renderer);
  pmremGenerator.compileCubemapShader();

  const roomEnvironment = new RoomEnvironment();
  const envRenderTarget = pmremGenerator.fromScene(roomEnvironment, 0.04);

  scene.environment = envRenderTarget.texture;
  scene.background = new THREE.Color(VOID_BACKGROUND_HEX);

  roomEnvironment.dispose();
  pmremGenerator.dispose();

  return envRenderTarget;
}

/**
 * Generate a seamless procedural facet and micro-grain normal map.
 */
function createObsidianMicroNormalMap(size = 256): THREE.DataTexture {
  const siteCount = 28;
  const sitesX = new Float32Array(siteCount);
  const sitesY = new Float32Array(siteCount);
  const slopeX = new Float32Array(siteCount);
  const slopeY = new Float32Array(siteCount);

  const hash = (index: number, salt: number): number => {
    const raw = Math.sin(index * 127.1 + salt * 311.7) * 43758.5453123;
    return raw - Math.floor(raw);
  };

  for (let i = 0; i < siteCount; i++) {
    sitesX[i] = hash(i, 1.3);
    sitesY[i] = hash(i, 4.7);
    slopeX[i] = (hash(i, 9.1) - 0.5) * 0.36;
    slopeY[i] = (hash(i, 15.7) - 0.5) * 0.36;
  }

  const data = new Uint8Array(size * size * 4);

  for (let y = 0; y < size; y++) {
    const v = y / size;
    for (let x = 0; x < size; x++) {
      const u = x / size;

      let bestDistSq = Infinity;
      let bestSite = 0;
      for (let i = 0; i < siteCount; i++) {
        let dx = Math.abs(u - sitesX[i]);
        let dy = Math.abs(v - sitesY[i]);
        if (dx > 0.5) dx = 1.0 - dx;
        if (dy > 0.5) dy = 1.0 - dy;
        const distSq = dx * dx + dy * dy;
        if (distSq < bestDistSq) {
          bestDistSq = distSq;
          bestSite = i;
        }
      }

      const grainX = (hash(x * 19 + y * 53, 2.1) - 0.5) * 0.08;
      const grainY = (hash(x * 37 + y * 71, 6.4) - 0.5) * 0.08;

      const nx = slopeX[bestSite] + grainX;
      const ny = slopeY[bestSite] + grainY;
      const nz = 1.0;
      const invLen = 1.0 / Math.hypot(nx, ny, nz);

      const offset = (y * size + x) * 4;
      data[offset] = Math.round((nx * invLen * 0.5 + 0.5) * 255);
      data[offset + 1] = Math.round((ny * invLen * 0.5 + 0.5) * 255);
      data[offset + 2] = Math.round((nz * invLen * 0.5 + 0.5) * 255);
      data[offset + 3] = 255;
    }
  }

  const texture = new THREE.DataTexture(data, size, size, THREE.RGBAFormat);
  texture.wrapS = THREE.RepeatWrapping;
  texture.wrapT = THREE.RepeatWrapping;
  texture.magFilter = THREE.LinearFilter;
  texture.minFilter = THREE.LinearMipmapLinearFilter;
  texture.generateMipmaps = true;
  texture.colorSpace = THREE.NoColorSpace;
  texture.needsUpdate = true;
  return texture;
}

export class QuantumAtomSystem {
  public readonly group = new THREE.Group();
  public readonly envRenderTarget: THREE.WebGLRenderTarget;

  private readonly scene: THREE.Scene;
  private readonly isMobile: boolean;
  private readonly coreY: number;
  private readonly conduitTapY: number;
  private readonly dlqY: number;

  private readonly atomRoot = new THREE.Group();
  private readonly conduitRoot = new THREE.Group();
  private readonly dlqRoot = new THREE.Group();

  private readonly obsidianNormalMap: THREE.DataTexture;
  private readonly nucleusMaterial: THREE.ShaderMaterial;
  private readonly obsidianShellMaterial: THREE.MeshPhysicalMaterial;
  private readonly obsidianShellMesh: THREE.Mesh;
  private readonly ringMaterial: THREE.MeshStandardMaterial;

  private readonly emitters: EmitterRuntime[] = [];
  private readonly emitterHitMeshes: THREE.Mesh[] = [];
  private readonly conduits: ConduitRuntime[] = [];

  private readonly dlqFieldMaterial: THREE.ShaderMaterial;
  private readonly dlqVortexMaterial: THREE.ShaderMaterial;
  private readonly dlqCoilMeshes: THREE.Mesh[] = [];
  private readonly coreLight: THREE.PointLight;
  private readonly dlqLight: THREE.PointLight;

  private readonly coreLockMarker = new THREE.Object3D();
  private readonly conduitTapMarker = new THREE.Object3D();
  private readonly dlqTorusMarker = new THREE.Object3D();

  private readonly coreBoundingSphere = new THREE.Sphere(new THREE.Vector3(), 3.25);
  private readonly arcTubularSegments: number;
  private readonly arcRadialSegments: number;
  private readonly conduitTubularSegments: number;
  private readonly conduitRadialSegments: number;

  private readonly tempVecA = new THREE.Vector3();
  private readonly tempVecB = new THREE.Vector3();
  private readonly tempVecC = new THREE.Vector3();
  private readonly tempChord = new THREE.Vector3();
  private readonly tempPerpA = new THREE.Vector3();
  private readonly tempPerpB = new THREE.Vector3();
  private readonly tempUpRef = new THREE.Vector3();
  private readonly tempCurvePoint = new THREE.Vector3();
  private readonly tempNormal = new THREE.Vector3();
  private readonly tempHitPoint = new THREE.Vector3();

  private baseFbmSpeed = 0.45;
  private baseArcJitterAmplitude = 0.38;
  private currentProgress = 0;
  private coreHoverFactor = 0;
  private externalHoverOverride: number | null = null;
  private hoveredEmitterId: EmitterProviderId | null = null;
  private motionScale = 1.0;
  private disposed = false;

  constructor(
    renderer: THREE.WebGLRenderer,
    scene: THREE.Scene,
    lod: MobileLodConfig,
    options: QuantumAtomOptions = {}
  ) {
    this.scene = scene;
    this.isMobile = lod.isMobile;
    this.motionScale = lod.shaderUniforms.motionScale;
    this.coreY = options.coreY ?? QUANTUM_STAGE_COORDS.CORE_Y;
    this.conduitTapY = options.conduitTapY ?? QUANTUM_STAGE_COORDS.CONDUIT_TAP_Y;
    this.dlqY = options.dlqY ?? QUANTUM_STAGE_COORDS.DLQ_Y;

    this.arcTubularSegments = lod.tubeGeometry.tubularSegments;
    this.arcRadialSegments = lod.tubeGeometry.radialSegments;
    this.conduitTubularSegments = lod.tubeGeometry.tubularSegments;
    this.conduitRadialSegments = lod.tubeGeometry.radialSegments;

    this.envRenderTarget = configureQuantumEnvironment(renderer, scene);
    this.obsidianNormalMap = createObsidianMicroNormalMap(lod.envMapResolution);

    this.atomRoot.position.set(0, this.coreY, 0);
    this.dlqRoot.position.set(0, this.dlqY, 0);
    this.group.add(this.atomRoot, this.conduitRoot, this.dlqRoot);

    // 1. Build opaque HDR inner plasma nucleus for physical glass transmission.
    const geodesicDetail = this.isMobile ? 24 : 32;
    const nucleusGeo = new THREE.IcosahedronGeometry(2.5, geodesicDetail);
    this.nucleusMaterial = new THREE.ShaderMaterial({
      vertexShader: PLASMA_NUCLEUS_VERTEX_SHADER,
      fragmentShader: PLASMA_NUCLEUS_FRAGMENT_SHADER,
      transparent: false,
      depthWrite: true,
      uniforms: {
        uTime: { value: 0 },
        uFbmSpeed: { value: this.baseFbmSpeed },
        uProgress: { value: 0 },
        uHoverIntensity: { value: 0 },
        uOctaves: { value: lod.shaderUniforms.uOctaves },
      },
    });
    const nucleusMesh = new THREE.Mesh(nucleusGeo, this.nucleusMaterial);
    this.atomRoot.add(nucleusMesh);

    // 2. Build outer refractive obsidian-glass shell with micro-facet normals.
    const shellGeo = new THREE.IcosahedronGeometry(2.85, geodesicDetail);
    this.obsidianShellMaterial = new THREE.MeshPhysicalMaterial({
      color: new THREE.Color('#265387'),
      transmission: 0.96,
      ior: 1.65,
      thickness: 2.8,
      roughness: 0.012,
      dispersion: 0.08,
      clearcoat: 0.0,
      specularIntensity: 0.22,
      attenuationColor: new THREE.Color('#0c2a6b'),
      attenuationDistance: 4.0,
      envMapIntensity: 0.012,
      normalMap: this.obsidianNormalMap,
      normalScale: new THREE.Vector2(0.05, 0.05),
    });
    this.obsidianShellMesh = new THREE.Mesh(shellGeo, this.obsidianShellMaterial);
    this.atomRoot.add(this.obsidianShellMesh);

    // Keep the core lock marker stationary on the front-right glass limb.
    this.coreLockMarker.position.set(1.65, this.coreY + 1.05, 2.15);
    this.group.add(this.coreLockMarker);

    // 3. Build 4 tilted metallic orbital rings, emitter nodes, and electric arcs.
    this.ringMaterial = new THREE.MeshStandardMaterial({
      color: new THREE.Color('#8ba3c7'),
      metalness: 0.92,
      roughness: 0.16,
      envMapIntensity: 1.6,
    });
    this.buildOrbitalEmittersAndArcs();

    // 4. Build 8 Waypoint-3 superconducting proxy filaments along the Y and Z stage.
    this.buildSuperconductingConduits();

    this.conduitTapMarker.position.set(2.8, this.conduitTapY + 1.2, 3.8);
    this.conduitRoot.add(this.conduitTapMarker);

    // 5. Build Waypoint-4 Magnetic Containment Torus, quarantine vortex, and plinth.
    const { fieldMaterial, vortexMaterial } = this.buildDlqContainmentStage();
    this.dlqFieldMaterial = fieldMaterial;
    this.dlqVortexMaterial = vortexMaterial;

    this.dlqTorusMarker.position.set(2.4, 0.55, 3.15);
    this.dlqRoot.add(this.dlqTorusMarker);

    // 6. Add accent point lights and directional key/rim fills for metallic rings.
    this.coreLight = new THREE.PointLight('#38E8FF', 4.5, 22, 1.8);
    this.coreLight.position.set(0, 0, 0);
    this.atomRoot.add(this.coreLight);

    this.dlqLight = new THREE.PointLight('#8B5CF6', 4.5, 22, 1.8);
    this.dlqLight.position.set(0, 1.8, 0);
    this.dlqRoot.add(this.dlqLight);

    const keyLight = new THREE.DirectionalLight('#FFFFFF', 0.55);
    keyLight.position.set(6, 10, 8);
    const rimLight = new THREE.DirectionalLight('#38E8FF', 1.15);
    rimLight.position.set(-8, -4, -6);
    const fillLight = new THREE.DirectionalLight('#8B5CF6', 0.85);
    fillLight.position.set(7, -6, -7);
    this.group.add(keyLight, rimLight, fillLight);

    this.coreBoundingSphere.center.set(0, this.coreY, 0);
    this.scene.add(this.group);
    this.group.updateMatrixWorld(true);
  }

  private buildOrbitalEmittersAndArcs(): void {
    const coreSphereGeo = new THREE.SphereGeometry(0.24, 32, 32);
    const coronaSphereGeo = new THREE.SphereGeometry(0.46, 32, 32);
    const gimbalGeo = new THREE.TorusGeometry(0.36, 0.032, 32, 64);

    for (let i = 0; i < EMITTER_SPECS.length; i++) {
      const spec = EMITTER_SPECS[i];
      const ringGroup = new THREE.Group();
      ringGroup.rotation.set(spec.tiltEuler[0], spec.tiltEuler[1], spec.tiltEuler[2]);
      this.atomRoot.add(ringGroup);

      const ringGeo = new THREE.TorusGeometry(spec.ringRadius, spec.ringTube, 32, 128);
      const ringMesh = new THREE.Mesh(ringGeo, this.ringMaterial);
      ringGroup.add(ringMesh);

      const nodePivot = new THREE.Group();
      nodePivot.position.set(
        Math.cos(spec.initialAngle) * spec.ringRadius,
        Math.sin(spec.initialAngle) * spec.ringRadius,
        0
      );
      ringGroup.add(nodePivot);

      const coreMaterial = new THREE.MeshStandardMaterial({
        color: new THREE.Color('#0a1526'),
        emissive: new THREE.Color('#38E8FF'),
        emissiveIntensity: 1.45,
        metalness: 0.85,
        roughness: 0.14,
        transparent: false,
      });
      const coreMesh = new THREE.Mesh(coreSphereGeo, coreMaterial);
      coreMesh.userData.emitterId = spec.id;
      nodePivot.add(coreMesh);
      this.emitterHitMeshes.push(coreMesh);

      const gimbalMesh = new THREE.Mesh(gimbalGeo, this.ringMaterial);
      gimbalMesh.rotation.x = Math.PI * 0.35;
      nodePivot.add(gimbalMesh);

      const coronaMaterial = new THREE.ShaderMaterial({
        vertexShader: EMITTER_CORONA_VERTEX_SHADER,
        fragmentShader: EMITTER_CORONA_FRAGMENT_SHADER,
        transparent: true,
        depthWrite: false,
        blending: THREE.AdditiveBlending,
        uniforms: {
          uTime: { value: 0 },
          uHoverIntensity: { value: 0 },
          uColorAccent: { value: new THREE.Color(spec.accentHex) },
        },
      });
      const coronaMesh = new THREE.Mesh(coronaSphereGeo, coronaMaterial);
      nodePivot.add(coronaMesh);

      const seedPoints = [
        new THREE.Vector3(spec.ringRadius, 0, 0),
        new THREE.Vector3(spec.ringRadius * 0.85, 0.25, 0.15),
        new THREE.Vector3(spec.ringRadius * 0.72, -0.2, 0.25),
        new THREE.Vector3(spec.ringRadius * 0.58, 0.15, -0.15),
        new THREE.Vector3(2.52, 0, 0),
      ];
      const arcCurve = new THREE.CatmullRomCurve3(seedPoints, false, 'centripetal', 0.5);
      const arcGeometry = new THREE.TubeGeometry(
        arcCurve,
        this.arcTubularSegments,
        ARC_TUBE_RADIUS,
        this.arcRadialSegments,
        false
      );
      (arcGeometry.getAttribute('position') as THREE.BufferAttribute).setUsage(THREE.DynamicDrawUsage);
      (arcGeometry.getAttribute('normal') as THREE.BufferAttribute).setUsage(THREE.DynamicDrawUsage);

      const arcMaterial = new THREE.ShaderMaterial({
        vertexShader: ELECTRIC_ARC_VERTEX_SHADER,
        fragmentShader: ELECTRIC_ARC_FRAGMENT_SHADER,
        transparent: true,
        depthWrite: false,
        blending: THREE.AdditiveBlending,
        uniforms: {
          uTime: { value: 0 },
          uProgress: { value: 0 },
          uTubeRadius: { value: ARC_TUBE_RADIUS },
          uArcJitterAmplitude: { value: this.baseArcJitterAmplitude },
          uArcSeed: { value: i * 1.37 + 0.41 },
          uHoverIntensity: { value: 0 },
          uColorAccent: { value: new THREE.Color(spec.accentHex) },
        },
      });
      const arcMesh = new THREE.Mesh(arcGeometry, arcMaterial);
      arcMesh.frustumCulled = false;
      this.atomRoot.add(arcMesh);

      this.emitters.push({
        spec,
        ringGroup,
        ringMesh,
        nodePivot,
        coreMesh,
        coreMaterial,
        coronaMaterial,
        gimbalMesh,
        arcCurve,
        arcGeometry,
        arcMaterial,
        arcMesh,
        angle: spec.initialAngle,
        hoverFactor: 0,
      });
    }
  }

  private buildSuperconductingConduits(): void {
    const filamentCount = 8;
    const yTop = this.coreY - 2.65;
    const yMidA = THREE.MathUtils.lerp(yTop, this.conduitTapY, 0.52);
    const yMidB = THREE.MathUtils.lerp(this.conduitTapY, this.dlqY, 0.48);
    const yBottom = this.dlqY + 0.15;

    for (let i = 0; i < filamentCount; i++) {
      const baseAngle = (i / filamentCount) * Math.PI * 2;
      const radialPhase = i % 2 === 0 ? 1.0 : -1.0;

      // Keep radial conduit envelope inside 5.2m for mobile clearance.
      const points = [
        new THREE.Vector3(Math.cos(baseAngle) * 3.15, yTop, Math.sin(baseAngle) * 3.15),
        new THREE.Vector3(
          Math.cos(baseAngle + 0.34) * 4.75,
          yMidA,
          Math.sin(baseAngle + 0.34) * 4.75 + radialPhase * 0.38
        ),
        new THREE.Vector3(
          Math.cos(baseAngle + 0.68) * 5.1,
          this.conduitTapY,
          Math.sin(baseAngle + 0.68) * 5.1 - radialPhase * 0.42
        ),
        new THREE.Vector3(
          Math.cos(baseAngle + 1.02) * 4.45,
          yMidB,
          Math.sin(baseAngle + 1.02) * 4.45 + radialPhase * 0.32
        ),
        new THREE.Vector3(
          Math.cos(baseAngle + 1.35) * 3.55,
          yBottom,
          Math.sin(baseAngle + 1.35) * 3.55
        ),
      ];

      const curve = new THREE.CatmullRomCurve3(points, false, 'centripetal', 0.5);
      const tubeGeo = new THREE.TubeGeometry(
        curve,
        this.conduitTubularSegments,
        CONDUIT_TUBE_RADIUS,
        this.conduitRadialSegments,
        false
      );

      const material = new THREE.ShaderMaterial({
        vertexShader: CONDUIT_RIBBON_VERTEX_SHADER,
        fragmentShader: CONDUIT_RIBBON_FRAGMENT_SHADER,
        transparent: true,
        depthWrite: false,
        blending: THREE.AdditiveBlending,
        uniforms: {
          uTime: { value: 0 },
          uProgress: { value: 0 },
          uTubeRadius: { value: CONDUIT_TUBE_RADIUS },
          uArcJitterAmplitude: { value: this.baseArcJitterAmplitude },
          uFilamentSeed: { value: i * 0.273 + 0.13 },
          uHoverIntensity: { value: 0 },
        },
      });

      const mesh = new THREE.Mesh(tubeGeo, material);
      this.conduitRoot.add(mesh);
      this.conduits.push({ material, mesh });
    }
  }

  private buildDlqContainmentStage(): {
    fieldMaterial: THREE.ShaderMaterial;
    vortexMaterial: THREE.ShaderMaterial;
  } {
    const primaryCoilGeo = new THREE.TorusGeometry(3.7, 0.32, 32, 128);
    const primaryCoilMat = new THREE.MeshStandardMaterial({
      color: new THREE.Color('#141d2e'),
      metalness: 0.92,
      roughness: 0.18,
      envMapIntensity: 1.7,
    });
    const primaryCoilMesh = new THREE.Mesh(primaryCoilGeo, primaryCoilMat);
    primaryCoilMesh.rotation.x = Math.PI * 0.5;
    this.dlqRoot.add(primaryCoilMesh);

    const stabilizerGeo = new THREE.TorusGeometry(4.35, 0.12, 32, 128);
    const coilA = new THREE.Mesh(stabilizerGeo, this.ringMaterial);
    coilA.rotation.set(Math.PI * 0.42, 0.28, 0.0);
    const coilB = new THREE.Mesh(stabilizerGeo, this.ringMaterial);
    coilB.rotation.set(-Math.PI * 0.42, -0.28, 0.0);
    this.dlqRoot.add(coilA, coilB);
    this.dlqCoilMeshes.push(coilA, coilB);

    const fieldGeo = new THREE.TorusGeometry(3.7, 0.58, 32, 128);
    const fieldMaterial = new THREE.ShaderMaterial({
      vertexShader: DLQ_TORUS_VERTEX_SHADER,
      fragmentShader: DLQ_TORUS_FRAGMENT_SHADER,
      transparent: true,
      depthWrite: false,
      blending: THREE.AdditiveBlending,
      uniforms: {
        uTime: { value: 0 },
        uFbmSpeed: { value: this.baseFbmSpeed },
        uProgress: { value: 0 },
        uHoverIntensity: { value: 0 },
      },
    });
    const fieldMesh = new THREE.Mesh(fieldGeo, fieldMaterial);
    fieldMesh.rotation.x = Math.PI * 0.5;
    this.dlqRoot.add(fieldMesh);

    const plinthGeo = new THREE.CylinderGeometry(4.85, 5.0, 0.34, 64);
    const plinthMesh = new THREE.Mesh(plinthGeo, primaryCoilMat);
    plinthMesh.position.y = -2.15;
    this.dlqRoot.add(plinthMesh);

    const baseRingGeo = new THREE.TorusGeometry(4.92, 0.075, 32, 128);
    const baseRingMesh = new THREE.Mesh(baseRingGeo, this.ringMaterial);
    baseRingMesh.rotation.x = Math.PI * 0.5;
    baseRingMesh.position.y = -1.96;
    this.dlqRoot.add(baseRingMesh);

    const floorPlateGeo = new THREE.RingGeometry(2.2, 4.78, 64);
    const floorPlateMat = new THREE.MeshStandardMaterial({
      color: new THREE.Color('#091322'),
      emissive: new THREE.Color('#1E6BFF'),
      emissiveIntensity: 0.45,
      metalness: 0.78,
      roughness: 0.25,
      side: THREE.DoubleSide,
    });
    const floorPlateMesh = new THREE.Mesh(floorPlateGeo, floorPlateMat);
    floorPlateMesh.rotation.x = -Math.PI * 0.5;
    floorPlateMesh.position.y = -1.95;
    this.dlqRoot.add(floorPlateMesh);

    const particleCount = this.isMobile ? 420 : 1000;
    const positions = new Float32Array(particleCount * 3);
    const aRadius = new Float32Array(particleCount);
    const aAngle = new Float32Array(particleCount);
    const aSpeed = new Float32Array(particleCount);
    const aHeight = new Float32Array(particleCount);
    const aSeed = new Float32Array(particleCount);

    for (let i = 0; i < particleCount; i++) {
      const seed = ((i * 2654435761) >>> 0) / 4294967295;
      const band = ((i * 7919) % 1000) / 1000;
      const radius = 2.55 + band * 1.4;
      const angle = (i / particleCount) * Math.PI * 2 * 5.0;
      const height = (seed - 0.5) * 0.95;

      positions[i * 3] = Math.cos(angle) * radius;
      positions[i * 3 + 1] = height;
      positions[i * 3 + 2] = Math.sin(angle) * radius;

      aRadius[i] = radius;
      aAngle[i] = angle;
      aSpeed[i] = 0.45 + (1.0 - band) * 0.95;
      aHeight[i] = height;
      aSeed[i] = seed;
    }

    const vortexGeo = new THREE.BufferGeometry();
    vortexGeo.setAttribute('position', new THREE.BufferAttribute(positions, 3));
    vortexGeo.setAttribute('aRadius', new THREE.BufferAttribute(aRadius, 1));
    vortexGeo.setAttribute('aAngle', new THREE.BufferAttribute(aAngle, 1));
    vortexGeo.setAttribute('aSpeed', new THREE.BufferAttribute(aSpeed, 1));
    vortexGeo.setAttribute('aHeight', new THREE.BufferAttribute(aHeight, 1));
    vortexGeo.setAttribute('aSeed', new THREE.BufferAttribute(aSeed, 1));

    const vortexMaterial = new THREE.ShaderMaterial({
      vertexShader: DLQ_VORTEX_PARTICLE_VERTEX_SHADER,
      fragmentShader: DLQ_VORTEX_PARTICLE_FRAGMENT_SHADER,
      transparent: true,
      depthWrite: false,
      blending: THREE.AdditiveBlending,
      uniforms: {
        uTime: { value: 0 },
        uProgress: { value: 0 },
        uPointScale: { value: this.isMobile ? 42.0 : 54.0 },
        uHoverIntensity: { value: 0 },
      },
    });

    const vortexPoints = new THREE.Points(vortexGeo, vortexMaterial);
    this.dlqRoot.add(vortexPoints);

    return { fieldMaterial, vortexMaterial };
  }

  private updateArcGeometryInPlace(emitter: EmitterRuntime, time: number): void {
    this.tempVecA.copy(emitter.nodePivot.position);
    emitter.ringGroup.localToWorld(this.tempVecA);
    this.atomRoot.worldToLocal(this.tempVecA);

    this.tempVecB.copy(this.tempVecA).normalize().multiplyScalar(2.52);

    this.tempChord.subVectors(this.tempVecB, this.tempVecA).normalize();
    if (Math.abs(this.tempChord.y) > 0.92) {
      this.tempUpRef.set(1, 0, 0);
    } else {
      this.tempUpRef.set(0, 1, 0);
    }
    this.tempPerpA.crossVectors(this.tempUpRef, this.tempChord).normalize();
    this.tempPerpB.crossVectors(this.tempChord, this.tempPerpA).normalize();

    const pts = emitter.arcCurve.points;
    pts[0].copy(this.tempVecA);
    pts[4].copy(this.tempVecB);

    const seed = emitter.spec.initialAngle;
    const jitterBoost = (0.18 + this.baseArcJitterAmplitude * 0.45 + emitter.hoverFactor * 0.34) * this.motionScale;
    for (let k = 1; k <= 3; k++) {
      const frac = k / 4;
      const env = Math.sin(frac * Math.PI);
      this.tempVecC.lerpVectors(this.tempVecA, this.tempVecB, frac);

      const waveA = Math.sin(time * 4.6 + frac * 7.5 + seed * 3.1) * jitterBoost * env;
      const waveB = Math.cos(time * 3.9 - frac * 6.2 + seed * 2.4) * jitterBoost * env;
      this.tempVecC.addScaledVector(this.tempPerpA, waveA);
      this.tempVecC.addScaledVector(this.tempPerpB, waveB);
      pts[k].copy(this.tempVecC);
    }

    emitter.arcCurve.updateArcLengths();
    const frames = emitter.arcCurve.computeFrenetFrames(this.arcTubularSegments, false);
    const posAttr = emitter.arcGeometry.getAttribute('position') as THREE.BufferAttribute;
    const normAttr = emitter.arcGeometry.getAttribute('normal') as THREE.BufferAttribute;

    for (let i = 0; i <= this.arcTubularSegments; i++) {
      emitter.arcCurve.getPointAt(i / this.arcTubularSegments, this.tempCurvePoint);
      const nrm = frames.normals[i];
      const bin = frames.binormals[i];

      for (let j = 0; j <= this.arcRadialSegments; j++) {
        const theta = (j / this.arcRadialSegments) * Math.PI * 2;
        const sin = Math.sin(theta);
        const cos = -Math.cos(theta);

        this.tempNormal
          .set(
            cos * nrm.x + sin * bin.x,
            cos * nrm.y + sin * bin.y,
            cos * nrm.z + sin * bin.z
          )
          .normalize();

        const vertIdx = i * (this.arcRadialSegments + 1) + j;
        normAttr.setXYZ(vertIdx, this.tempNormal.x, this.tempNormal.y, this.tempNormal.z);
        posAttr.setXYZ(
          vertIdx,
          this.tempCurvePoint.x + ARC_TUBE_RADIUS * this.tempNormal.x,
          this.tempCurvePoint.y + ARC_TUBE_RADIUS * this.tempNormal.y,
          this.tempCurvePoint.z + ARC_TUBE_RADIUS * this.tempNormal.z
        );
      }
    }

    posAttr.needsUpdate = true;
    normAttr.needsUpdate = true;
  }

  /**
   * Update uniforms, emitter orbits, hover raycasts, and electric arcs.
   */
  public update(
    dtSeconds: number,
    wrappedTime: number,
    raycaster?: THREE.Raycaster,
    pointerActive = false
  ): void {
    if (this.disposed) return;

    const dt = Math.min(0.05, Math.max(0.001, dtSeconds));
    const damp = 1 - Math.exp(-10.0 * dt);

    for (let i = 0; i < this.emitters.length; i++) {
      const em = this.emitters[i];
      em.angle += em.spec.angularSpeed * dt * this.motionScale;
      const radialPush = em.hoverFactor * 0.34;
      const r = em.spec.ringRadius + radialPush;
      em.nodePivot.position.set(Math.cos(em.angle) * r, Math.sin(em.angle) * r, 0);
      em.gimbalMesh.rotation.y = wrappedTime * (1.4 + i * 0.25);
      em.gimbalMesh.rotation.z = -wrappedTime * 0.9;
    }

    this.atomRoot.rotation.y = wrappedTime * 0.08;
    this.dlqCoilMeshes[0].rotation.z = wrappedTime * 0.45;
    this.dlqCoilMeshes[1].rotation.z = -wrappedTime * 0.38;

    this.group.updateMatrixWorld(true);

    let targetCoreHover = 0;
    let nextHoveredEmitter: EmitterProviderId | null = null;

    if (pointerActive && raycaster) {
      const emitterHits = raycaster.intersectObjects(this.emitterHitMeshes, false);
      if (emitterHits.length > 0) {
        const hitId = emitterHits[0].object.userData.emitterId as EmitterProviderId | undefined;
        if (hitId) {
          nextHoveredEmitter = hitId;
          targetCoreHover = 0.65;
        }
      }

      const shellHits = raycaster.intersectObject(this.obsidianShellMesh, false);
      if (
        shellHits.length > 0 ||
        raycaster.ray.intersectSphere(this.coreBoundingSphere, this.tempHitPoint)
      ) {
        targetCoreHover = Math.max(targetCoreHover, 1.0);
      }
    }

    this.hoveredEmitterId = nextHoveredEmitter;
    this.coreHoverFactor += (targetCoreHover - this.coreHoverFactor) * damp;
    const effectiveHover = this.externalHoverOverride ?? this.coreHoverFactor;

    this.nucleusMaterial.uniforms.uTime.value = wrappedTime;
    this.nucleusMaterial.uniforms.uHoverIntensity.value = effectiveHover;

    this.dlqFieldMaterial.uniforms.uTime.value = wrappedTime;
    this.dlqFieldMaterial.uniforms.uHoverIntensity.value = effectiveHover;

    this.dlqVortexMaterial.uniforms.uTime.value = wrappedTime;
    this.dlqVortexMaterial.uniforms.uHoverIntensity.value = effectiveHover;

    this.coreLight.intensity = 4.5 + effectiveHover * 5.0;
    this.dlqLight.intensity = 4.5 + Math.max(0, this.currentProgress - 0.65) * 9.0;

    for (let i = 0; i < this.emitters.length; i++) {
      const em = this.emitters[i];
      const targetEmitterHover = em.spec.id === nextHoveredEmitter ? 1.0 : 0.0;
      em.hoverFactor += (targetEmitterHover - em.hoverFactor) * damp;

      const nodeScale = 1.0 + em.hoverFactor * 0.36;
      em.nodePivot.scale.setScalar(nodeScale);
      em.coreMaterial.emissiveIntensity = 1.0 + em.hoverFactor * 1.15;

      em.coronaMaterial.uniforms.uTime.value = wrappedTime;
      em.coronaMaterial.uniforms.uHoverIntensity.value = Math.max(em.hoverFactor, effectiveHover * 0.35);

      em.arcMaterial.uniforms.uTime.value = wrappedTime;
      em.arcMaterial.uniforms.uHoverIntensity.value = Math.max(em.hoverFactor, effectiveHover * 0.5);
      this.updateArcGeometryInPlace(em, wrappedTime);
    }

    for (let i = 0; i < this.conduits.length; i++) {
      const c = this.conduits[i];
      c.material.uniforms.uTime.value = wrappedTime;
      c.material.uniforms.uHoverIntensity.value = effectiveHover;
    }
  }

  public applyLod(lod: MobileLodConfig): void {
    this.motionScale = lod.shaderUniforms.motionScale;
    this.nucleusMaterial.uniforms.uOctaves.value = lod.shaderUniforms.uOctaves;
  }

  public setAtomCoreIor(ior: number): void {
    this.setUniforms({ coreIor: ior });
  }

  public setCoreDispersion(dispersion: number): void {
    this.setUniforms({ coreDispersion: dispersion });
  }

  public setGlassTransmission(transmission: number): void {
    this.setUniforms({ glassTransmission: transmission });
  }

  public setPlasmaFbmSpeed(speed: number): void {
    this.setUniforms({ fbmSpeed: speed });
  }

  public setArcJitterAmplitude(amplitude: number): void {
    this.setUniforms({ arcJitterAmplitude: amplitude });
  }

  /**
   * Update shader and material uniforms from debug GUI or scroll state.
   */
  public setUniforms(params: Partial<QuantumUniformParams>): void {
    if (params.fbmSpeed !== undefined) {
      this.baseFbmSpeed = params.fbmSpeed;
      this.nucleusMaterial.uniforms.uFbmSpeed.value = params.fbmSpeed;
      this.dlqFieldMaterial.uniforms.uFbmSpeed.value = params.fbmSpeed;
    }

    if (params.arcJitterAmplitude !== undefined) {
      this.baseArcJitterAmplitude = params.arcJitterAmplitude;
      for (const em of this.emitters) {
        em.arcMaterial.uniforms.uArcJitterAmplitude.value = params.arcJitterAmplitude;
      }
      for (const c of this.conduits) {
        c.material.uniforms.uArcJitterAmplitude.value = params.arcJitterAmplitude;
      }
    }

    if (params.coreIor !== undefined) {
      this.obsidianShellMaterial.ior = params.coreIor;
    }

    if (params.coreDispersion !== undefined) {
      this.obsidianShellMaterial.dispersion = params.coreDispersion;
    }

    if (params.glassTransmission !== undefined) {
      this.obsidianShellMaterial.transmission = params.glassTransmission;
    }

    if (params.progress !== undefined) {
      this.currentProgress = Math.max(0, Math.min(1, params.progress));
      this.nucleusMaterial.uniforms.uProgress.value = this.currentProgress;
      this.dlqFieldMaterial.uniforms.uProgress.value = this.currentProgress;
      this.dlqVortexMaterial.uniforms.uProgress.value = this.currentProgress;
      for (const em of this.emitters) {
        em.arcMaterial.uniforms.uProgress.value = this.currentProgress;
      }
      for (const c of this.conduits) {
        c.material.uniforms.uProgress.value = this.currentProgress;
      }
    }

    if (params.hoverIntensity !== undefined) {
      this.externalHoverOverride = Math.max(0, Math.min(1, params.hoverIntensity));
    }

    if (params.octaves !== undefined) {
      const clampedOctaves = Math.max(1, Math.min(4, Math.round(params.octaves)));
      this.nucleusMaterial.uniforms.uOctaves.value = clampedOctaves;
    }
  }

  /**
   * Return world-space anchor vectors for Vector3.project(camera).
   */
  public getWaypointWorldAnchors(): WaypointWorldAnchors {
    this.group.updateMatrixWorld(true);

    const stripe = new THREE.Vector3();
    const shopify = new THREE.Vector3();
    const github = new THREE.Vector3();
    const twilio = new THREE.Vector3();
    const map: Record<EmitterProviderId, THREE.Vector3> = {
      stripe,
      shopify,
      github,
      twilio,
    };

    for (const em of this.emitters) {
      em.coreMesh.getWorldPosition(map[em.spec.id]);
    }

    const coreLock = new THREE.Vector3();
    const conduitTap = new THREE.Vector3();
    const dlqTorus = new THREE.Vector3();

    this.coreLockMarker.getWorldPosition(coreLock);
    this.conduitTapMarker.getWorldPosition(conduitTap);
    this.dlqTorusMarker.getWorldPosition(dlqTorus);

    return {
      emitters: map,
      coreLock,
      conduitTap,
      dlqTorus,
    };
  }

  public getRaycastTargets(): THREE.Object3D[] {
    return [this.obsidianShellMesh, ...this.emitterHitMeshes];
  }

  public getHoveredEmitter(): EmitterProviderId | null {
    return this.hoveredEmitterId;
  }

  public isHoveringCore(): boolean {
    return this.coreHoverFactor > 0.15 || this.hoveredEmitterId !== null;
  }

  public isHoveringInteractive(): boolean {
    return this.isHoveringCore();
  }

  /**
   * Release all GPU geometries, materials, textures, and PMREM targets.
   */
  public dispose(): void {
    if (this.disposed) return;
    this.disposed = true;

    const disposedGeometries = new Set<THREE.BufferGeometry>();
    const disposedMaterials = new Set<THREE.Material>();

    this.group.traverse((obj) => {
      if (obj instanceof THREE.Mesh || obj instanceof THREE.Points) {
        if (!disposedGeometries.has(obj.geometry)) {
          obj.geometry.dispose();
          disposedGeometries.add(obj.geometry);
        }

        const materials = Array.isArray(obj.material) ? obj.material : [obj.material];
        for (const mat of materials) {
          if (!disposedMaterials.has(mat)) {
            mat.dispose();
            disposedMaterials.add(mat);
          }
        }
      }
    });

    this.obsidianNormalMap.dispose();

    if (this.scene.environment === this.envRenderTarget.texture) {
      this.scene.environment = null;
    }
    this.envRenderTarget.dispose();
    this.group.removeFromParent();
  }
}

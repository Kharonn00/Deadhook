// frontend/src/renderers/HoloNanoSwarmRenderer.ts

export type HoloChannelId = 'linkedin' | 'x' | 'github' | 'discord' | 'email';

export interface HoloSwarmFrameParams {
  readonly parallaxX: number;
  readonly parallaxY: number;
  readonly stageOpacity: number;
}

interface TargetSamplePoint {
  readonly tx: number;
  readonly ty: number;
  readonly tz: number;
  readonly weight: number;
  readonly isEdge: boolean;
}

const SWARM_RASTER_SIZE = 220;
const LOGO_IDS: readonly HoloChannelId[] = ['linkedin', 'x', 'github', 'discord', 'email'];

const VERTEX_SHADER_SRC = `#version 300 es
precision highp float;

layout(location = 0) in vec3 a_pos;
layout(location = 1) in float a_energy;
layout(location = 2) in float a_size;
layout(location = 3) in float a_phase;

uniform float u_time;
uniform float u_yaw;
uniform float u_pitch;
uniform float u_dpr;
uniform float u_aspect;
uniform float u_transition;
uniform float u_alpha;

out float v_energy;
out float v_phase;
out float v_depth;
out float v_scan;
out vec2 v_ndc;

void main() {
  float cy = cos(u_yaw);
  float sy = sin(u_yaw);
  float cp = cos(u_pitch);
  float sp = sin(u_pitch);

  vec3 p = a_pos;
  // Inject tangential swirl impulse while nano-machines morph between emblems.
  if (u_transition > 0.05) {
    vec2 v_tangent = vec2(-p.y, p.x) * u_transition * 0.45;
    p.xy += v_tangent;
  }

  // Mild 3D cylinder sway around hologram axis.
  vec3 r1 = vec3(p.x * cy - p.z * sy, p.y, p.x * sy + p.z * cy);
  vec3 r2 = vec3(r1.x, r1.y * cp - r1.z * sp, r1.y * sp + r1.z * cp);

  float perspective = 1.0 / (2.35 - r2.z * 0.55);
  vec2 ndc = vec2(r2.x / max(0.5, u_aspect), r2.y) * perspective * 2.02;

  float scanBand = mod(u_time * 0.52, 2.4) - 1.2;
  float scanDist = abs(r2.y - scanBand);
  float scanGlow = smoothstep(0.24, 0.0, scanDist) * 0.65;

  float shimmer = 0.86 + 0.14 * sin(u_time * 6.5 + a_phase * 6.2831);
  v_energy = clamp(a_energy * shimmer + scanGlow * 0.5, 0.0, 1.5) * u_alpha;
  v_phase = a_phase;
  v_depth = clamp(0.52 + r2.z * 0.9, 0.2, 1.0);
  v_scan = scanGlow;
  v_ndc = ndc;

  gl_Position = vec4(ndc.x, ndc.y, 0.0, 1.0);
  float boost = 1.0 + u_transition * 0.25 + scanGlow * 0.35;
  gl_PointSize = clamp(a_size * u_dpr * perspective * 1.72 * boost, 1.4, 13.0);
}
`;

const FRAGMENT_SHADER_SRC = `#version 300 es
precision highp float;

in float v_energy;
in float v_phase;
in float v_depth;
in float v_scan;
in vec2 v_ndc;

out vec4 outColor;

void main() {
  vec2 uv = gl_PointCoord * 2.0 - 1.0;
  float r2 = dot(uv, uv);
  if (r2 > 1.0) discard;

  // Radial R/B chromatic aberration plus dual-lobe additive plasma droplet.
  float v_edge = clamp(length(v_ndc) * 0.85, 0.0, 1.0);
  vec2 shift = vec2(0.06 * v_edge, 0.0);
  vec2 uvR = uv - shift;
  vec2 uvB = uv + shift;
  float core = exp(-r2 * 5.8);
  float coreR = exp(-dot(uvR, uvR) * 5.8);
  float coreB = exp(-dot(uvB, uvB) * 5.8);
  float halo = pow(max(0.0, 1.0 - r2), 2.1);
  float intensity = (core * 0.85 + halo * 0.36) * v_energy * (0.72 + 0.28 * v_depth);

  vec3 dispersed = vec3(
    coreR * 0.42 + core * 0.40,
    core * 0.94 + halo * 0.34,
    coreB * 0.98 + halo * 0.44
  );
  vec3 hotCore = vec3(0.82, 1.0, 1.0);
  vec3 color = mix(dispersed, hotCore, clamp(core * 0.45 + v_scan * 0.55, 0.0, 1.0));

  float alpha = clamp(intensity * 0.68, 0.0, 0.92);
  outColor = vec4(color * alpha, alpha);
}
`;

function clamp(val: number, min: number, max: number): number {
  if (!Number.isFinite(val)) return min;
  return Math.max(min, Math.min(max, val));
}

function hash2d(x: number, y: number, seed: number): number {
  const n = Math.sin(x * 127.1 + y * 311.7 + seed * 74.7) * 43758.5453123;
  return n - Math.floor(n);
}

function smoothNoise2d(x: number, y: number, seed: number): number {
  const ix = Math.floor(x);
  const iy = Math.floor(y);
  const fx = x - ix;
  const fy = y - iy;
  const ux = fx * fx * (3 - 2 * fx);
  const uy = fy * fy * (3 - 2 * fy);

  const a = hash2d(ix, iy, seed);
  const b = hash2d(ix + 1, iy, seed);
  const c = hash2d(ix, iy + 1, seed);
  const d = hash2d(ix + 1, iy + 1, seed);

  return a + (b - a) * ux + (c - a) * uy + (a - b - c + d) * ux * uy;
}

function clusterDensityField(nx: number, ny: number, seed: number): number {
  const coarse = smoothNoise2d(nx * 9.5, ny * 9.5, seed);
  const fine = smoothNoise2d(nx * 24.0, ny * 24.0, seed + 13.7);
  return coarse * 0.62 + fine * 0.38;
}

function drawRoundedRectPath(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  r: number
): void {
  const rr = Math.min(r, w * 0.5, h * 0.5);
  ctx.beginPath();
  ctx.moveTo(x + rr, y);
  ctx.lineTo(x + w - rr, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + rr);
  ctx.lineTo(x + w, y + h - rr);
  ctx.quadraticCurveTo(x + w, y + h, x + w - rr, y + h);
  ctx.lineTo(x + rr, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - rr);
  ctx.lineTo(x, y + rr);
  ctx.quadraticCurveTo(x, y, x + rr, y);
  ctx.closePath();
}

function drawLinkedInEmblem(ctx: CanvasRenderingContext2D, s: number): void {
  ctx.strokeStyle = '#ffffff';
  ctx.fillStyle = '#ffffff';

  ctx.lineWidth = s * 0.056;
  drawRoundedRectPath(ctx, s * 0.16, s * 0.16, s * 0.68, s * 0.68, s * 0.11);
  ctx.stroke();

  // Letter 'i'
  ctx.beginPath();
  ctx.arc(s * 0.345, s * 0.335, s * 0.052, 0, Math.PI * 2);
  ctx.fill();
  drawRoundedRectPath(ctx, s * 0.30, s * 0.425, s * 0.09, s * 0.275, s * 0.015);
  ctx.fill();

  // Letter 'n'
  ctx.beginPath();
  ctx.moveTo(s * 0.455, s * 0.425);
  ctx.lineTo(s * 0.54, s * 0.425);
  ctx.lineTo(s * 0.54, s * 0.468);
  ctx.bezierCurveTo(s * 0.562, s * 0.432, s * 0.598, s * 0.415, s * 0.642, s * 0.415);
  ctx.bezierCurveTo(s * 0.728, s * 0.415, s * 0.745, s * 0.475, s * 0.745, s * 0.555);
  ctx.lineTo(s * 0.745, s * 0.70);
  ctx.lineTo(s * 0.655, s * 0.70);
  ctx.lineTo(s * 0.655, s * 0.568);
  ctx.bezierCurveTo(s * 0.655, s * 0.515, s * 0.642, s * 0.488, s * 0.602, s * 0.488);
  ctx.bezierCurveTo(s * 0.560, s * 0.488, s * 0.545, s * 0.518, s * 0.545, s * 0.572);
  ctx.lineTo(s * 0.545, s * 0.70);
  ctx.lineTo(s * 0.455, s * 0.70);
  ctx.closePath();
  ctx.fill();
}

function drawXEmblem(ctx: CanvasRenderingContext2D, s: number): void {
  const pad = s * 0.14;
  const scale = (s - pad * 2) / 24;
  ctx.save();
  ctx.translate(pad, pad);
  ctx.scale(scale, scale);
  ctx.fillStyle = '#ffffff';
  const path = new Path2D(
    'M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-5.214-6.817L4.99 21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 6.231zm-1.161 17.52h1.833L7.084 4.126H5.117z'
  );
  ctx.fill(path, 'evenodd');
  ctx.restore();
}

function drawGitHubEmblem(ctx: CanvasRenderingContext2D, s: number): void {
  const pad = s * 0.13;
  const scale = (s - pad * 2) / 24;
  ctx.save();
  ctx.translate(pad, pad);
  ctx.scale(scale, scale);
  ctx.fillStyle = '#ffffff';
  const octocatMark = new Path2D(
    'M12 1.27a11 11 0 0 0-3.48 21.46c.55.09.73-.24.73-.53v-1.85c-3.03.66-3.67-1.45-3.67-1.45-.5-1.26-1.21-1.6-1.21-1.6-.99-.68.07-.67.07-.67 1.09.08 1.67 1.12 1.67 1.12.97 1.66 2.54 1.18 3.16.9.1-.7.38-1.18.69-1.45-2.42-.27-4.96-1.2-4.96-5.38 0-1.19.42-2.16 1.12-2.92-.11-.28-.49-1.4.11-2.91 0 0 .92-.29 3 1.12a10.4 10.4 0 0 1 5.5 0c2.08-1.41 3-1.12 3-1.12.6 1.51.22 2.63.11 2.91.7.76 1.12 1.73 1.12 2.92 0 4.19-2.54 5.1-4.98 5.37.39.34.74 1.01.74 2.04v3.02c0 .29.19.63.74.53A11 11 0 0 0 12 1.27z'
  );
  ctx.fill(octocatMark, 'evenodd');
  ctx.restore();
}

function drawDiscordEmblem(ctx: CanvasRenderingContext2D, s: number): void {
  const pad = s * 0.14;
  const scale = (s - pad * 2) / 24;
  ctx.save();
  ctx.translate(pad, pad);
  ctx.scale(scale, scale);
  ctx.fillStyle = '#ffffff';
  const clydeBody = new Path2D(
    'M19.73 4.87a18.2 18.2 0 0 0-4.6-1.44c-.21.4-.4.8-.58 1.21a16.84 16.84 0 0 0-5.1 0 12.1 12.1 0 0 0-.59-1.21 18.14 18.14 0 0 0-4.6 1.44C1.35 9.27.56 13.56.95 17.8a18.36 18.36 0 0 0 5.64 2.86c.46-.62.86-1.28 1.21-1.97-.66-.25-1.3-.56-1.9-.92.16-.12.31-.24.46-.37a13.1 13.1 0 0 0 11.38 0c.15.13.3.25.46.37-.6.36-1.24.67-1.9.92.35.69.75 1.35 1.21 1.97a18.3 18.3 0 0 0 5.64-2.86c.46-4.91-.78-9.16-3.42-12.93z'
  );
  ctx.fill(clydeBody);

  ctx.globalCompositeOperation = 'destination-out';
  ctx.beginPath();
  ctx.ellipse(8.55, 13.15, 2.08, 2.34, 0, 0, Math.PI * 2);
  ctx.ellipse(15.45, 13.15, 2.08, 2.34, 0, 0, Math.PI * 2);
  ctx.fill();
  ctx.restore();
}

function drawEmailEmblem(ctx: CanvasRenderingContext2D, s: number): void {
  ctx.strokeStyle = '#ffffff';
  ctx.lineJoin = 'round';
  ctx.lineCap = 'round';
  ctx.lineWidth = s * 0.068;

  const left = s * 0.13;
  const top = s * 0.24;
  const width = s * 0.74;
  const height = s * 0.52;
  drawRoundedRectPath(ctx, left, top, width, height, s * 0.065);
  ctx.stroke();

  // Crisp upper V flap with clean breathing margin inside frame.
  ctx.lineWidth = s * 0.062;
  ctx.beginPath();
  ctx.moveTo(left + s * 0.035, top + s * 0.055);
  ctx.lineTo(s * 0.50, top + height * 0.60);
  ctx.lineTo(left + width - s * 0.035, top + s * 0.055);
  ctx.stroke();

  // Lower envelope seams angled cleanly from corners without merging center folds.
  ctx.lineWidth = s * 0.044;
  ctx.beginPath();
  ctx.moveTo(left + s * 0.04, top + height - s * 0.045);
  ctx.lineTo(s * 0.37, top + height * 0.53);
  ctx.moveTo(left + width - s * 0.04, top + height - s * 0.045);
  ctx.lineTo(s * 0.63, top + height * 0.53);
  ctx.stroke();
}

function rasterizeEmblem(id: HoloChannelId, size = SWARM_RASTER_SIZE): ImageData {
  const canvas = document.createElement('canvas');
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext('2d');
  if (!ctx) {
    return new ImageData(size, size);
  }
  ctx.clearRect(0, 0, size, size);

  switch (id) {
    case 'linkedin':
      drawLinkedInEmblem(ctx, size);
      break;
    case 'x':
      drawXEmblem(ctx, size);
      break;
    case 'github':
      drawGitHubEmblem(ctx, size);
      break;
    case 'discord':
      drawDiscordEmblem(ctx, size);
      break;
    case 'email':
      drawEmailEmblem(ctx, size);
      break;
  }

  return ctx.getImageData(0, 0, size, size);
}

/**
 * Sample stratified nano-machine targets from a monochrome rasterized emblem.
 */
export function buildEmblemSwarmCloud(
  id: HoloChannelId,
  particleCount: number
): readonly TargetSamplePoint[] {
  const size = SWARM_RASTER_SIZE;
  const img = rasterizeEmblem(id, size);
  const data = img.data;
  const seed = LOGO_IDS.indexOf(id) * 19.37 + 7.1;

  const isSolid = (px: number, py: number): boolean => {
    if (px < 0 || py < 0 || px >= size || py >= size) return false;
    return data[(py * size + px) * 4 + 3] > 110;
  };

  const edges: { x: number; y: number }[] = [];
  const clusteredFill: { x: number; y: number; density: number }[] = [];
  const allFill: { x: number; y: number }[] = [];

  for (let y = 1; y < size - 1; y++) {
    for (let x = 1; x < size - 1; x++) {
      if (!isSolid(x, y)) continue;
      allFill.push({ x, y });
      const border =
        !isSolid(x - 2, y) ||
        !isSolid(x + 2, y) ||
        !isSolid(x, y - 2) ||
        !isSolid(x, y + 2);
      if (border) {
        edges.push({ x, y });
      } else {
        const cl = clusterDensityField(x / size, y / size, seed);
        if (cl > 0.36) {
          clusteredFill.push({ x, y, density: cl });
        }
      }
    }
  }

  const out: TargetSamplePoint[] = [];
  if (allFill.length === 0) {
    for (let i = 0; i < particleCount; i++) {
      const a = (i / particleCount) * Math.PI * 2;
      out.push({ tx: Math.cos(a) * 0.4, ty: Math.sin(a) * 0.4, tz: 0, weight: 0.7, isEdge: true });
    }
    return out;
  }

  const edgeTargetCount = Math.round(particleCount * 0.44);
  const fillTargetCount = Math.round(particleCount * 0.48);
  const orbitTargetCount = Math.max(0, particleCount - edgeTargetCount - fillTargetCount);

  const edgePool = edges.length > 0 ? edges : allFill;
  const fillPool = clusteredFill.length > 16 ? clusteredFill : allFill;

  for (let i = 0; i < edgeTargetCount; i++) {
    const pickIdx = Math.floor(hash2d(i, 1.3, seed) * edgePool.length) % edgePool.length;
    const pt = edgePool[pickIdx];
    const jx = (hash2d(i, 3.7, seed) - 0.5) * 1.4;
    const jy = (hash2d(i, 7.1, seed) - 0.5) * 1.4;
    const tx = ((pt.x + jx) / size - 0.5) * 1.18;
    const ty = -(((pt.y + jy) / size - 0.5) * 1.18);
    const tz = (hash2d(i, 11.9, seed) - 0.5) * 0.14 + Math.cos(tx * 2.2) * 0.04;
    out.push({ tx, ty, tz, weight: 0.92 + hash2d(i, 17.3, seed) * 0.25, isEdge: true });
  }

  for (let i = 0; i < fillTargetCount; i++) {
    const pickIdx = Math.floor(hash2d(i + 5000, 2.9, seed) * fillPool.length) % fillPool.length;
    const pt = fillPool[pickIdx];
    const jx = (hash2d(i + 5000, 5.1, seed) - 0.5) * 1.6;
    const jy = (hash2d(i + 5000, 8.3, seed) - 0.5) * 1.6;
    const tx = ((pt.x + jx) / size - 0.5) * 1.18;
    const ty = -(((pt.y + jy) / size - 0.5) * 1.18);
    const tz = (hash2d(i + 5000, 14.1, seed) - 0.5) * 0.22 + Math.cos(tx * 2.1) * 0.05;
    out.push({ tx, ty, tz, weight: 0.56 + hash2d(i + 5000, 19.7, seed) * 0.44, isEdge: false });
  }

  for (let i = 0; i < orbitTargetCount; i++) {
    const r = 0.28 + hash2d(i + 12000, 1.7, seed) * 0.36;
    const theta = hash2d(i + 12000, 4.3, seed) * Math.PI * 2;
    const yBand = (hash2d(i + 12000, 9.1, seed) - 0.5) * 1.38;
    out.push({
      tx: Math.cos(theta) * r,
      ty: yBand,
      tz: Math.sin(theta) * r * 0.72,
      weight: 0.34 + hash2d(i + 12000, 13.5, seed) * 0.32,
      isEdge: false,
    });
  }

  // Sort deterministically along radial angle + vertical order so morph transitions stream cleanly.
  out.sort((a, b) => a.ty + a.tx * 0.35 - (b.ty + b.tx * 0.35));
  return out;
}

/**
 * Render glowing cyan nano-machine particle clouds forming social logos in the hologram slot.
 */
export class HoloNanoSwarmRenderer {
  private readonly canvas: HTMLCanvasElement;
  private readonly particleCount: number;
  private readonly clouds = new Map<HoloChannelId, readonly TargetSamplePoint[]>();

  private readonly px: Float32Array;
  private readonly py: Float32Array;
  private readonly pz: Float32Array;
  private readonly vx: Float32Array;
  private readonly vy: Float32Array;
  private readonly vz: Float32Array;
  private readonly tx: Float32Array;
  private readonly ty: Float32Array;
  private readonly tz: Float32Array;
  private readonly delay: Float32Array;
  private readonly sizeArr: Float32Array;
  private readonly phaseArr: Float32Array;
  private readonly energyArr: Float32Array;

  private readonly gpuPosBuffer: Float32Array;

  private gl: WebGL2RenderingContext | null = null;
  private program: WebGLProgram | null = null;
  private vao: WebGLVertexArrayObject | null = null;
  private vboPos: WebGLBuffer | null = null;
  private vboEnergy: WebGLBuffer | null = null;
  private ctx2d: CanvasRenderingContext2D | null = null;

  private uTimeLoc: WebGLUniformLocation | null = null;
  private uYawLoc: WebGLUniformLocation | null = null;
  private uPitchLoc: WebGLUniformLocation | null = null;
  private uDprLoc: WebGLUniformLocation | null = null;
  private uAspectLoc: WebGLUniformLocation | null = null;
  private uTransitionLoc: WebGLUniformLocation | null = null;
  private uAlphaLoc: WebGLUniformLocation | null = null;

  private targetLogo: HoloChannelId | null = null;
  private swarmMix = 0;
  private transitionEnergy = 0;
  private transitionElapsed = 0;
  private elapsedTime = 0;
  private widthPx = 420;
  private heightPx = 540;
  private dpr = 1;
  private reducedMotion = false;
  private disposed = false;

  public constructor(canvas: HTMLCanvasElement, isMobile: boolean) {
    this.canvas = canvas;
    this.particleCount = isMobile ? 3200 : 7200;

    const n = this.particleCount;
    this.px = new Float32Array(n);
    this.py = new Float32Array(n);
    this.pz = new Float32Array(n);
    this.vx = new Float32Array(n);
    this.vy = new Float32Array(n);
    this.vz = new Float32Array(n);
    this.tx = new Float32Array(n);
    this.ty = new Float32Array(n);
    this.tz = new Float32Array(n);
    this.delay = new Float32Array(n);
    this.sizeArr = new Float32Array(n);
    this.phaseArr = new Float32Array(n);
    this.energyArr = new Float32Array(n);
    this.gpuPosBuffer = new Float32Array(n * 3);

    this.seedCylindricalNebula();
    this.initRenderer();
  }

  private seedCylindricalNebula(): void {
    const n = this.particleCount;
    for (let i = 0; i < n; i++) {
      const r = 0.08 + hash2d(i, 1.1, 3.0) * 0.44;
      const theta = hash2d(i, 2.7, 3.0) * Math.PI * 2;
      const y = (hash2d(i, 4.9, 3.0) - 0.5) * 1.12;
      this.px[i] = Math.cos(theta) * r;
      this.py[i] = y;
      this.pz[i] = Math.sin(theta) * r;
      this.tx[i] = this.px[i];
      this.ty[i] = this.py[i];
      this.tz[i] = this.pz[i];
      this.sizeArr[i] = 1.9 + hash2d(i, 6.3, 3.0) * 2.8;
      this.phaseArr[i] = hash2d(i, 9.5, 3.0);
      this.energyArr[i] = 0.72 + hash2d(i, 12.1, 3.0) * 0.48;
    }
  }

  private initRenderer(): void {
    const gl = this.canvas.getContext('webgl2', {
      alpha: true,
      antialias: false,
      depth: false,
      premultipliedAlpha: true,
      powerPreference: 'high-performance',
    });

    if (gl && this.setupWebGL(gl)) {
      this.gl = gl;
      return;
    }

    this.ctx2d = this.canvas.getContext('2d');
  }

  private setupWebGL(gl: WebGL2RenderingContext): boolean {
    const vs = this.compileShader(gl, gl.VERTEX_SHADER, VERTEX_SHADER_SRC);
    const fs = this.compileShader(gl, gl.FRAGMENT_SHADER, FRAGMENT_SHADER_SRC);
    if (!vs || !fs) return false;

    const prog = gl.createProgram();
    if (!prog) return false;
    gl.attachShader(prog, vs);
    gl.attachShader(prog, fs);
    gl.linkProgram(prog);
    gl.deleteShader(vs);
    gl.deleteShader(fs);

    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      gl.deleteProgram(prog);
      return false;
    }

    const vao = gl.createVertexArray();
    const vboPos = gl.createBuffer();
    const vboEnergy = gl.createBuffer();
    const vboSize = gl.createBuffer();
    const vboPhase = gl.createBuffer();
    if (!vao || !vboPos || !vboEnergy || !vboSize || !vboPhase) {
      gl.deleteProgram(prog);
      return false;
    }

    gl.bindVertexArray(vao);

    gl.bindBuffer(gl.ARRAY_BUFFER, vboPos);
    gl.bufferData(gl.ARRAY_BUFFER, this.gpuPosBuffer.byteLength, gl.DYNAMIC_DRAW);
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0, 3, gl.FLOAT, false, 0, 0);

    gl.bindBuffer(gl.ARRAY_BUFFER, vboEnergy);
    gl.bufferData(gl.ARRAY_BUFFER, this.energyArr, gl.DYNAMIC_DRAW);
    gl.enableVertexAttribArray(1);
    gl.vertexAttribPointer(1, 1, gl.FLOAT, false, 0, 0);

    gl.bindBuffer(gl.ARRAY_BUFFER, vboSize);
    gl.bufferData(gl.ARRAY_BUFFER, this.sizeArr, gl.STATIC_DRAW);
    gl.enableVertexAttribArray(2);
    gl.vertexAttribPointer(2, 1, gl.FLOAT, false, 0, 0);

    gl.bindBuffer(gl.ARRAY_BUFFER, vboPhase);
    gl.bufferData(gl.ARRAY_BUFFER, this.phaseArr, gl.STATIC_DRAW);
    gl.enableVertexAttribArray(3);
    gl.vertexAttribPointer(3, 1, gl.FLOAT, false, 0, 0);

    gl.bindVertexArray(null);

    this.program = prog;
    this.vao = vao;
    this.vboPos = vboPos;
    this.vboEnergy = vboEnergy;
    this.uTimeLoc = gl.getUniformLocation(prog, 'u_time');
    this.uYawLoc = gl.getUniformLocation(prog, 'u_yaw');
    this.uPitchLoc = gl.getUniformLocation(prog, 'u_pitch');
    this.uDprLoc = gl.getUniformLocation(prog, 'u_dpr');
    this.uAspectLoc = gl.getUniformLocation(prog, 'u_aspect');
    this.uTransitionLoc = gl.getUniformLocation(prog, 'u_transition');
    this.uAlphaLoc = gl.getUniformLocation(prog, 'u_alpha');

    gl.disable(gl.DEPTH_TEST);
    gl.enable(gl.BLEND);
    gl.blendFunc(gl.ONE, gl.ONE);
    return true;
  }

  private compileShader(gl: WebGL2RenderingContext, type: number, source: string): WebGLShader | null {
    const shader = gl.createShader(type);
    if (!shader) return null;
    gl.shaderSource(shader, source);
    gl.compileShader(shader);
    if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
      gl.deleteShader(shader);
      return null;
    }
    return shader;
  }

  /** Pre-build logo point clouds lazily when Part 2 approaches. */
  public warmClouds(): void {
    if (this.disposed || this.clouds.size === LOGO_IDS.length) return;
    for (const id of LOGO_IDS) {
      if (!this.clouds.has(id)) {
        this.clouds.set(id, buildEmblemSwarmCloud(id, this.particleCount));
      }
    }
  }

  public setReducedMotion(reduced: boolean): void {
    this.reducedMotion = reduced;
  }

  public syncSize(slotWidth: number, slotHeight: number): void {
    if (this.disposed) return;
    this.dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = Math.max(120, Math.round(slotWidth));
    const h = Math.max(160, Math.round(slotHeight));
    if (w === this.widthPx && h === this.heightPx) return;
    this.widthPx = w;
    this.heightPx = h;
    this.canvas.width = Math.round(w * this.dpr);
    this.canvas.height = Math.round(h * this.dpr);
  }

  /** Trigger nano-machine swirl morph into target social logo, or disperse back to loop. */
  public setTargetLogo(nextLogo: HoloChannelId | null): void {
    if (this.disposed || nextLogo === this.targetLogo) return;
    this.targetLogo = nextLogo;
    this.transitionElapsed = 0;
    this.transitionEnergy = 1;

    if (nextLogo) {
      this.warmClouds();
      const cloud = this.clouds.get(nextLogo);
      if (!cloud) return;

      const wasIdle = this.swarmMix < 0.12;
      const n = this.particleCount;
      for (let i = 0; i < n; i++) {
        const pt = cloud[i % cloud.length];
        if (wasIdle) {
          // Spawn out of cylindrical video core so it appears extracted directly from the beam.
          const r = 0.06 + hash2d(i, 1.9, 17.0) * 0.44;
          const theta = hash2d(i, 5.3, 17.0) * Math.PI * 2;
          this.px[i] = Math.cos(theta) * r;
          this.py[i] = (hash2d(i, 8.1, 17.0) - 0.5) * 1.05;
          this.pz[i] = Math.sin(theta) * r;
        }

        const swirlSign = i % 2 === 0 ? 1 : -1;
        this.vx[i] += (-this.py[i] * 1.45 + (hash2d(i, 2.1, 21.0) - 0.5) * 0.7) * swirlSign;
        this.vy[i] += (this.px[i] * 1.15 + (hash2d(i, 4.7, 21.0) - 0.5) * 0.7) * swirlSign;
        this.vz[i] += (hash2d(i, 6.9, 21.0) - 0.5) * 1.25;

        this.tx[i] = pt.tx;
        this.ty[i] = pt.ty;
        this.tz[i] = pt.tz;
        this.energyArr[i] = pt.weight;
        this.delay[i] = ((pt.ty + 0.65) * 0.14 + hash2d(i, 3.3, 19.0) * 0.12) * 0.85;
      }
    } else {
      const n = this.particleCount;
      for (let i = 0; i < n; i++) {
        const theta = hash2d(i, 2.3, 31.0) * Math.PI * 2;
        const r = 0.15 + hash2d(i, 4.1, 31.0) * 0.46;
        this.tx[i] = Math.cos(theta) * r;
        this.ty[i] = (hash2d(i, 7.9, 31.0) - 0.5) * 1.18;
        this.tz[i] = Math.sin(theta) * r;
        this.vx[i] += Math.cos(theta) * 0.9;
        this.vz[i] += Math.sin(theta) * 0.9;
      }
    }
  }

  public getTargetLogo(): HoloChannelId | null {
    return this.targetLogo;
  }

  /** Return desired opacity for the background hologram video loop (1 idle, 0 when emblem forms). */
  public getDesiredVideoMix(): number {
    return clamp(1.0 - this.swarmMix * 1.35, 0, 1);
  }

  public getCanvas(): HTMLCanvasElement {
    return this.canvas;
  }

  public isActive(): boolean {
    return this.swarmMix > 1e-4 || this.targetLogo !== null;
  }

  public stepAndRender(dtSec: number, params: HoloSwarmFrameParams): void {
    if (this.disposed) return;

    const safeDt = Math.min(0.033, Math.max(0.001, dtSec));
    this.elapsedTime += safeDt;

    const targetMix = this.targetLogo !== null ? 1 : 0;
    const mixRate = targetMix > this.swarmMix ? 5.8 : 4.2;
    this.swarmMix += (targetMix - this.swarmMix) * (1 - Math.exp(-safeDt * mixRate));
    if (targetMix === 0 && this.swarmMix <= 1e-4) {
      this.swarmMix = 0;
    }

    if (params.stageOpacity <= 0.01 || this.swarmMix <= 1e-4) {
      if (this.swarmMix <= 1e-4) this.clearSurface();
      return;
    }

    this.transitionElapsed += safeDt;
    this.transitionEnergy *= Math.exp(-safeDt * 2.8);

    this.updateParticles(safeDt);

    const effectiveAlpha = clamp(this.swarmMix * params.stageOpacity, 0, 1);
    const yaw = this.reducedMotion
      ? 0
      : Math.sin(this.elapsedTime * 0.85) * 0.14 + params.parallaxX * 0.18;
    const pitch = this.reducedMotion ? 0 : params.parallaxY * 0.09;

    if (this.gl) {
      this.renderWebGL(this.gl, yaw, pitch, effectiveAlpha);
    } else if (this.ctx2d) {
      this.render2D(this.ctx2d, yaw, pitch, effectiveAlpha);
    }
  }

  private updateParticles(dt: number): void {
    const n = this.particleCount;
    const damping = Math.exp(-dt * 6.8);
    const springK = this.targetLogo ? 22.0 : 8.5;
    const t = this.elapsedTime;

    for (let i = 0; i < n; i++) {
      if (this.reducedMotion) {
        this.px[i] = this.tx[i];
        this.py[i] = this.ty[i];
        this.pz[i] = this.tz[i];
      } else if (this.transitionElapsed >= this.delay[i]) {
        const dx = this.tx[i] - this.px[i];
        const dy = this.ty[i] - this.py[i];
        const dz = this.tz[i] - this.pz[i];

        // Magnetic swirl curl tapers as particles lock into target silhouette.
        const dist = Math.hypot(dx, dy, dz);
        const swirlMag = Math.min(1.6, dist * 1.9);
        const ax = dx * springK - dy * swirlMag * 2.2;
        const ay = dy * springK + dx * swirlMag * 1.4;
        const az = dz * springK;

        this.vx[i] = (this.vx[i] + ax * dt) * damping;
        this.vy[i] = (this.vy[i] + ay * dt) * damping;
        this.vz[i] = (this.vz[i] + az * dt) * damping;

        // Subtle live nanobot Brownian tremble around locked node.
        const ph = this.phaseArr[i] * 6.2831;
        const jitter = this.targetLogo ? 0.0038 : 0.012;
        this.px[i] += this.vx[i] * dt + Math.cos(t * 7.5 + ph) * jitter * dt * 20;
        this.py[i] += this.vy[i] * dt + Math.sin(t * 6.8 + ph * 1.3) * jitter * dt * 20;
        this.pz[i] += this.vz[i] * dt;
      }

      const o = i * 3;
      this.gpuPosBuffer[o] = this.px[i];
      this.gpuPosBuffer[o + 1] = this.py[i];
      this.gpuPosBuffer[o + 2] = this.pz[i];
    }
  }

  private clearSurface(): void {
    if (this.gl) {
      this.gl.viewport(0, 0, this.canvas.width, this.canvas.height);
      this.gl.clearColor(0, 0, 0, 0);
      this.gl.clear(this.gl.COLOR_BUFFER_BIT);
    } else if (this.ctx2d) {
      this.ctx2d.clearRect(0, 0, this.canvas.width, this.canvas.height);
    }
  }

  private renderWebGL(
    gl: WebGL2RenderingContext,
    yaw: number,
    pitch: number,
    alpha: number
  ): void {
    if (!this.program || !this.vao) return;
    gl.viewport(0, 0, this.canvas.width, this.canvas.height);
    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT);

    gl.useProgram(this.program);
    gl.uniform1f(this.uTimeLoc, this.elapsedTime);
    gl.uniform1f(this.uYawLoc, yaw);
    gl.uniform1f(this.uPitchLoc, pitch);
    gl.uniform1f(this.uDprLoc, this.dpr);
    gl.uniform1f(this.uAspectLoc, this.widthPx / Math.max(1, this.heightPx));
    gl.uniform1f(this.uTransitionLoc, this.transitionEnergy);
    gl.uniform1f(this.uAlphaLoc, alpha);

    gl.bindVertexArray(this.vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.vboPos);
    gl.bufferSubData(gl.ARRAY_BUFFER, 0, this.gpuPosBuffer);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.vboEnergy);
    gl.bufferSubData(gl.ARRAY_BUFFER, 0, this.energyArr);
    gl.drawArrays(gl.POINTS, 0, this.particleCount);
    gl.bindVertexArray(null);
  }

  private render2D(
    ctx: CanvasRenderingContext2D,
    yaw: number,
    pitch: number,
    alpha: number
  ): void {
    const cw = this.canvas.width;
    const ch = this.canvas.height;
    ctx.clearRect(0, 0, cw, ch);
    ctx.save();
    ctx.globalCompositeOperation = 'lighter';

    const cy = Math.cos(yaw);
    const sy = Math.sin(yaw);
    const cp = Math.cos(pitch);
    const sp = Math.sin(pitch);
    const halfW = cw * 0.5;
    const halfH = ch * 0.5;
    const aspect = cw / Math.max(1, ch);

    const n = this.particleCount;
    for (let i = 0; i < n; i++) {
      const r1x = this.px[i] * cy - this.pz[i] * sy;
      const r1z = this.px[i] * sy + this.pz[i] * cy;
      const r2y = this.py[i] * cp - r1z * sp;
      const r2z = this.py[i] * sp + r1z * cp;

      const persp = 1 / (2.35 - r2z * 0.55);
      const sx = halfW + (r1x / Math.max(0.5, aspect)) * persp * 0.96 * cw;
      const syPx = halfH - r2y * persp * 0.96 * ch;
      const rad = clamp(this.sizeArr[i] * this.dpr * persp * 0.52, 0.8, 4.2);

      const e = clamp(this.energyArr[i] * alpha, 0, 1);
      ctx.fillStyle = e > 0.85 ? `rgba(176, 252, 255, ${e.toFixed(2)})` : `rgba(38, 232, 255, ${(e * 0.8).toFixed(2)})`;
      ctx.fillRect(sx - rad, syPx - rad, rad * 2, rad * 2);
    }
    ctx.restore();
  }

  public dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.clouds.clear();
    if (this.gl) {
      if (this.vboPos) this.gl.deleteBuffer(this.vboPos);
      if (this.vboEnergy) this.gl.deleteBuffer(this.vboEnergy);
      if (this.vao) this.gl.deleteVertexArray(this.vao);
      if (this.program) this.gl.deleteProgram(this.program);
      this.gl = null;
    }
    this.ctx2d = null;
  }
}

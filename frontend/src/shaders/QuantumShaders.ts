// frontend/src/shaders/QuantumShaders.ts
import * as THREE from 'three';

/**
 * Shared 3D simplex noise, 4-octave fBm, and domain-warping functions.
 */
export const GLSL_QUANTUM_NOISE_CHUNK = /* glsl */ `
vec4 permute(vec4 x) {
  return mod(((x * 34.0) + 1.0) * x, 289.0);
}

vec4 taylorInvSqrt(vec4 r) {
  return 1.79284291400159 - 0.85373472095314 * r;
}

// Compute 3D simplex noise in [-1.0, 1.0].
float snoise(vec3 v) {
  const vec2 C = vec2(1.0 / 6.0, 1.0 / 3.0);
  const vec4 D = vec4(0.0, 0.5, 1.0, 2.0);

  vec3 i = floor(v + dot(v, C.yyy));
  vec3 x0 = v - i + dot(i, C.xxx);

  vec3 g = step(x0.yzx, x0.xyz);
  vec3 l = 1.0 - g;
  vec3 i1 = min(g.xyz, l.zxy);
  vec3 i2 = max(g.xyz, l.zxy);

  vec3 x1 = x0 - i1 + C.xxx;
  vec3 x2 = x0 - i2 + C.yyy;
  vec3 x3 = x0 - D.yyy;

  i = mod(i, 289.0);
  vec4 p = permute(permute(permute(
    i.z + vec4(0.0, i1.z, i2.z, 1.0))
    + i.y + vec4(0.0, i1.y, i2.y, 1.0))
    + i.x + vec4(0.0, i1.x, i2.x, 1.0));

  float n_ = 1.0 / 7.0;
  vec3 ns = n_ * D.wyz - D.xzx;

  vec4 j = p - 49.0 * floor(p * ns.z * ns.z);

  vec4 x_ = floor(j * ns.z);
  vec4 y_ = floor(j - 7.0 * x_);

  vec4 x = x_ * ns.x + ns.yyyy;
  vec4 y = y_ * ns.x + ns.yyyy;
  vec4 h = 1.0 - abs(x) - abs(y);

  vec4 b0 = vec4(x.xy, y.xy);
  vec4 b1 = vec4(x.zw, y.zw);

  vec4 s0 = floor(b0) * 2.0 + 1.0;
  vec4 s1 = floor(b1) * 2.0 + 1.0;
  vec4 sh = -step(h, vec4(0.0));

  vec4 a0 = b0.xzyw + s0.xzyw * sh.xxyy;
  vec4 a1 = b1.xzyw + s1.xzyw * sh.zzww;

  vec3 p0 = vec3(a0.xy, h.x);
  vec3 p1 = vec3(a0.zw, h.y);
  vec3 p2 = vec3(a1.xy, h.z);
  vec3 p3 = vec3(a1.zw, h.w);

  vec4 norm = taylorInvSqrt(vec4(dot(p0, p0), dot(p1, p1), dot(p2, p2), dot(p3, p3)));
  p0 *= norm.x;
  p1 *= norm.y;
  p2 *= norm.z;
  p3 *= norm.w;

  vec4 m = max(0.6 - vec4(dot(x0, x0), dot(x1, x1), dot(x2, x2), dot(x3, x3)), 0.0);
  m = m * m;
  return 42.0 * dot(m * m, vec4(dot(p0, x0), dot(p1, x1), dot(p2, x2), dot(p3, x3)));
}

// Accumulate up to 4 simplex octaves.
float fbm3D(vec3 p, int octaves) {
  float value = 0.0;
  float amplitude = 0.5;
  float frequency = 1.0;
  for (int i = 0; i < 4; i++) {
    if (i >= octaves) break;
    value += amplitude * snoise(p * frequency);
    frequency *= 2.03;
    amplitude *= 0.5;
  }
  return value;
}

// Compute default 4-octave 3D fBm.
float fbm3D(vec3 p) {
  return fbm3D(p, 4);
}

// Apply two-stage domain warping via q and r vector fields.
float domainWarpedFbm(vec3 p, float t, int octaves, out vec3 q, out vec3 r) {
  q = vec3(
    fbm3D(p + vec3(0.0, 0.0, t * 0.28), octaves),
    fbm3D(p + vec3(5.2, 1.3, -t * 0.24), octaves),
    fbm3D(p + vec3(-2.8, 4.1, t * 0.19), octaves)
  );
  r = vec3(
    fbm3D(p + 1.8 * q + vec3(1.7, 9.2, t * 0.36), octaves),
    fbm3D(p + 1.8 * q + vec3(8.3, 2.8, -t * 0.31), octaves),
    fbm3D(p + 1.8 * q + vec3(-4.4, 3.6, t * 0.27), octaves)
  );
  return fbm3D(p + 1.65 * r, octaves);
}
`;

export const PLASMA_NUCLEUS_VERTEX_SHADER = /* glsl */ `
${GLSL_QUANTUM_NOISE_CHUNK}

uniform float uTime;
uniform float uFbmSpeed;
uniform float uProgress;
uniform float uHoverIntensity;
uniform int uOctaves;

varying vec3 vNormalV;
varying vec3 vViewDir;
varying vec3 vLocalPos;
varying float vDisplacement;

float sampleNucleusDisp(vec3 p, float speedTime, int octaves) {
  float pulse = 1.0 + sin(uProgress * 6.2831853) * 0.12 + uHoverIntensity * 0.42;
  vec3 flow = vec3(speedTime * 0.35, -speedTime * 0.28, speedTime * 0.22);
  float n = fbm3D(p * 0.85 + flow, octaves);
  return n * 0.11 * pulse;
}

void main() {
  int oct = uOctaves < 1 ? 1 : (uOctaves > 4 ? 4 : uOctaves);
  float speedTime = uTime * uFbmSpeed;

  // Perturb surface normal via finite differences along tangent frame.
  vec3 upRef = abs(normal.y) > 0.9 ? vec3(1.0, 0.0, 0.0) : vec3(0.0, 1.0, 0.0);
  vec3 tanU = normalize(cross(upRef, normal));
  vec3 tanV = normalize(cross(normal, tanU));
  float eps = 0.06;

  float d0 = sampleNucleusDisp(position, speedTime, oct);
  float du = sampleNucleusDisp(position + tanU * eps, speedTime, oct);
  float dv = sampleNucleusDisp(position + tanV * eps, speedTime, oct);

  vec3 displacedPos = position + normal * d0;
  vec3 perturbedNormal = normalize(
    normal - tanU * ((du - d0) / eps) * 0.42 - tanV * ((dv - d0) / eps) * 0.42
  );

  vLocalPos = displacedPos;
  vDisplacement = d0;

  vec4 mvPos = modelViewMatrix * vec4(displacedPos, 1.0);
  vNormalV = normalize(normalMatrix * perturbedNormal);
  vViewDir = normalize(-mvPos.xyz);

  gl_Position = projectionMatrix * mvPos;
}
`;

export const PLASMA_NUCLEUS_FRAGMENT_SHADER = /* glsl */ `
${GLSL_QUANTUM_NOISE_CHUNK}

uniform float uTime;
uniform float uFbmSpeed;
uniform float uProgress;
uniform float uHoverIntensity;
uniform int uOctaves;

varying vec3 vNormalV;
varying vec3 vViewDir;
varying vec3 vLocalPos;
varying float vDisplacement;

void main() {
  int oct = uOctaves < 1 ? 1 : (uOctaves > 4 ? 4 : uOctaves);
  float speedTime = uTime * uFbmSpeed;

  vec3 q;
  vec3 r;
  float warped = domainWarpedFbm(vLocalPos * 0.72, speedTime, oct, q, r);

  // Compute view-dependent Fresnel rim term.
  float fresnel = pow(1.0 - max(dot(normalize(vViewDir), normalize(vNormalV)), 0.0), 3.0);

  // Define linear RGB palette for #1E6BFF, #8B5CF6, #38E8FF, and HDR core.
  vec3 colVoid = vec3(0.004, 0.008, 0.022);
  vec3 colCobalt = vec3(0.012, 0.110, 0.650);
  vec3 colViolet = vec3(0.220, 0.075, 0.780);
  vec3 colCyan = vec3(0.039, 0.780, 1.000);
  vec3 colHdr = vec3(2.5, 3.0, 4.0);

  float qEnergy = clamp(length(q) * 0.75, 0.0, 1.0);
  float rWave = clamp(r.y * 0.5 + 0.5, 0.0, 1.0);

  vec3 baseColor = mix(colVoid, colCobalt * 0.16, smoothstep(-0.1, 0.48, warped));
  baseColor = mix(baseColor, colViolet * 0.22, smoothstep(0.38, 0.88, qEnergy) * 0.65);
  baseColor = mix(baseColor, colCyan * 0.12, smoothstep(0.62, 0.96, rWave) * 0.35);

  // Carve thin, high-contrast plasma lightning filaments against the dark void.
  float ridgePrimary = pow(clamp(1.0 - abs(warped * 5.2), 0.0, 1.0), 7.0);
  float ridgeSecondary = pow(clamp(1.0 - abs((r.x - q.y * 0.45) * 4.8), 0.0, 1.0), 7.8);
  float ridgeEnergy = ridgePrimary * 0.85 + ridgeSecondary * 0.55;

  // Modulate plasma surge across scroll progress and hover.
  float heroFocus = 1.0 - smoothstep(0.18, 0.48, uProgress);
  float energyBoost = 0.78 + heroFocus * 0.2 + uHoverIntensity * 0.6;
  float rimTight = pow(1.0 - max(dot(normalize(vViewDir), normalize(vNormalV)), 0.0), 4.5);

  vec3 color = baseColor * (0.42 + uHoverIntensity * 0.38);
  color += mix(colCyan, colHdr, clamp(ridgePrimary * 0.88, 0.0, 1.0)) * ridgeEnergy * energyBoost;
  color += mix(colViolet, colCyan, 0.65) * rimTight * (0.72 + uHoverIntensity * 0.65);

  // Output alpha 1.0 so physical glass transmission captures the nucleus.
  gl_FragColor = vec4(color, 1.0);
}
`;

export const EMITTER_CORONA_VERTEX_SHADER = /* glsl */ `
varying vec3 vNormalV;
varying vec3 vViewDir;

void main() {
  vec4 mvPos = modelViewMatrix * vec4(position, 1.0);
  vNormalV = normalize(normalMatrix * normal);
  vViewDir = normalize(-mvPos.xyz);
  gl_Position = projectionMatrix * mvPos;
}
`;

export const EMITTER_CORONA_FRAGMENT_SHADER = /* glsl */ `
uniform float uTime;
uniform float uHoverIntensity;
uniform vec3 uColorAccent;

varying vec3 vNormalV;
varying vec3 vViewDir;

void main() {
  float ndotv = max(dot(normalize(vViewDir), normalize(vNormalV)), 0.0);
  float coreGlow = pow(ndotv, 3.4);
  float edgeFalloff = pow(ndotv, 1.8);
  float flicker = 0.92 + 0.08 * sin(uTime * 9.5);

  vec3 hdrCore = vec3(1.6, 2.0, 2.6);
  vec3 color = mix(uColorAccent, hdrCore, coreGlow * 0.78) * (coreGlow * 1.15);
  color *= flicker * (1.0 + uHoverIntensity * 0.65);

  float alpha = clamp(edgeFalloff * (coreGlow * 0.72 + 0.14) * (0.75 + uHoverIntensity * 0.25), 0.0, 1.0);
  gl_FragColor = vec4(color, alpha);
}
`;

export const ELECTRIC_ARC_VERTEX_SHADER = /* glsl */ `
${GLSL_QUANTUM_NOISE_CHUNK}

uniform float uTime;
uniform float uTubeRadius;
uniform float uArcJitterAmplitude;
uniform float uArcSeed;
uniform float uHoverIntensity;

varying vec2 vUv;
varying vec3 vNormalV;
varying vec3 vViewDir;

void main() {
  vUv = uv;
  float taper = sin(uv.x * 3.14159265);

  // Reconstruct tube centerline before applying taper and curl jitter.
  vec3 spinePos = position - normal * uTubeRadius;

  float phase = uv.x * 9.5 + uArcSeed * 6.2831853;
  vec3 arcNoise = vec3(
    snoise(vec3(phase, uTime * 6.8, uArcSeed)),
    snoise(vec3(phase + 13.7, uTime * 7.4, uArcSeed + 4.1)),
    snoise(vec3(phase + 27.3, -uTime * 6.2, uArcSeed + 9.3))
  );

  float jitterScale = uArcJitterAmplitude * (1.0 + uHoverIntensity * 0.75) * taper;
  vec3 displacedPos = spinePos + normal * (uTubeRadius * taper) + arcNoise * jitterScale;

  vec4 mvPos = modelViewMatrix * vec4(displacedPos, 1.0);
  vNormalV = normalize(normalMatrix * normal);
  vViewDir = normalize(-mvPos.xyz);

  gl_Position = projectionMatrix * mvPos;
}
`;

export const ELECTRIC_ARC_FRAGMENT_SHADER = /* glsl */ `
uniform float uTime;
uniform float uProgress;
uniform float uArcSeed;
uniform float uHoverIntensity;
uniform vec3 uColorAccent;

varying vec2 vUv;
varying vec3 vNormalV;
varying vec3 vViewDir;

void main() {
  float endFade = sin(vUv.x * 3.14159265);
  float radialCore = pow(max(dot(normalize(vViewDir), normalize(vNormalV)), 0.0), 1.35);

  // Drive rapid plasma packets from emitter node into the nucleus.
  float packetPos = fract(vUv.x * 2.5 - uTime * 1.65 + uArcSeed);
  float packet = exp(-pow((packetPos - 0.5) / 0.14, 2.0));
  float flicker = 0.82 + 0.18 * sin(uTime * 21.0 + vUv.x * 16.0 + uArcSeed * 12.0);

  // Attenuate arcs smoothly after passing the hero core stage.
  float stageVisibility = 1.0 - smoothstep(0.32, 0.58, uProgress) * 0.65;

  vec3 colCyan = vec3(0.039, 0.807, 1.000);
  vec3 colHdr = vec3(2.5, 3.0, 4.0);
  vec3 sheath = mix(uColorAccent, colCyan, 0.55);
  vec3 color = mix(sheath, colHdr, clamp(radialCore * 0.72 + packet * 0.55, 0.0, 1.0));
  color *= (0.85 + packet * 1.35 + uHoverIntensity * 0.85) * flicker * stageVisibility;

  float alpha = clamp(endFade * (0.48 + radialCore * 0.52 + packet * 0.4) * stageVisibility, 0.0, 1.0);
  if (alpha < 0.01) discard;
  gl_FragColor = vec4(color, alpha);
}
`;

export const CONDUIT_RIBBON_VERTEX_SHADER = /* glsl */ `
${GLSL_QUANTUM_NOISE_CHUNK}

uniform float uTime;
uniform float uTubeRadius;
uniform float uArcJitterAmplitude;
uniform float uFilamentSeed;

varying vec2 vUv;
varying vec3 vNormalV;
varying vec3 vViewDir;
varying vec3 vWorldPos;

void main() {
  vUv = uv;
  float taper = sin(uv.x * 3.14159265);
  vec3 spinePos = position - normal * uTubeRadius;

  float flow = uv.x * 6.0 - uTime * 1.35 + uFilamentSeed * 5.0;
  vec3 ripple = vec3(
    snoise(vec3(flow, uFilamentSeed, uTime * 0.65)),
    snoise(vec3(flow + 8.3, uFilamentSeed + 3.1, uTime * 0.55)),
    snoise(vec3(flow + 19.7, uFilamentSeed + 7.4, -uTime * 0.60))
  );

  float swayScale = uArcJitterAmplitude * 0.45 * taper;
  vec3 displacedPos = spinePos + normal * (uTubeRadius * taper) + ripple * swayScale;

  vec4 worldPos = modelMatrix * vec4(displacedPos, 1.0);
  vWorldPos = worldPos.xyz;

  vec4 mvPos = viewMatrix * worldPos;
  vNormalV = normalize(normalMatrix * normal);
  vViewDir = normalize(-mvPos.xyz);

  gl_Position = projectionMatrix * mvPos;
}
`;

export const CONDUIT_RIBBON_FRAGMENT_SHADER = /* glsl */ `
${GLSL_QUANTUM_NOISE_CHUNK}

uniform float uTime;
uniform float uProgress;
uniform float uFilamentSeed;
uniform float uHoverIntensity;

varying vec2 vUv;
varying vec3 vNormalV;
varying vec3 vViewDir;
varying vec3 vWorldPos;

void main() {
  float endFade = sin(vUv.x * 3.14159265);
  float radialCore = pow(max(dot(normalize(vViewDir), normalize(vNormalV)), 0.0), 1.45);

  // Peak conduit intensity across Waypoint 3 (scroll 0.50 to 0.72).
  float wp3In = smoothstep(0.42, 0.52, uProgress);
  float wp3Out = 1.0 - smoothstep(0.70, 0.84, uProgress);
  float wp3Peak = clamp(wp3In * wp3Out, 0.0, 1.0);

  float packetSpeed = mix(0.26, 0.78, wp3Peak);
  float pA = fract(vUv.x * 3.0 - uTime * packetSpeed + uFilamentSeed);
  float pulseA = exp(-pow((pA - 0.5) / 0.095, 2.0));
  float pB = fract(vUv.x * 2.0 - uTime * (packetSpeed * 0.72) + uFilamentSeed * 1.9 + 0.4);
  float pulseB = exp(-pow((pB - 0.5) / 0.075, 2.0));
  float packet = clamp(pulseA + pulseB * 0.85, 0.0, 1.5);

  float shimmer = snoise(vWorldPos * 0.42 + vec3(0.0, uTime * 0.65, uFilamentSeed)) * 0.5 + 0.5;

  vec3 colCobalt = vec3(0.013, 0.147, 1.000);
  vec3 colViolet = vec3(0.258, 0.107, 0.922);
  vec3 colCyan = vec3(0.039, 0.807, 1.000);
  vec3 colHdr = vec3(2.5, 3.0, 4.0);

  vec3 carrierColor = mix(colCobalt, colViolet, shimmer);
  carrierColor = mix(carrierColor, colCyan, radialCore * 0.75);

  float stageGain = 0.42 + wp3Peak * 1.15 + uHoverIntensity * 0.30;
  vec3 color = carrierColor * (0.45 + radialCore * 0.75) * stageGain;
  color += mix(colCyan, colHdr, clamp(radialCore * 0.65 + 0.35, 0.0, 1.0)) * packet * (0.75 + wp3Peak * 1.35);

  float alpha = clamp(endFade * (0.28 + radialCore * 0.45 + packet * 0.55) * (0.65 + wp3Peak * 0.35), 0.0, 1.0);
  if (alpha < 0.01) discard;
  gl_FragColor = vec4(color, alpha);
}
`;

export const DLQ_TORUS_VERTEX_SHADER = /* glsl */ `
${GLSL_QUANTUM_NOISE_CHUNK}

uniform float uTime;
uniform float uFbmSpeed;

varying vec2 vUv;
varying vec3 vNormalV;
varying vec3 vViewDir;
varying vec3 vLocalPos;

void main() {
  vUv = uv;
  float wave = snoise(position * 0.75 + vec3(uTime * uFbmSpeed * 0.5, -uTime * 0.35, 0.0));
  vec3 displacedPos = position + normal * (wave * 0.045);

  vLocalPos = displacedPos;
  vec4 mvPos = modelViewMatrix * vec4(displacedPos, 1.0);
  vNormalV = normalize(normalMatrix * normal);
  vViewDir = normalize(-mvPos.xyz);

  gl_Position = projectionMatrix * mvPos;
}
`;

export const DLQ_TORUS_FRAGMENT_SHADER = /* glsl */ `
${GLSL_QUANTUM_NOISE_CHUNK}

uniform float uTime;
uniform float uFbmSpeed;
uniform float uProgress;
uniform float uHoverIntensity;

varying vec2 vUv;
varying vec3 vNormalV;
varying vec3 vViewDir;
varying vec3 vLocalPos;

void main() {
  float fresnel = pow(1.0 - max(dot(normalize(vViewDir), normalize(vNormalV)), 0.0), 2.5);

  // Compute helical magnetic confinement bands around the torus.
  float helixA = sin(vUv.x * 37.69911 + vUv.y * 12.56637 - uTime * 2.4);
  float helixB = sin(vUv.x * 18.84955 - vUv.y * 18.84955 + uTime * 1.8);
  float bands = pow(clamp(helixA * 0.5 + 0.5, 0.0, 1.0), 4.0) + pow(clamp(helixB * 0.5 + 0.5, 0.0, 1.0), 5.0) * 0.65;

  float plasma = fbm3D(vLocalPos * 0.65 + vec3(uTime * uFbmSpeed * 0.4, 0.0, -uTime * 0.25), 3) * 0.5 + 0.5;
  float wp4Focus = smoothstep(0.66, 0.80, uProgress);

  vec3 colCyan = vec3(0.039, 0.807, 1.000);
  vec3 colViolet = vec3(0.258, 0.107, 0.922);
  vec3 colQuarantine = vec3(0.960, 0.160, 0.380);
  vec3 colHdr = vec3(2.5, 3.0, 4.0);

  vec3 fieldColor = mix(colViolet, colCyan, plasma);
  fieldColor = mix(fieldColor, colQuarantine, pow(plasma, 2.2) * 0.45);

  float energy = (0.55 + wp4Focus * 0.95 + uHoverIntensity * 0.40);
  vec3 color = fieldColor * (fresnel * 1.25 + bands * 0.65) * energy;
  color += colHdr * bands * fresnel * 0.95 * energy;

  float alpha = clamp((fresnel * 0.72 + bands * 0.34) * (0.45 + wp4Focus * 0.55), 0.0, 1.0);
  gl_FragColor = vec4(color, alpha);
}
`;

export const DLQ_VORTEX_PARTICLE_VERTEX_SHADER = /* glsl */ `
attribute float aRadius;
attribute float aAngle;
attribute float aSpeed;
attribute float aHeight;
attribute float aSeed;

uniform float uTime;
uniform float uProgress;
uniform float uPointScale;
uniform float uHoverIntensity;

varying float vHeat;
varying float vAlpha;

void main() {
  float wp4Focus = smoothstep(0.64, 0.80, uProgress);
  float orbitSpeed = aSpeed * (0.85 + wp4Focus * 0.85 + uHoverIntensity * 0.5);
  float theta = aAngle + uTime * orbitSpeed;

  // Add poloidal bobbing inside the magnetic containment torus well.
  float poloidalPhase = theta * 2.0 + aSeed * 6.2831853 + uTime * 1.6;
  float r = aRadius + sin(poloidalPhase) * 0.32;
  float y = aHeight + cos(poloidalPhase) * 0.28;

  vec3 pos = vec3(cos(theta) * r, y, sin(theta) * r);

  vHeat = clamp(0.35 + 0.65 * fract(aSeed * 11.7 + sin(poloidalPhase) * 0.5) + wp4Focus * 0.25, 0.0, 1.0);
  vAlpha = (0.45 + 0.55 * fract(aSeed * 23.1)) * (0.55 + wp4Focus * 0.45);

  vec4 mvPos = modelViewMatrix * vec4(pos, 1.0);
  gl_PointSize = clamp((uPointScale * (0.85 + fract(aSeed * 7.3) * 0.95)) / max(1.0, -mvPos.z), 1.5, 9.0);
  gl_Position = projectionMatrix * mvPos;
}
`;

export const DLQ_VORTEX_PARTICLE_FRAGMENT_SHADER = /* glsl */ `
uniform float uProgress;
uniform float uHoverIntensity;

varying float vHeat;
varying float vAlpha;

void main() {
  vec2 uv = gl_PointCoord - vec2(0.5);
  float dist = length(uv);
  if (dist > 0.5) discard;

  float coreMask = pow(1.0 - dist * 2.0, 1.8);
  float wp4Focus = smoothstep(0.64, 0.80, uProgress);

  vec3 colViolet = vec3(0.258, 0.107, 0.922);
  vec3 colCyan = vec3(0.039, 0.807, 1.000);
  vec3 colHdr = vec3(2.5, 3.0, 4.0);

  vec3 baseCol = mix(colViolet, colCyan, vHeat);
  vec3 color = mix(baseCol, colHdr, pow(coreMask, 2.0) * (0.65 + wp4Focus * 0.45 + uHoverIntensity * 0.35));

  gl_FragColor = vec4(color, coreMask * vAlpha);
}
`;

/**
 * Full-screen post-processing chromatic aberration and radial zoom transition pass.
 */
export const LensTransitionShader = {
  name: 'DeadHookLensTransitionShader',
  uniforms: {
    tDiffuse: { value: null as THREE.Texture | null },
    uTransition: { value: 0.0 },
    uTime: { value: 0.0 },
  },
  vertexShader: /* glsl */ `
    varying vec2 vUv;

    void main() {
      vUv = uv;
      gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
    }
  `,
  fragmentShader: /* glsl */ `
    uniform sampler2D tDiffuse;
    uniform float uTransition;
    uniform float uTime;
    varying vec2 vUv;

    void main() {
      if (uTransition < 0.001) {
        gl_FragColor = texture2D(tDiffuse, vUv);
        return;
      }

      vec2 centered = vUv - vec2(0.5);
      float dist = length(centered);
      vec2 dir = dist > 0.0001 ? centered / dist : vec2(0.0);

      // Apply subtle radial zoom and RGB chromatic split during waypoint plunges.
      float zoomFactor = 1.0 - uTransition * 0.035 * dist;
      vec2 zoomedUv = vec2(0.5) + centered * zoomFactor;
      float split = uTransition * (0.018 + 0.004 * sin(uTime * 12.0)) * (0.35 + dist);

      float r = texture2D(tDiffuse, zoomedUv + dir * split).r;
      float g = texture2D(tDiffuse, zoomedUv).g;
      float b = texture2D(tDiffuse, zoomedUv - dir * split).b;

      vec3 deepVoidTint = vec3(0.012, 0.020, 0.038);
      vec3 col = mix(vec3(r, g, b), deepVoidTint, uTransition * 0.16);
      gl_FragColor = vec4(col, 1.0);
    }
  `,
};

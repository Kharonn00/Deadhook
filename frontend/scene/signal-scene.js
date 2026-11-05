// DeadHook hero backdrop: packets arrive, loop through retries, then deliver.
// One fullscreen fragment shader. No 3D library. About 2 KB gzip.
// This file is a build source. esbuild writes app/static/js/signal-scene.js.

const VERT = `#version 300 es
void main() {
  vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
  gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}`;

const FRAG = `#version 300 es
precision highp float;

uniform vec2 u_res;
uniform float u_time;
uniform float u_scroll;
uniform float u_fade;

out vec4 outColor;

const vec3 VIOLET = vec3(0.55, 0.45, 1.00);
const vec3 AMBER  = vec3(1.00, 0.62, 0.20);
const vec3 GREEN  = vec3(0.30, 0.90, 0.65);

void main() {
  vec2 uv = gl_FragCoord.xy / u_res;
  float aspect = u_res.x / u_res.y;
  vec3 col = vec3(0.0);

  // Dim the middle of the screen. The headline and the copy sit there.
  float focus = mix(0.28, 1.0, smoothstep(0.14, 0.32, abs(uv.x - 0.5)));
  float fade = smoothstep(0.04, 0.18, uv.y) * (1.0 - smoothstep(0.78, 0.98, uv.y));
  float edge = smoothstep(0.0, 0.05, uv.x) * (1.0 - smoothstep(0.95, 1.0, uv.x));
  // u_fade drops the scene as the page scrolls past the follow range.
  float band = focus * fade * edge * u_fade;

  float hubX = 0.84;
  float rX = 0.045 / aspect;

  for (int i = 0; i < 5; i++) {
    float fi = float(i);
    // u_scroll lifts the field as the page scrolls, so the motion follows.
    float y0 = 0.32 + fi * 0.09 - u_scroll * 0.62;
    float y = y0 + 0.010 * sin(uv.x * 5.0 + fi * 1.9 + u_time * 0.20);

    // The lane.
    float dl = uv.y - y;
    col += VIOLET * exp(-dl * dl / 0.00004) * 0.20 * band;

    // The retry loop ring. It pulses while packets pass through it.
    vec2 hp = vec2(hubX, y0);
    float hr = length((uv - hp) * vec2(aspect, 1.0));
    float pulse = 0.55 + 0.45 * sin(u_time * 1.2 + fi * 1.3);
    col += VIOLET * exp(-pow((hr - 0.045) / 0.004, 2.0)) * 0.24 * pulse * band;

    // Three packets per lane, evenly spaced in time.
    for (int k = 0; k < 3; k++) {
      float u = fract(u_time * (0.075 + fi * 0.005) + float(k) * 0.333 + fi * 0.07);
      vec2 pos;
      vec3 tint;

      if (u < 0.70) {
        pos = vec2(mix(-0.04, hubX - rX, u / 0.70), y);
        tint = VIOLET;
      } else if (u < 0.86) {
        float a = (u - 0.70) / 0.16 * 6.28318 + 3.14159;
        pos = vec2(hubX + rX * cos(a), y0 + 0.045 * sin(a));
        tint = AMBER;
      } else {
        pos = vec2(mix(hubX - rX, 1.06, (u - 0.86) / 0.14), y);
        tint = GREEN;
      }

      vec2 d = (uv - pos) * vec2(aspect, 1.0);
      float g = exp(-dot(d, d) / 0.000038);
      col += tint * g * 2.4 * band;
    }
  }

  // A very faint grid. It gives the eye a reference for the motion.
  vec2 grid = abs(fract(uv * vec2(24.0, 12.0)) - 0.5);
  float lines = smoothstep(0.49, 0.50, max(grid.x, grid.y));
  col += vec3(0.30, 0.32, 0.55) * lines * 0.07 * band;

  // Static dither. It stops banding in the dark gradients.
  float noise = fract(sin(dot(gl_FragCoord.xy, vec2(12.9898, 78.233))) * 43758.5453);
  col += (noise - 0.5) / 255.0;

  float a = clamp(max(col.r, max(col.g, col.b)), 0.0, 1.0);
  outColor = vec4(col, a);
}`;

function compile(gl, type, source) {
  const shader = gl.createShader(type);
  gl.shaderSource(shader, source);
  gl.compileShader(shader);
  if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
    throw new Error(gl.getShaderInfoLog(shader) || "shader compile failed");
  }
  return shader;
}

export function mount(canvas) {
  const gl = canvas.getContext("webgl2", {
    alpha: true,
    antialias: false,
    depth: false,
    stencil: false,
    premultipliedAlpha: false,
    powerPreference: "low-power",
  });
  if (!gl) return null;

  const program = gl.createProgram();
  gl.attachShader(program, compile(gl, gl.VERTEX_SHADER, VERT));
  gl.attachShader(program, compile(gl, gl.FRAGMENT_SHADER, FRAG));
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
    throw new Error(gl.getProgramInfoLog(program) || "program link failed");
  }
  gl.useProgram(program);

  const uRes = gl.getUniformLocation(program, "u_res");
  const uTime = gl.getUniformLocation(program, "u_time");
  const uScroll = gl.getUniformLocation(program, "u_scroll");
  const uFade = gl.getUniformLocation(program, "u_fade");

  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  let elapsed = 0;
  let last = 0;
  let raf = 0;
  let userPaused = false;
  let started = false;
  let progress = 0;
  let alpha = 1;

  // Follow the page for 1.8 viewport heights. Hold full strength while the
  // hero is on screen, then fade out across the next two sections.
  const FOLLOW_SCREENS = 1.8;
  const FADE_FROM = 0.55;

  function smoothstep(a, b, x) {
    const t = Math.min(1, Math.max(0, (x - a) / (b - a)));
    return t * t * (3 - 2 * t);
  }

  function readScroll() {
    const range = Math.max(1, window.innerHeight * FOLLOW_SCREENS);
    progress = Math.min(1, Math.max(0, window.scrollY / range));
    alpha = 1 - smoothstep(FADE_FROM, 1, progress);
  }

  function draw() {
    const dpr = Math.min(window.devicePixelRatio || 1, 1.25);
    const w = Math.max(1, Math.round(canvas.clientWidth * dpr));
    const h = Math.max(1, Math.round(canvas.clientHeight * dpr));
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
      gl.viewport(0, 0, w, h);
    }
    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.uniform2f(uRes, w, h);
    gl.uniform1f(uTime, elapsed);
    gl.uniform1f(uScroll, progress);
    gl.uniform1f(uFade, alpha);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
    if (!started) {
      started = true;
      canvas.classList.add("dh-scene-on");
    }
  }

  function frame(now) {
    if (!last) last = now;
    elapsed += Math.min(now - last, 100) / 1000;
    last = now;
    draw();
    raf = window.requestAnimationFrame(frame);
  }

  function stop() {
    if (raf) window.cancelAnimationFrame(raf);
    raf = 0;
    last = 0;
  }

  function update() {
    readScroll();
    const shouldRun = !userPaused && !document.hidden && !reduceMotion.matches && progress < 1;
    if (shouldRun && !raf) raf = window.requestAnimationFrame(frame);
    if (!shouldRun && raf) {
      stop();
      // Draw one last frame so a jump past the end clears the canvas.
      draw();
    }
  }

  function setPaused(value) {
    userPaused = Boolean(value);
    update();
  }

  // First paint. If motion is reduced, this is the only paint.
  readScroll();
  draw();

  const onVisibility = () => update();
  const onMotionChange = () => update();
  const onScroll = () => update();
  const onResize = () => update();
  document.addEventListener("visibilitychange", onVisibility);
  reduceMotion.addEventListener("change", onMotionChange);
  window.addEventListener("scroll", onScroll, { passive: true });
  window.addEventListener("resize", onResize);

  canvas.addEventListener("webglcontextlost", (event) => {
    event.preventDefault();
    stop();
    canvas.classList.remove("dh-scene-on");
  });

  update();

  return {
    setPaused,
    destroy() {
      stop();
      document.removeEventListener("visibilitychange", onVisibility);
      reduceMotion.removeEventListener("change", onMotionChange);
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", onResize);
      gl.deleteProgram(program);
    },
  };
}

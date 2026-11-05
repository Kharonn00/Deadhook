var C=`#version 300 es
void main() {
  vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
  gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}`,O=`#version 300 es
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
}`;function b(o,e,i){let n=o.createShader(e);if(o.shaderSource(n,i),o.compileShader(n),!o.getShaderParameter(n,o.COMPILE_STATUS))throw new Error(o.getShaderInfoLog(n)||"shader compile failed");return n}function X(o){let e=o.getContext("webgl2",{alpha:!0,antialias:!1,depth:!1,stencil:!1,premultipliedAlpha:!1,powerPreference:"low-power"});if(!e)return null;let i=e.createProgram();if(e.attachShader(i,b(e,e.VERTEX_SHADER,C)),e.attachShader(i,b(e,e.FRAGMENT_SHADER,O)),e.linkProgram(i),!e.getProgramParameter(i,e.LINK_STATUS))throw new Error(e.getProgramInfoLog(i)||"program link failed");e.useProgram(i);let n=e.getUniformLocation(i,"u_res"),M=e.getUniformLocation(i,"u_time"),R=e.getUniformLocation(i,"u_scroll"),T=e.getUniformLocation(i,"u_fade"),f=window.matchMedia("(prefers-reduced-motion: reduce)"),p=0,c=0,r=0,v=!1,g=!1,d=0,w=1,A=1.8,I=.55;function P(t,s,l){let m=Math.min(1,Math.max(0,(l-t)/(s-t)));return m*m*(3-2*m)}function E(){let t=Math.max(1,window.innerHeight*A);d=Math.min(1,Math.max(0,window.scrollY/t)),w=1-P(I,1,d)}function u(){let t=Math.min(window.devicePixelRatio||1,1.25),s=Math.max(1,Math.round(o.clientWidth*t)),l=Math.max(1,Math.round(o.clientHeight*t));(o.width!==s||o.height!==l)&&(o.width=s,o.height=l,e.viewport(0,0,s,l)),e.clearColor(0,0,0,0),e.clear(e.COLOR_BUFFER_BIT),e.uniform2f(n,s,l),e.uniform1f(M,p),e.uniform1f(R,d),e.uniform1f(T,w),e.drawArrays(e.TRIANGLES,0,3),g||(g=!0,o.classList.add("dh-scene-on"))}function _(t){c||(c=t),p+=Math.min(t-c,100)/1e3,c=t,u(),r=window.requestAnimationFrame(_)}function h(){r&&window.cancelAnimationFrame(r),r=0,c=0}function a(){E();let t=!v&&!document.hidden&&!f.matches&&d<1;t&&!r&&(r=window.requestAnimationFrame(_)),!t&&r&&(h(),u())}function F(t){v=!!t,a()}E(),u();let x=()=>a(),L=()=>a(),y=()=>a(),S=()=>a();return document.addEventListener("visibilitychange",x),f.addEventListener("change",L),window.addEventListener("scroll",y,{passive:!0}),window.addEventListener("resize",S),o.addEventListener("webglcontextlost",t=>{t.preventDefault(),h(),o.classList.remove("dh-scene-on")}),a(),{setPaused:F,destroy(){h(),document.removeEventListener("visibilitychange",x),f.removeEventListener("change",L),window.removeEventListener("scroll",y),window.removeEventListener("resize",S),e.deleteProgram(i)}}}export{X as mount};

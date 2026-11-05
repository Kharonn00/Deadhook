var L=`#version 300 es
void main() {
  vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
  gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}`,T=`#version 300 es
precision highp float;

uniform vec2 u_res;
uniform float u_time;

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
  float band = focus * fade * edge;

  float hubX = 0.84;
  float rX = 0.045 / aspect;

  for (int i = 0; i < 5; i++) {
    float fi = float(i);
    float y0 = 0.32 + fi * 0.09;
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
}`;function y(t,e,i){let r=t.createShader(e);if(t.shaderSource(r,i),t.compileShader(r),!t.getShaderParameter(r,t.COMPILE_STATUS))throw new Error(t.getShaderInfoLog(r)||"shader compile failed");return r}function I(t){let e=t.getContext("webgl2",{alpha:!0,antialias:!1,depth:!1,stencil:!1,premultipliedAlpha:!1,powerPreference:"low-power"});if(!e)return null;let i=e.createProgram();if(e.attachShader(i,y(e,e.VERTEX_SHADER,L)),e.attachShader(i,y(e,e.FRAGMENT_SHADER,T)),e.linkProgram(i),!e.getProgramParameter(i,e.LINK_STATUS))throw new Error(e.getProgramInfoLog(i)||"program link failed");e.useProgram(i);let r=e.getUniformLocation(i,"u_res"),b=e.getUniformLocation(i,"u_time"),d=window.matchMedia("(prefers-reduced-motion: reduce)"),u=0,a=0,n=0,h=!1,m=!0,p=!1;function v(){let o=Math.min(window.devicePixelRatio||1,1.5),c=Math.max(1,Math.round(t.clientWidth*o)),l=Math.max(1,Math.round(t.clientHeight*o));(t.width!==c||t.height!==l)&&(t.width=c,t.height=l,e.viewport(0,0,c,l)),e.clearColor(0,0,0,0),e.clear(e.COLOR_BUFFER_BIT),e.uniform2f(r,c,l),e.uniform1f(b,u),e.drawArrays(e.TRIANGLES,0,3),p||(p=!0,t.classList.add("dh-scene-on"))}function g(o){a||(a=o),u+=Math.min(o-a,100)/1e3,a=o,v(),n=window.requestAnimationFrame(g)}function f(){n&&window.cancelAnimationFrame(n),n=0,a=0}function s(){let o=!h&&m&&!document.hidden&&!d.matches;o&&!n&&(n=window.requestAnimationFrame(g)),!o&&n&&f()}function _(o){h=!!o,s()}v();let w=()=>s(),E=()=>s();document.addEventListener("visibilitychange",w),d.addEventListener("change",E);let x=new IntersectionObserver(o=>{m=o[0].isIntersecting,s()});return x.observe(t),t.addEventListener("webglcontextlost",o=>{o.preventDefault(),f(),t.classList.remove("dh-scene-on")}),s(),{setPaused:_,destroy(){f(),x.disconnect(),document.removeEventListener("visibilitychange",w),d.removeEventListener("change",E),e.deleteProgram(i)}}}export{I as mount};

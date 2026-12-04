// HUD hologram: a slowly orbiting wireframe of the home city with live network beams.
// Same-origin only: three.js and the map come from /static, flows from /api/net.
import * as THREE from "three";
import { EffectComposer } from "three/addons/postprocessing/EffectComposer.js";
import { RenderPass } from "three/addons/postprocessing/RenderPass.js";
import { UnrealBloomPass } from "three/addons/postprocessing/UnrealBloomPass.js";
import { OutputPass } from "three/addons/postprocessing/OutputPass.js";
const ctl = { yaw: 0, pitch: 0, zoom: 1, auto: 0, prevT: 0, drag: false, x: 0, y: 0, last: -1e9, pts: new Map(), pinch: 0 };

const AMBER = 0xffb347, CYAN = 0x5fe3ff;
const FPS = 30, ORBIT_S = 90, NET_POLL_MS = 10000, MAX_BEAMS = 12;
const SLOW_MS = 40, SLOW_WINDOW_MS = 3000;

const canvas = document.getElementById("holo");
const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
const $ = id => document.getElementById(id);

let load = 0;          // system.load[0] / cpus, fed by the HUD's /api/state poll
let onScreen = true;   // IntersectionObserver
let drawFrame = () => {};
let gl = null;

window.hudHolo = { setLoad(x) { load = Math.max(0, Math.min(4, +x || 0)); } };

function active() { return !document.hidden && onScreen; }

/* ---------------------------------------------------------------- network panel (works without WebGL) */
let netTimer = null, flows = [];

function drawPanel(n) {
  const link = $("netlink");
  if (n.router_link === "online") {
    link.textContent = "ROUTER LINK ONLINE";
    link.className = "netlink ok";
  } else {
    link.textContent = "ROUTER LINK OFFLINE: showing this VM's own connections";
    link.className = "netlink warn";
  }
  $("nettotal").textContent = `${n.total} connections · ${n.unlocated} unlocated`;
  const list = $("netflows");
  list.replaceChildren(...n.flows.slice(0, 6).map(f => {
    const li = document.createElement("li");
    const cc = document.createElement("b");
    cc.textContent = f.cc;
    const name = document.createElement("span");
    name.textContent = f.name;
    const count = document.createElement("span");
    count.className = "mono";
    count.textContent = f.count;
    li.append(cc, name, count);
    return li;
  }));
}

async function pollNet() {
  try {
    const r = await fetch("/api/net", { cache: "no-store" });
    if (!r.ok) throw new Error(r.status);
    const n = await r.json();
    flows = (n.flows || []).slice(0, MAX_BEAMS);
    drawPanel(n);
    setBeams(flows);
    if (reduced) drawFrame();
  } catch {
    $("netlink").textContent = "NETWORK FEED UNAVAILABLE";
    $("netlink").className = "netlink warn";
  }
}

function syncNetPolling() {
  if (active() && !netTimer) { pollNet(); netTimer = setInterval(pollNet, NET_POLL_MS); }
  if (!active() && netTimer) { clearInterval(netTimer); netTimer = null; }
}

/* ---------------------------------------------------------------- scene */
function hasWebGL() {
  try { return !!document.createElement("canvas").getContext("webgl2"); } catch { return false; }
}

function glowTexture(rgb) {
  const c = document.createElement("canvas");
  c.width = c.height = 64;
  const g = c.getContext("2d"), grad = g.createRadialGradient(32, 32, 0, 32, 32, 32);
  grad.addColorStop(0, `rgba(${rgb},1)`); grad.addColorStop(.3, `rgba(${rgb},.6)`); grad.addColorStop(1, `rgba(${rgb},0)`);
  g.fillStyle = grad; g.fillRect(0, 0, 64, 64);
  return new THREE.CanvasTexture(c);
}

function lineMat(color, opacity) {
  return new THREE.LineBasicMaterial({ color, transparent: true, opacity, blending: THREE.AdditiveBlending, depthWrite: false });
}

// One LineSegments per colour: polylines [x,z,x,z,...] become segment pairs at height y.
function roadLines(lines, y, color, opacity) {
  const pos = [];
  for (const l of lines) for (let i = 0; i + 3 < l.length; i += 2) pos.push(l[i], y, l[i + 1], l[i + 2], y, l[i + 3]);
  const geo = new THREE.BufferGeometry();
  geo.setAttribute("position", new THREE.Float32BufferAttribute(pos, 3));
  return new THREE.LineSegments(geo, lineMat(color, opacity));
}

function landmarkLines(marks) {
  const pos = [], s = 0.25;
  for (const m of marks) {
    pos.push(m.x, 0, m.z, m.x, m.h * 3, m.z);
    pos.push(m.x - s, 0, m.z - s, m.x + s, 0, m.z - s, m.x + s, 0, m.z - s, m.x + s, 0, m.z + s,
             m.x + s, 0, m.z + s, m.x - s, 0, m.z + s, m.x - s, 0, m.z + s, m.x - s, 0, m.z - s);
  }
  const geo = new THREE.BufferGeometry();
  geo.setAttribute("position", new THREE.Float32BufferAttribute(pos, 3));
  return new THREE.LineSegments(geo, lineMat(CYAN, 0.8));
}

let setBeams = () => {};
let scene, camera, renderer, composer, bloom, beacon, ring, beams = [];
let bloomOn = true, samples = [], lastFrame = 0, lastRender = 0;

function labelSprite() {
  const c = document.createElement("canvas");
  c.width = 64; c.height = 32;
  const tex = new THREE.CanvasTexture(c);
  const sp = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex, transparent: true, depthWrite: false }));
  sp.scale.set(2, 1, 1);
  sp.userData = { c, tex, text: "" };
  return sp;
}

function setLabel(sp, text) {
  if (sp.userData.text === text) return;
  const { c, tex } = sp.userData, g = c.getContext("2d");
  g.clearRect(0, 0, 64, 32);
  g.font = "bold 20px ui-monospace, monospace"; g.textAlign = "center"; g.textBaseline = "middle";
  g.fillStyle = "#ffd9a0"; g.fillText(text, 32, 16);
  tex.needsUpdate = true;
  sp.userData.text = text;
}

async function build() {
  const map = await (await fetch("/static/data/sa_map.json")).json();
  const b = map.beacon;

  renderer = new THREE.WebGLRenderer({ canvas, antialias: false, powerPreference: "low-power" });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 1.5));
  renderer.setClearColor(0x000000, 1);
  scene = new THREE.Scene();
  scene.fog = new THREE.Fog(0x000000, 35, 80);
  camera = new THREE.PerspectiveCamera(45, 2, 0.1, 200);
  setupControls(canvas);

  // Map: at most 4 draw calls (motorway, trunk+primary, grid, landmarks)
  scene.add(roadLines(map.roads.motorway, 0.12, AMBER, 0.9));
  scene.add(roadLines([...map.roads.trunk, ...map.roads.primary], 0.04, CYAN, 0.55));
  const grid = new THREE.GridHelper(60, 30, CYAN, CYAN);
  grid.material.transparent = true; grid.material.opacity = 0.03; grid.material.depthWrite = false;
  scene.add(grid);
  scene.add(landmarkLines(map.landmarks));

  // Beacon: approximate home, pulsing amber
  beacon = new THREE.Sprite(new THREE.SpriteMaterial({ map: glowTexture("255,179,71"), blending: THREE.AdditiveBlending, depthWrite: false }));
  beacon.position.set(b.x, 0.4, b.z);
  scene.add(beacon);
  ring = new THREE.Mesh(new THREE.RingGeometry(0.9, 1, 48),
    new THREE.MeshBasicMaterial({ color: AMBER, transparent: true, blending: THREE.AdditiveBlending, depthWrite: false, side: THREE.DoubleSide }));
  ring.rotation.x = -Math.PI / 2;
  ring.position.set(b.x, 0.15, b.z);
  scene.add(ring);

  // Beams: fixed pool of arcs, pulses and labels; geometry is reused on every update
  const pulseTex = glowTexture("255,217,160");
  for (let i = 0; i < MAX_BEAMS; i++) {
    const geo = new THREE.BufferGeometry();
    geo.setAttribute("position", new THREE.Float32BufferAttribute(new Float32Array(33 * 3), 3));
    const line = new THREE.Line(geo, lineMat(AMBER, 0.6));
    const pulse = new THREE.Sprite(new THREE.SpriteMaterial({ map: pulseTex, blending: THREE.AdditiveBlending, depthWrite: false }));
    const label = labelSprite();
    line.visible = pulse.visible = label.visible = false;
    scene.add(line, pulse, label);
    beams.push({ line, pulse, label, curve: null, speed: 0.2 });
  }
  setBeams = list => {
    const max = Math.max(1, ...list.map(f => f.count));
    beams.forEach((bm, i) => {
      const f = list[i];
      bm.line.visible = bm.pulse.visible = bm.label.visible = !!f;
      if (!f) return;
      const rad = f.bearing * Math.PI / 180, len = Math.min(30, Math.max(8, Math.log10(Math.max(f.km, 10)) * 7));
      const start = new THREE.Vector3(b.x, 0.4, b.z);
      const end = new THREE.Vector3(b.x + Math.sin(rad) * len, 0.2, b.z - Math.cos(rad) * len);
      const mid = start.clone().lerp(end, 0.5); mid.y = len * 0.45;
      bm.curve = new THREE.QuadraticBezierCurve3(start, mid, end);
      const attr = bm.line.geometry.getAttribute("position");
      bm.curve.getPoints(32).forEach((p, k) => attr.setXYZ(k, p.x, p.y, p.z));
      attr.needsUpdate = true;
      bm.line.geometry.computeBoundingSphere();
      const w = f.count / max;
      bm.line.material.opacity = 0.25 + 0.65 * w;
      bm.pulse.scale.setScalar(0.6 + 1.2 * w);
      bm.speed = 0.15 + 0.25 * w;
      bm.label.position.copy(end).setY(1.2);
      setLabel(bm.label, f.cc);
      bm.pulse.position.copy(bm.curve.getPoint(0.5));
    });
  };
  setBeams(flows);
  buildLab(b);

  composer = new EffectComposer(renderer);
  composer.addPass(new RenderPass(scene, camera));
  bloom = new UnrealBloomPass(new THREE.Vector2(256, 256), 0.8, 0, 0.3);
  // UnrealBloomPass already renders its bright pass and mips at half the composer resolution
  composer.addPass(bloom);
  composer.addPass(new OutputPass());

  const resize = () => {
    const w = canvas.clientWidth, h = canvas.clientHeight;
    if (!w || !h) return;
    renderer.setSize(w, h, false);
    composer.setPixelRatio(renderer.getPixelRatio());
    composer.setSize(w, h);
    bloom.strength = 0.8 * Math.min(1, Math.max(0.25, w / 1200)); // 1 px lines are denser on small canvases
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    if (reduced) drawFrame();
  };
  new ResizeObserver(resize).observe(canvas);
  resize();
}

function render(now) {
  const t = reduced ? 0 : now / 1000;
  if (!reduced) {
    const d = ctl.prevT ? Math.min(t - ctl.prevT, 0.1) : 0;
    if (!ctl.drag && now - ctl.last > 4000) ctl.auto += (d / ORBIT_S) * Math.PI * 2;
    ctl.prevT = t;
  }
  const a = ctl.auto + 0.6 + ctl.yaw;
  const dist = Math.hypot(34, 20) * ctl.zoom;
  const el = Math.max(0.12, Math.min(1.35, Math.atan2(20, 34) + ctl.pitch));
  camera.position.set(Math.sin(a) * Math.cos(el) * dist, Math.sin(el) * dist, Math.cos(a) * Math.cos(el) * dist);
  camera.lookAt(0, 0, -2);
  const rate = 0.6 + 1.4 * Math.min(load, 2);           // pulses per second follow real VM load
  const ph = reduced ? 0.5 : (t * rate) % 1;
  beacon.scale.setScalar(1.6 + 0.6 * Math.sin(ph * Math.PI * 2));
  ring.scale.setScalar(1 + ph * 2.5);
  ring.material.opacity = 0.9 * (1 - ph);
  for (const bm of beams) {
    if (!bm.curve || !bm.line.visible) continue;
    bm.pulse.position.copy(bm.curve.getPoint(reduced ? 0.5 : (t * bm.speed + bm.speed) % 1));
  }
  labTick(t);
  if (bloomOn) composer.render(); else renderer.render(scene, camera);
}

function frame(now) {
  if (now - lastRender < 1000 / FPS - 2) return; // ~30 fps cap
  const dt = lastFrame ? now - lastFrame : 0;
  lastFrame = lastRender = now;
  // Adaptive: rolling average of frame time over the last 3 s; above 40 ms, drop bloom for good
  if (bloomOn && dt) {
    samples.push([now, dt]);
    while (samples.length && now - samples[0][0] > SLOW_WINDOW_MS) samples.shift();
    const covered = samples.length && now - samples[0][0] >= SLOW_WINDOW_MS - 100;
    const avg = samples.reduce((a, x) => a + x[1], 0) / samples.length;
    if (covered && avg > SLOW_MS) { bloomOn = false; samples = []; }
  }
  render(now);
}

function syncLoop() {
  if (!renderer || reduced) return;
  if (active()) { lastFrame = 0; samples = []; renderer.setAnimationLoop(frame); }
  else renderer.setAnimationLoop(null);
}

function sync() { syncNetPolling(); syncLoop(); }

async function start() {
  if (!hasWebGL()) { $("holooff").hidden = false; canvas.hidden = true; return; }
  try {
    await build();
  } catch (e) {
    $("holooff").hidden = false; canvas.hidden = true;
    return;
  }
  drawFrame = () => render(0);
  if (reduced) drawFrame();
  sync();
}

document.addEventListener("visibilitychange", sync);
new IntersectionObserver(entries => { onScreen = entries[entries.length - 1].isIntersecting; sync(); }).observe(canvas.closest("section") || canvas);
syncNetPolling();
start();


/* ---------- mouse / touch controls: drag to spin and tilt, wheel or pinch to zoom, double-click to reset ---------- */
function setupControls(el) {
  el.style.touchAction = "none"; el.style.cursor = "grab"; el.style.pointerEvents = "auto";
  const poke = () => { ctl.last = performance.now(); if (reduced && typeof drawFrame === "function") drawFrame(); };
  el.addEventListener("pointerdown", e => {
    ctl.pts.set(e.pointerId, [e.clientX, e.clientY]); el.setPointerCapture(e.pointerId);
    ctl.drag = true; ctl.x = e.clientX; ctl.y = e.clientY; ctl.sx = e.clientX; ctl.sy = e.clientY; el.style.cursor = "grabbing";
    if (ctl.pts.size === 2) { const [p, q] = [...ctl.pts.values()]; ctl.pinch = Math.hypot(p[0] - q[0], p[1] - q[1]); }
    poke();
  });
  el.addEventListener("pointermove", e => {
    if (!ctl.pts.has(e.pointerId)) return;
    ctl.pts.set(e.pointerId, [e.clientX, e.clientY]);
    if (ctl.pts.size === 2) {
      const [p, q] = [...ctl.pts.values()]; const d = Math.hypot(p[0] - q[0], p[1] - q[1]);
      if (ctl.pinch) ctl.zoom = Math.max(0.3, Math.min(1.8, ctl.zoom * ctl.pinch / d));
      ctl.pinch = d;
    } else {
      ctl.yaw -= (e.clientX - ctl.x) * 0.008;
      ctl.pitch = Math.max(-0.5, Math.min(0.85, ctl.pitch + (e.clientY - ctl.y) * 0.005));
      ctl.x = e.clientX; ctl.y = e.clientY;
    }
    poke();
  });
  const up = e => { const tap = e.type === "pointerup" && ctl.pts.size === 1 && Math.hypot(e.clientX - ctl.sx, e.clientY - ctl.sy) < 6; ctl.pts.delete(e.pointerId); ctl.pinch = 0; if (!ctl.pts.size) { ctl.drag = false; el.style.cursor = "grab"; } if (tap) onPick(e); };
  el.addEventListener("pointerup", up); el.addEventListener("pointercancel", up);
  el.addEventListener("wheel", e => { e.preventDefault(); ctl.zoom = Math.max(0.3, Math.min(1.8, ctl.zoom * Math.exp(e.deltaY * 0.001))); poke(); }, { passive: false });
  el.addEventListener("dblclick", () => { ctl.yaw = 0; ctl.pitch = 0; ctl.zoom = 1; poke(); });
}


/* ---------- lab hologram: floating nodes with live rings, click or tap for info cards ---------- */
const labNodes = [], labPick = [];
let labData = null, labCard = null;

function textSprite(w = 320, h = 80) {
  const c = document.createElement("canvas"); c.width = w; c.height = h;
  const tex = new THREE.CanvasTexture(c);
  const s = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex, transparent: true, depthWrite: false }));
  s.scale.set((w / h) * 1.1, 1.1, 1); s.userData.c = c; s.userData.tex = tex;
  return s;
}
function drawText(s, top, bottom, color) {
  const c = s.userData.c, g = c.getContext("2d");
  g.clearRect(0, 0, c.width, c.height);
  g.textAlign = "center"; g.fillStyle = color; g.shadowColor = color; g.shadowBlur = 12;
  g.font = "600 30px ui-monospace, Consolas, monospace"; g.fillText(top, c.width / 2, 34);
  g.font = "22px ui-monospace, Consolas, monospace"; g.globalAlpha = 0.85; g.fillText(bottom, c.width / 2, 68); g.globalAlpha = 1;
  s.userData.tex.needsUpdate = true;
}
function arc(mesh, frac, r0, r1) {
  const f = Math.max(0.002, Math.min(1, frac || 0));
  mesh.geometry.dispose();
  mesh.geometry = new THREE.RingGeometry(r0, r1, 64, 1, Math.PI / 2 - f * Math.PI * 2, f * Math.PI * 2);
}
function buildLab(b) {
  const spots = { pve1: [-5, 7, 1], pve2: [5, 7, 1], jarvis: [0, 11, -1] };
  for (const [name, [dx, y, dz]] of Object.entries(spots)) {
    const g = new THREE.Group(); g.position.set(b.x + dx, y, b.z + dz);
    const core = new THREE.LineSegments(new THREE.WireframeGeometry(new THREE.IcosahedronGeometry(name === "jarvis" ? 1.3 : 1, 1)),
      new THREE.LineBasicMaterial({ color: CYAN, transparent: true, opacity: 0.85 }));
    const glow = new THREE.Sprite(new THREE.SpriteMaterial({ map: glowTexture("95,227,255"), blending: THREE.AdditiveBlending, depthWrite: false }));
    glow.scale.setScalar(3);
    const face = new THREE.Group();
    const mk = (col, op) => new THREE.Mesh(new THREE.RingGeometry(1, 1.1, 8),
      new THREE.MeshBasicMaterial({ color: col, transparent: true, opacity: op, side: THREE.DoubleSide, depthWrite: false }));
    const cpuBg = mk(AMBER, 0.12), cpu = mk(AMBER, 0.95), ramBg = mk(CYAN, 0.12), ram = mk(CYAN, 0.95);
    arc(cpuBg, 1, 1.7, 1.85); arc(ramBg, 1, 2.0, 2.12); arc(cpu, 0, 1.7, 1.85); arc(ram, 0, 2.0, 2.12);
    face.add(cpuBg, cpu, ramBg, ram);
    const label = textSprite(); label.position.set(0, -2.9, 0); drawText(label, name.toUpperCase(), "linking...", "#5fe3ff");
    const hit = new THREE.Mesh(new THREE.SphereGeometry(2.3, 12, 8), new THREE.MeshBasicMaterial({ visible: false }));
    hit.userData.node = name;
    g.add(core, glow, face, label, hit);
    const tether = new THREE.Line(new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(b.x, 0.4, b.z), g.position.clone()]),
      new THREE.LineBasicMaterial({ color: CYAN, transparent: true, opacity: 0.25 }));
    scene.add(g, tether);
    labNodes.push({ name, g, core, face, cpu, ram, label, glow, tether, baseY: y });
    labPick.push(hit);
  }
  const home = new THREE.Mesh(new THREE.SphereGeometry(1.8, 12, 8), new THREE.MeshBasicMaterial({ visible: false }));
  home.position.set(b.x, 0.6, b.z); home.userData.node = "home"; scene.add(home); labPick.push(home);
  pollLab(); setInterval(() => { if (active()) pollLab(); }, 5000);
}
async function pollLab() {
  try { const r = await fetch("/api/lab", { cache: "no-store" }); if (!r.ok) throw 0; labData = await r.json(); } catch { labData = null; }
  for (const n of labNodes) {
    const d = !labData ? null : n.name === "jarvis" ? labData.vm : labData.nodes.find(x => x.name === n.name);
    const on = !!(d && d.online), col = on ? "#5fe3ff" : "#ff5f5f";
    n.core.material.color.set(on ? CYAN : 0xff5f5f); n.tether.material.color.set(on ? CYAN : 0xff5f5f);
    n.glow.material.color.set(on ? 0xffffff : 0xff5f5f);
    if (n.name === "jarvis" && d) {
      arc(n.cpu, (d.cpu || 0) / 100, 1.7, 1.85); arc(n.ram, (d.mem || 0) / 100, 2.0, 2.12);
      drawText(n.label, "JARVIS", `CPU ${d.cpu ?? "--"}%  RAM ${d.mem}%`, col);
    } else {
      if (d && d.cpu != null) {
        arc(n.cpu, d.cpu / 100, 1.7, 1.85); arc(n.ram, (d.mem || 0) / 100, 2.0, 2.12);
        n.cpu.material.opacity = n.ram.material.opacity = 0.95;
        drawText(n.label, n.name.toUpperCase(), `CPU ${d.cpu}%  RAM ${d.mem}%`, col);
      } else {
        arc(n.cpu, on ? 1 : 0, 1.7, 1.85); arc(n.ram, on ? 1 : 0, 2.0, 2.12);
        n.cpu.material.opacity = n.ram.material.opacity = on ? 0.35 : 0.95;
        drawText(n.label, n.name.toUpperCase(), d ? (on ? `ONLINE  ${d.ms} ms` : "OFFLINE") : "NO SIGNAL", col);
      }
    }
  }
  if (labCard && labCard.dataset.node) showCard(labCard.dataset.node, true);
  if (reduced) drawFrame();
}
function labTick(t) {
  for (const n of labNodes) {
    n.face.quaternion.copy(camera.quaternion);
    n.core.rotation.y = t * 0.4; n.core.rotation.x = t * 0.15;
    n.g.position.y = n.baseY + Math.sin(t * 1.2 + n.baseY) * 0.25;
  }
}
function onPick(e) {
  if (!camera) return;
  const r = canvas.getBoundingClientRect();
  const v = new THREE.Vector2(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1);
  const ray = new THREE.Raycaster(); ray.setFromCamera(v, camera);
  const hit = ray.intersectObjects(labPick, false)[0];
  if (hit) showCard(hit.object.userData.node); else hideCard();
}
function fmtUp(s) { if (s == null) return "--"; const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60); return `${d}d ${h}h ${m}m`; }
function hideCard() { if (labCard) { labCard.remove(); labCard = null; } }
async function showCard(node, refresh) {
  const d = labData || {};
  let title, list;
  if (node === "jarvis") {
    const v = d.vm || {};
    title = "JARVIS // AI CORE VM";
    list = [["Status", v.online ? "ONLINE" : "UNKNOWN"], ["IP", v.ip], ["CPU", `${v.cpu ?? "--"}% of ${v.cpus} cores`],
      ["RAM", `${v.mem}% of ${v.mem_total_gb} GB`], ["Disk", `${v.disk}%`], ["Load", v.load], ["Uptime", fmtUp(v.uptime_s)]];
  } else if (node === "home") {
    const w = await fetch("/api/weather", { cache: "no-store" }).then(r => r.json()).catch(() => ({}));
    title = "HOME BASE // " + String(w.city || "HOME").toUpperCase();
    list = [["Weather", w.ok ? `${Math.round(w.temp_f)}°F  ${w.label}` : "unavailable"], ["Feels like", w.ok ? `${Math.round(w.feels_f)}°F` : "--"],
      ["Humidity", w.humidity != null ? `${w.humidity}%` : "--"], ...Object.entries(d.services || {}).map(([k, s]) => [k, String(s).toUpperCase()])];
  } else {
    const n = (d.nodes || []).find(x => x.name === node) || {};
    title = `${node.toUpperCase()} // PROXMOX NODE`;
    list = [["Status", n.online ? "ONLINE" : "OFFLINE"], ["IP", n.ip], ["Latency", n.ms != null ? `${n.ms} ms` : "--"], ["Cluster", "homelab"],
      ["CPU", n.cpu != null ? `${n.cpu}% of ${n.cpus} cores` : "--"], ["RAM", n.mem != null ? `${n.mem}% of ${n.mem_total_gb} GB` : "--"],
      ["Disk", n.disk != null ? `${n.disk}%` : "--"], ["Uptime", fmtUp(n.uptime_s)],
      ...(n.vms || []).map(v => [`VM ${v.id} ${v.name}`, String(v.status).toUpperCase()])];
  }
  const fresh = !labCard;
  if (fresh) {
    labCard = document.createElement("div");
    Object.assign(labCard.style, { position: "absolute", top: "16px", right: "16px", width: "280px", padding: "14px 16px", zIndex: 5,
      background: "rgba(0,12,22,.86)", border: "1px solid rgba(95,227,255,.55)", boxShadow: "0 0 28px rgba(95,227,255,.28), inset 0 0 18px rgba(95,227,255,.08)",
      color: "#cfefff", font: "13px/1.6 ui-monospace, Consolas, monospace", letterSpacing: ".04em", backdropFilter: "blur(4px)",
      transition: "opacity .25s ease, transform .25s ease", opacity: 0, transform: "translateX(24px)" });
    const host = canvas.parentElement;
    if (getComputedStyle(host).position === "static") host.style.position = "relative";
    host.appendChild(labCard);
    requestAnimationFrame(() => { if (labCard) { labCard.style.opacity = 1; labCard.style.transform = "none"; } });
  }
  if (!fresh && refresh && labCard.dataset.node !== node) return;
  labCard.dataset.node = node;
  const head = document.createElement("div");
  Object.assign(head.style, { display: "flex", justifyContent: "space-between", color: "#5fe3ff", fontWeight: 600, marginBottom: "8px", borderBottom: "1px solid rgba(95,227,255,.3)", paddingBottom: "6px" });
  const t = document.createElement("span"); t.textContent = title;
  const x = document.createElement("span"); x.textContent = "×"; x.style.cursor = "pointer"; x.onclick = hideCard;
  head.append(t, x);
  const rowsEl = list.map(([k, val]) => {
    const row = document.createElement("div"); row.style.display = "flex"; row.style.justifyContent = "space-between";
    const kk = document.createElement("span"); kk.textContent = k; kk.style.color = "rgba(207,239,255,.6)";
    const vv = document.createElement("span"); vv.textContent = val ?? "--";
    if (/ONLINE|ACTIVE|RUNNING/.test(String(val))) vv.style.color = "#7dffb0"; else if (/OFFLINE|FAILED|INACTIVE|STOPPED/.test(String(val))) vv.style.color = "#ff5f5f";
    row.append(kk, vv); return row;
  });
  labCard.replaceChildren(head, ...rowsEl);
}

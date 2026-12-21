"use strict";

// ============================================================================
// HERRAMIENTAS AUDIÓFILAS DE LA VISTA REPRODUCIENDO (fase 2 del plan)
//  - Forma de onda precalculada como barra de posición (audio/waveform.py).
//  - Medidores en vivo: pico/RMS por canal, LUFS M/S/I y true peak máximo
//    (player/meters.py). Solo corren con su pestaña a la vista.
//  - ABX a ciegas con nivel igualado (player/abx.py).
//  - DR y sonoridad medidos (library/health.py) en la ficha técnica.
//
// Estética: lenguaje de Tanatos (P3R + Laterano): paralelogramos sesgados,
// cifras condensadas enormes en cursiva, franjas diagonales y el rombo/halo.
// Usa de app.js: $, escapeHtml, toast, CURRENT_TRACK, NP_TAB, NP_TABS,
// NP_DURATION, selectNpTab, switchView.
// ============================================================================

const fmtDb = (v, d = 1) => (v == null || v <= -89.9 ? "−∞"
  : (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(d).replace(".", ","));

// ============ FORMA DE ONDA ============
// Escala ABSOLUTA (la del archivo): un máster aplastado se ve como un bloque y
// uno dinámico respira. Se dibuja con raíz cuadrada para que lo bajo se vea.
const WAVE = { data: null, path: null, pct: 0, raf: 0 };
const WAVE_SKEW = Math.tan((12 * Math.PI) / 180);   // inclinación de las barras (P3R)

function wireWaveform() {
  window.hub.on("player:track", async (p) => {
    const path = p.track && p.track.path;
    WAVE.data = null;
    WAVE.path = path;
    WAVE.pct = 0;
    $("#np-wave").classList.add("no-wave");
    if (!path) return;
    const res = await window.pywebview.api.get_waveform(path);
    if (WAVE.path !== path || !res.ok) return;       // ya suena otra, o no se pudo
    WAVE.data = res;
    $("#np-wave").classList.remove("no-wave");
    paintWave();
  });
  window.hub.on("player:position", (p) => {
    if (typeof p.position === "number" && NP_DURATION) {
      WAVE.pct = Math.min(1, p.position / NP_DURATION);
      paintWave();
    }
  });
  $("#np-seek").addEventListener("input", (e) => {
    WAVE.pct = e.target.value / 100;
    paintWave();
  });
  new ResizeObserver(() => paintWave()).observe($("#np-wave"));
}

function paintWave() {
  if (!WAVE.data || WAVE.raf) return;
  // Un dibujo por fotograma como mucho (arrastrar el range dispara muchos input).
  WAVE.raf = requestAnimationFrame(() => {
    WAVE.raf = 0;
    drawWave();
  });
}

function drawWave() {
  drawWaveOn($("#np-wave-cv"), WAVE.data, WAVE.pct);
}

// Dibuja la forma de onda en cualquier lienzo: la barra de Reproduciendo y la de
// la sesión de escucha (escucha.js). Los colores salen del propio lienzo.
function drawWaveOn(cv, data, pct) {
  const box = cv.parentElement;
  const w = box.clientWidth, h = box.clientHeight;
  if (!w || !h || !data) return;
  const dpr = Math.min(2, devicePixelRatio || 1);
  if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) {
    cv.width = Math.round(w * dpr);
    cv.height = Math.round(h * dpr);
  }
  const ctx = cv.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  const cs = getComputedStyle(cv);
  const accent = cs.getPropertyValue("--voltage-cyan").trim() || "#00e5ff";
  const dim = cs.getPropertyValue("--voltage-50").trim() || "#2f6bff";
  const deep = cs.getPropertyValue("--voltage-70").trim() || "#0043ce";

  const step = 5, bw = 3, mid = h / 2, amp = mid - 2;
  const n = Math.max(1, Math.floor(w / step));
  const { peak, rms } = data;
  const per = peak.length / n;
  const head = pct * w;

  for (let i = 0; i < n; i++) {
    const a = Math.floor(i * per), b = Math.max(a + 1, Math.floor((i + 1) * per));
    let pk = 0, rm = 0;
    for (let j = a; j < b; j++) { if (peak[j] > pk) pk = peak[j]; if (rms[j] > rm) rm = rms[j]; }
    const x = i * step + 1;
    const ap = Math.max(1, Math.sqrt(pk / 255) * amp);
    const ar = Math.max(0.5, Math.sqrt(rm / 255) * amp);
    const played = x + bw <= head;
    // Barra del pico: paralelogramo sesgado, simétrico respecto al centro.
    bar(ctx, x, mid, bw, ap, played ? accent : dim, played ? 0.95 : 0.32);
    // Núcleo RMS (lo que «pesa»): más claro.
    bar(ctx, x, mid, bw, ar, played ? "#ffffff" : deep, played ? 0.85 : 0.55);
  }

  // Cabezal: franja blanca diagonal con brillo del acento y el rombo de Laterano.
  ctx.save();
  ctx.shadowColor = accent;
  ctx.shadowBlur = 10;
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.moveTo(head + h * WAVE_SKEW * 0.5, 0);
  ctx.lineTo(head - h * WAVE_SKEW * 0.5, h);
  ctx.stroke();
  ctx.fillStyle = "#ffffff";
  const dx = head + h * WAVE_SKEW * 0.5;
  ctx.beginPath();
  ctx.moveTo(dx, -1); ctx.lineTo(dx + 4, 4); ctx.lineTo(dx, 9); ctx.lineTo(dx - 4, 4);
  ctx.closePath();
  ctx.fill();
  ctx.restore();
}

function bar(ctx, x, mid, bw, a, color, alpha) {
  const k = a * WAVE_SKEW;
  ctx.globalAlpha = alpha;
  ctx.fillStyle = color;
  ctx.beginPath();
  ctx.moveTo(x + k, mid - a);
  ctx.lineTo(x + bw + k, mid - a);
  ctx.lineTo(x + bw - k, mid + a);
  ctx.lineTo(x - k, mid + a);
  ctx.closePath();
  ctx.fill();
  ctx.globalAlpha = 1;
}

// ============ MEDIDORES ============
// Escala POR TRAMOS, como los medidores de estudio: la zona útil (−20 a 0 dBFS)
// ocupa casi dos tercios. En lineal de −60 a 0, las marcas −10/−6/−3/0 se
// amontonaban en el último cuarto. Retención de pico 1,5 s y caída suave.
const METERS = { on: false, hold: [-90, -90], holdAt: [0, 0] };
const MT_SCALE = [[-60, 0], [-40, 12], [-20, 36], [-10, 60], [-6, 74], [-3, 86], [0, 100]];
function mtPct(db) {
  if (db <= MT_SCALE[0][0]) return 0;
  for (let i = 1; i < MT_SCALE.length; i++) {
    const [d1, p1] = MT_SCALE[i], [d0, p0] = MT_SCALE[i - 1];
    if (db <= d1) return p0 + ((db - d0) / (d1 - d0)) * (p1 - p0);
  }
  return 100;
}

function wireMeters() {
  NP_TABS["meters-panel"] = () => setMeters(true);
  window.hub.on("player:meter", renderMeters);
  $("#mt-reset").addEventListener("click", async () => {
    await window.pywebview.api.player_meters_reset();
    METERS.hold = [-90, -90];
    $("#mt-clip").hidden = true;
    $("#mt-tp").textContent = "—";
  });
  // Marcas de la escala colocadas con la misma función que las barras.
  document.querySelectorAll(".mt-scale span").forEach((s) => {
    s.style.left = mtPct(parseFloat(s.textContent.replace("−", "-"))) + "%";
  });
}

async function setMeters(on) {
  if (METERS.on === on) return;
  METERS.on = on;
  await window.pywebview.api.player_meters(on);
  if (!on) {
    ["l", "r"].forEach((c) => {
      $(`#mt-rms-${c}`).style.transform = "scaleX(0)";
      $(`#mt-pk-${c}`).style.left = "0%";
    });
  }
}

function renderMeters(m) {
  if (!METERS.on) return;
  const now = performance.now();
  ["l", "r"].forEach((c, i) => {
    const pk = m.peak[i], rms = m.rms[i];
    $(`#mt-rms-${c}`).style.transform = `scaleX(${mtPct(rms) / 100})`;
    $(`#mt-pk-${c}`).style.left = mtPct(pk) + "%";
    if (pk >= METERS.hold[i] || now - METERS.holdAt[i] > 1500) {
      METERS.hold[i] = pk >= METERS.hold[i] ? pk : Math.max(pk, METERS.hold[i] - 1.5);
      if (pk >= METERS.hold[i]) METERS.holdAt[i] = now;
    }
    $(`#mt-hold-${c}`).style.left = mtPct(METERS.hold[i]) + "%";
    $(`#mt-val-${c}`).textContent = fmtDb(pk);
    $(`#mt-pk-${c}`).parentElement.classList.toggle("hot", pk > -0.5);
  });
  $("#mt-m").textContent = m.m == null ? "—" : fmtDb(m.m);
  $("#mt-s").textContent = m.s == null ? "—" : fmtDb(m.s);
  $("#mt-i").textContent = m.i == null ? "—" : fmtDb(m.i);
  $("#mt-tp").textContent = fmtDb(m.tp_max);
  $("#mt-clip").hidden = !m.clip;
  $("#mt-note").textContent =
    `Se mide de acuerdo al volumen real de los canales L&R (ganancia aplicada: ${fmtDb(m.gain_db)} dB). ` +
    "Recuerda: se recomienda mantener el dBTP máx. en negativo.";
}

// ============ ABX ============
const ABX = { file: null, state: null, result: null, busy: false };

function wireAbx() {
  NP_TABS["abx-panel"] = () => renderAbx();
  const panel = $("#abx-panel");
  panel.addEventListener("change", (e) => {
    if (e.target.name === "abx-mode") $("#abx-file-row").hidden = e.target.value !== "files";
  });
  $("#abx-pick").addEventListener("click", async () => {
    const f = await window.pywebview.api.abx_choose_file();
    if (!f) return;
    ABX.file = f;
    $("#abx-file").textContent = f.split(/[\\/]/).pop();
  });
  $("#abx-go").addEventListener("click", () => {
    const mode = panel.querySelector("input[name=abx-mode]:checked").value;
    if (mode === "files" && !ABX.file) return toast("Elige el archivo B primero.", true);
    startAbx(() => window.pywebview.api.abx_start(mode, ABX.file, +$("#abx-trials").value));
  });
  panel.addEventListener("click", async (e) => {
    const sel = e.target.closest("[data-abx-sel]");
    if (sel) {
      const res = await window.pywebview.api.abx_select(sel.dataset.abxSel);
      if (res.ok) { ABX.state = res; renderAbx(); }
      return;
    }
    const ans = e.target.closest("[data-abx-ans]");
    if (ans && !ABX.busy) {
      ABX.busy = true;
      const res = await window.pywebview.api.abx_answer(ans.dataset.abxAns);
      ABX.busy = false;
      if (!res.ok) return toast(res.error, true);
      if (res.done) { ABX.result = res; ABX.state = null; } else ABX.state = res;
      return renderAbx();
    }
    if (e.target.closest("[data-abx-cancel]")) {
      await window.pywebview.api.abx_cancel();
      ABX.state = null;
      return renderAbx();
    }
    if (e.target.closest("[data-abx-again]")) {
      ABX.result = null;
      return renderAbx();
    }
  });
}

// Desde Salud › Versiones: compara dos archivos de la biblioteca.
async function startAbxVersions(trackA, trackB) {
  switchView("reproduciendo");
  await selectNpTab("abx-panel");
  startAbx(() => window.pywebview.api.abx_versions(trackA, trackB, 10));
}

async function startAbx(call) {
  ABX.result = null;
  $("#abx-setup").hidden = true;
  const run = $("#abx-run");
  run.hidden = false;
  run.innerHTML = `<div class="abx-prep"><span class="abx-kick">ABX</span>
    <b>Preparando</b><small>Midiendo la sonoridad de los dos lados y alineándolos…</small></div>`;
  const res = await call();
  if (!res.ok) {
    toast(res.error, true);
    ABX.state = null;
    return renderAbx();
  }
  ABX.state = res;
  renderAbx();
}

function renderAbx() {
  const setup = $("#abx-setup"), run = $("#abx-run");
  if (!ABX.state && !ABX.result) {
    setup.hidden = false;
    run.hidden = true;
    $("#abx-file-row").hidden =
      $("#abx-panel").querySelector("input[name=abx-mode]:checked").value !== "files";
    return;
  }
  setup.hidden = true;
  run.hidden = false;
  run.innerHTML = ABX.result ? abxResultHTML(ABX.result) : abxRunHTML(ABX.state);
}

function abxInfoLine(info) {
  if (!info) return "";
  const parts = [`Nivel igualado · A ${fmtDb(info.gain_a_db)} dB · B ${fmtDb(info.gain_b_db)} dB`];
  if (info.offset_ms != null) {
    parts.push(info.aligned ? `B alineado ${info.offset_ms} ms` : "sin desfase que corregir");
  }
  let warn = "";
  if (info.same_recording === false) {
    warn = `<div class="abx-warn">No parecen la misma grabación (coincidencia ${String(info.match).replace(".", ",")}):
      al cambiar, la música no estará en el mismo punto.</div>`;
  }
  return `<div class="abx-meta">${parts.join(" · ")}</div>${warn}`;
}

function abxRunHTML(st) {
  const pad = (k, sub) => `<button class="abx-pad${st.playing === k ? " on" : ""}${k === "X" ? " x" : ""}"
      data-abx-sel="${k}" aria-pressed="${st.playing === k}"><b>${k}</b><small>${sub}</small></button>`;
  const what = st.mode === "dsp" ? ["Sin DSP", "Con DSP"] : ["Pista actual", "Archivo B"];
  return `<div class="abx-hud">
      <span class="abx-kick">ABX · Ensayo</span>
      <span class="abx-count"><b>${String(st.trial).padStart(2, "0")}</b><i>/</i>${String(st.trials).padStart(2, "0")}</span>
    </div>
    <div class="abx-pads">${pad("A", what[0])}${pad("B", what[1])}${pad("X", "¿A o B?")}</div>
    <div class="abx-ask"><span>X es…</span>
      <button class="abx-ans" data-abx-ans="A">A</button><button class="abx-ans" data-abx-ans="B">B</button></div>
    ${abxInfoLine(st.info)}
    <div class="abx-foot"><button class="secondary" data-abx-cancel>Cancelar prueba</button></div>`;
}

function abxResultHTML(r) {
  const sig = r.p_value < 0.05;
  const rows = r.answers.map((a, i) => `<tr class="${a.ok ? "ok" : "ko"}"><td>${String(i + 1).padStart(2, "0")}</td>
      <td>X era <b>${a.x}</b></td><td>dijiste <b>${a.guess}</b></td>
      <td><i class="ph-bold ${a.ok ? "ph-check" : "ph-x"}"></i></td></tr>`).join("");
  return `<div class="abx-result ${sig ? "sig" : "nosig"}">
      <span class="abx-band">RESULTADO</span>
      <div class="abx-score"><b>${r.correct}</b><i>/</i>${r.total}</div>
      <div class="abx-p">p = ${String(r.p_value).replace(".", ",")}</div>
      <p class="abx-verdict">${escapeHtml(r.verdict)}</p>
    </div>
    ${abxInfoLine(r.info)}
    <table class="abx-table">${rows}</table>
    <div class="abx-foot"><button class="primary" data-abx-again><i class="ph-bold ph-arrows-clockwise"></i>Otra prueba</button></div>`;
}

// ============ DR EN LA FICHA TÉCNICA ============
function wireTrackHealth() {
  window.hub.on("player:track", async (p) => {
    const t = p.track;
    if (!t || t.id == null) return;
    const h = await window.pywebview.api.track_health(t.id);
    if (!h || CURRENT_TRACK !== t) return;
    const extra = [];
    if (h.dr != null) extra.push("DR " + Math.round(h.dr));
    if (h.lufs != null) extra.push(fmtDb(h.lufs) + " LUFS");
    if (h.lossy_suspect) extra.push("¿falso lossless?");
    if (extra.length) $("#np-specs").textContent += " · " + extra.join(" · ");
  });
}

// ============ ENGANCHES CON app.js ============
// app.js avisa al cambiar de pestaña o de vista: los medidores solo deben
// correr (y costar CPU) mientras se ven.
function onNpTabLeave(prev) {
  if (prev === "meters-panel") setMeters(false);
}

function onViewChange(name) {
  if (name !== "reproduciendo") setMeters(false);
  else if (NP_TAB === "meters-panel") setMeters(true);
}

window.addEventListener("pywebviewready", () => {
  wireWaveform();
  wireMeters();
  wireAbx();
  wireTrackHealth();
});

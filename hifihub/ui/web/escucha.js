"use strict";

// ============================================================================
// VOLUMEN, PERFILES Y SESIÓN DE ESCUCHA (fase 3 del plan audiófilo)
// - Ajustes: tope y subida gradual del volumen, volumen en el DAC, sonoridad
//   ISO 226, sobremuestreo, DSD y perfiles por dispositivo.
// - Deslizadores de volumen: tope visible y bloqueo con el volumen en el DAC.
// - Perfiles: al cambiar de salida se refrescan los paneles de DSP.
// - Sesión de escucha: un álbum o una playlist a pantalla completa, con su
//   letra, sus créditos, un reproductor propio y la interfaz en reposo.
// - Fase 4: radio sónica y viaje de A a B (menú de cada pista), AutoEq por
//   curva (pestaña Auriculares), escuchar antes de descargar y Discord.
//
// Usa de app.js: $, toast, escapeHtml, fmtDur, coverUri, paintRange,
// syncVolumeUi, initEq, initHeadphones, initConvolution, CURRENT_TRACK,
// PLAYING, HAS_TRACK, LAST_POS, NP_DURATION, NP_TAB; de herramientas.js:
// drawWaveOn, setMeters, METERS.
// ============================================================================

// ============ AJUSTES ============

// Lo llama init() de app.js con la configuración ya leída.
function escuchaInit(cfg) {
  $("#cfg-volmax").value = cfg.volume_max ?? 100;
  $("#cfg-volramp").checked = !!cfg.volume_ramp;
  $("#cfg-dacvol").checked = !!cfg.dac_volume;
  $("#cfg-loudness").checked = !!cfg.loudness_comp;
  $("#cfg-loudref").value = String(Math.round(cfg.loudness_ref ?? 80));
  $("#cfg-upsample").value = String(cfg.upsample_rate || 0);
  $("#cfg-dsd").value = String(cfg.dsd_pcm_rate ?? 88200);
  $("#cfg-devprofiles").checked = !!cfg.device_profiles;
  $("#cfg-discord").checked = !!cfg.discord_presence;
  $("#cfg-discord-id").value = cfg.discord_client_id || "";
  paintVolMax();
  applyVolumeState({ max: cfg.volume_max ?? 100, dac: !!cfg.dac_volume });
  renderProfiles();
}

// Lo suma saveConfig() de app.js a lo que guarda el botón «Guardar».
function escuchaConfig() {
  return {
    volume_max: +$("#cfg-volmax").value,
    volume_ramp: $("#cfg-volramp").checked,
    dac_volume: $("#cfg-dacvol").checked,
    loudness_comp: $("#cfg-loudness").checked,
    loudness_ref: +$("#cfg-loudref").value,
    upsample_rate: +$("#cfg-upsample").value,
    dsd_pcm_rate: +$("#cfg-dsd").value,
    device_profiles: $("#cfg-devprofiles").checked,
    discord_presence: $("#cfg-discord").checked,
    discord_client_id: $("#cfg-discord-id").value.trim(),
  };
}

function paintVolMax() {
  const el = $("#cfg-volmax");
  $("#cfg-volmax-val").textContent = el.value + " %";
  paintRange(el);
}

// Qué dispositivos tienen perfil (solo con los perfiles activos).
async function renderProfiles() {
  const box = $("#devprof-list");
  if (!$("#cfg-devprofiles").checked) { box.hidden = true; return; }
  const res = await window.pywebview.api.device_profiles_list();
  if (!res.profiles.length) { box.hidden = true; return; }
  box.hidden = false;
  box.innerHTML = res.profiles.map((p) => `<div class="dp-row${p.name === res.current ? " cur" : ""}">
      <i class="ph-bold ${p.name === res.current ? "ph-speaker-high" : "ph-speaker-simple-none"}"></i>
      <span class="dp-n">${escapeHtml(p.description)}<small>${escapeHtml([
        p.eq ? "EQ" : "", p.headphone ? "AutoEq: " + p.headphone : "",
        p.volume_max < 100 ? `tope ${Math.round(p.volume_max)} %` : "", p.exclusive ? "exclusivo" : "",
      ].filter(Boolean).join(" · ") || "sin ajustes")}</small></span>
      ${p.name === res.current ? '<span class="dp-cur">EN USO</span>' :
        `<button class="secondary dp-del" data-dp="${escapeHtml(p.name)}" title="Olvidar este perfil">Olvidar</button>`}
    </div>`).join("");
}

// ============ VOLUMEN: TOPE Y DAC ============
const VOL_STATE = { max: 100, dac: false };

function applyVolumeState(st) {
  if (st.max != null) VOL_STATE.max = st.max;
  if (st.dac != null) VOL_STATE.dac = !!st.dac;
  const capped = !VOL_STATE.dac && VOL_STATE.max < 100;
  for (const sl of [$("#np-volume"), $("#mini-volume"), $("#ss-volume")].filter(Boolean)) {
    sl.disabled = VOL_STATE.dac;
    sl.classList.toggle("vol-capped", capped);
    sl.style.setProperty("--cap", VOL_STATE.max + "%");
    sl.title = VOL_STATE.dac ? "Volumen en el DAC: fijo al 100 %"
      : capped ? `Volumen (tope ${Math.round(VOL_STATE.max)} %)` : "Volumen";
  }
  $("#np-volume").closest(".np-row").classList.toggle("vol-dac", VOL_STATE.dac);
  if (typeof st.volume === "number") syncVolumeUi(st.volume);
  if (VOL_STATE.dac) $("#np-vol-val").textContent = "DAC";
}

// ============ SESIÓN DE ESCUCHA ============
// Pantalla completa para escuchar un álbum o una playlist de principio a fin:
// - izquierda: la colección (portada de lo que suena con el halo, DR, LUFS…);
// - centro: lo que suena y su letra sincronizada (o sus créditos si no tiene);
// - derecha: las pistas y los créditos del álbum de lo que suena;
// - abajo: un reproductor propio (la barra global se oculta).
// Mientras dura, el resto de la interfaz deja de pintarse (body.in-session), el
// tocadiscos y los medidores se paran y el backend da prioridad de CPU al audio.
const SESSION = {
  kind: null, ref: null, data: null, tab: "tracks", fetching: false,
  cred: {}, credAlbum: undefined,            // créditos por álbum (sin red)
  lyr: null, lyrPath: null, lyrIdx: -1,      // letra de lo que suena
  wave: null, wavePath: null,                // forma de onda de lo que suena
  pos: 0, stamp: 0, dur: 0, playing: false,  // posición interpolada entre avisos
  sp: null, tick: 0, stats: 0, meters: false,
};
const KIND_LABEL = { album: "Álbum", playlist: "Playlist", smart: "Playlist inteligente" };
const sessionOpen = () => !$("#session").hidden;
const inSession = (t) => !!(t && SESSION.data && SESSION.data.tracks.some((x) => x.id === t.id));
const ssNum = (v, dec = 1) => (v == null ? "—" : (v < 0 ? "−" : "") + Math.abs(v).toFixed(dec).replace(".", ","));

async function openSession(kind, ref) {
  const box = $("#session");
  Object.assign(SESSION, { kind, ref, data: null, tab: "tracks", lyr: null, lyrPath: null,
    lyrIdx: -1, wave: null, wavePath: null, credAlbum: undefined });
  box.hidden = false;
  box.innerHTML = `<div class="ss-load">Preparando la sesión…</div>`;
  document.addEventListener("keydown", sessionKeys, true);
  enterSessionMode();
  const data = await window.pywebview.api.session_data(kind, ref);
  if (SESSION.kind !== kind || SESSION.ref !== ref || !sessionOpen()) return;
  if (!data.ok) { closeSession(); return toast(data.error, true); }
  SESSION.data = data;
  Object.assign(SESSION, { playing: PLAYING, dur: NP_DURATION || 0, pos: LAST_POS || 0,
    stamp: performance.now() });
  renderSession();
  if (HAS_TRACK) window.pywebview.api.signal_path().then(renderSessionQuality);
  onSessionTrack(CURRENT_TRACK);
}

function closeSession() {
  $("#session").hidden = true;
  $("#session").innerHTML = "";
  SESSION.kind = SESSION.data = null;
  document.removeEventListener("keydown", sessionKeys, true);
  leaveSessionMode();
}

function sessionKeys(e) {
  if (e.key === "Escape" && sessionOpen()) {
    e.stopPropagation();
    closeSession();
  }
}

// Lo que la sesión deja de hacer mientras está abierta (y recupera al cerrar).
function enterSessionMode() {
  document.body.classList.add("in-session");
  window.NowStage.setActive(false);
  SESSION.meters = typeof METERS !== "undefined" && METERS.on;
  if (SESSION.meters) setMeters(false);
  window.pywebview.api.session_mode(true);
  clearInterval(SESSION.stats);
  clearInterval(SESSION.tick);
  pollSessionStats();
  SESSION.stats = setInterval(pollSessionStats, 5000);
  // 4 Hz bastan para la letra y la barra; nada de animar a la frecuencia del monitor.
  SESSION.tick = setInterval(sessionTick, 250);
}

function leaveSessionMode() {
  document.body.classList.remove("in-session");
  clearInterval(SESSION.stats);
  clearInterval(SESSION.tick);
  window.pywebview.api.session_mode(false);
  const inPlayer = $("#view-reproduciendo").classList.contains("active");
  window.NowStage.setActive(inPlayer);
  if (SESSION.meters && inPlayer && NP_TAB === "meters-panel") setMeters(true);
}

async function pollSessionStats() {
  const st = await window.pywebview.api.session_stats();
  const el = $("#ss-perf-v");
  if (!el) return;
  el.textContent = st.cpu == null ? "midiendo…"
    : `CPU ${st.cpu.toFixed(1).replace(".", ",")} % · ${st.ram_mb} MB`;
}

// --- Pintado ----------------------------------------------------------------------

function renderSession() {
  const d = SESSION.data;
  if (!d) return;
  $("#session").innerHTML = `
    <div class="ss-band" aria-hidden="true"></div>
    <span class="ss-ghost" aria-hidden="true">SESSION</span>
    <header class="ss-top">
      <div class="ss-kick">Sesión de escucha<i>${KIND_LABEL[d.kind]}</i></div>
      <div class="ss-perf" title="Lo que gasta HiFi Hub ahora (todos sus procesos). Durante la sesión el resto de la interfaz no se pinta y el audio tiene prioridad de CPU.">
        <i class="ph-bold ph-gauge"></i><b id="ss-perf-v">midiendo…</b>
        <small>animaciones en pausa · prioridad de audio</small></div>
      <button class="ss-close" data-ss="close" aria-label="Cerrar la sesión" title="Cerrar (Esc)"><i class="ph-bold ph-x"></i></button>
    </header>
    <div class="ss-grid">
      <aside class="ss-side">
        <div class="ss-cover"><span class="ss-halo" aria-hidden="true"></span><img id="ss-img" alt=""></div>
        <h1 class="ss-title">${escapeHtml(d.title)}</h1>
        <div class="ss-artist">${escapeHtml(d.artist || "")}</div>
        <div class="ss-stats">
          <div><span>DR</span><b>${ssNum(d.dr)}</b></div>
          <div><span>LUFS</span><b>${ssNum(d.lufs)}</b></div>
          <div><span>Duración</span><b>${fmtDur(d.duration)}</b></div>
          <div><span>Pistas</span><b>${d.tracks.length}</b></div>
        </div>
        <div class="ss-fmt">${d.formats.map((f) => `<span>${escapeHtml(f)}</span>`).join("")}
          ${d.lossless ? '<span class="ok">LOSSLESS</span>' : ""}</div>
        ${d.dr == null ? `<p class="ss-note">El DR y la sonoridad salen de Biblioteca › Salud.</p>` : ""}
      </aside>
      <section class="ss-stage" id="ss-stage"></section>
      <section class="ss-col" id="ss-col"></section>
    </div>
    <footer class="ss-player">
      <div class="ss-pctl">
        <button data-ss="prev" title="Anterior" aria-label="Anterior"><i class="ph-bold ph-skip-back"></i></button>
        <button class="ss-pp" data-ss="toggle" title="Reproducir / Pausa (Espacio)" aria-label="Reproducir / Pausa"><i id="ss-pp-i" class="ph-bold ph-play"></i></button>
        <button data-ss="next" title="Siguiente" aria-label="Siguiente"><i class="ph-bold ph-skip-forward"></i></button>
      </div>
      <span class="ss-t" id="ss-cur">0:00</span>
      <div class="ss-wave" id="ss-wave" title="Buscar"><canvas id="ss-wave-cv"></canvas><i id="ss-prog"></i></div>
      <span class="ss-t" id="ss-dur">0:00</span>
      <div class="ss-vol"><i class="ph-bold ph-speaker-high"></i>
        <input id="ss-volume" type="range" min="0" max="100" aria-label="Volumen"></div>
      <span class="ss-q" id="ss-q">—</span>
    </footer>`;
  $("#ss-dur").textContent = fmtDur(SESSION.dur);
  const vol = $("#ss-volume");
  vol.value = $("#np-volume").value;
  paintRange(vol);
  applyVolumeState({});
  renderSessionPlay();
  renderSessionCol();
  renderSessionStage();
}

// Portada, centro y lista al cambiar de pista.
async function onSessionTrack(t) {
  if (!sessionOpen() || !SESSION.data) return;
  const d = SESSION.data;
  const cover = (inSession(t) && t.cover_path) || d.cover;
  if (cover) coverUri(cover).then((u) => { const img = $("#ss-img"); if (img && u) img.src = u; });
  document.querySelectorAll("#ss-col .ss-tr").forEach((b, i) =>
    b.classList.toggle("on", !!t && d.tracks[i].id === t.id));
  SESSION.lyrIdx = -1;
  const mine = inSession(t);
  if (mine && t.duration && !SESSION.dur) {          // hasta que mpv avise de la suya
    SESSION.dur = t.duration;
    $("#ss-dur").textContent = fmtDur(t.duration);
  }
  // Letra y forma de onda de lo que suena (solo si es de la sesión).
  if (mine && t.path !== SESSION.lyrPath) {
    SESSION.lyrPath = t.path;
    SESSION.lyr = null;
    window.pywebview.api.get_lyrics(t.path).then((l) => {
      if (SESSION.lyrPath !== t.path) return;
      SESSION.lyr = l;
      renderSessionStage();
      renderSessionCol();
    });
  }
  if (mine && t.path !== SESSION.wavePath) {
    SESSION.wavePath = t.path;
    SESSION.wave = null;
    window.pywebview.api.get_waveform(t.path).then((w) => {
      if (SESSION.wavePath === t.path && w.ok) { SESSION.wave = w; paintSessionWave(); }
    });
  }
  // Créditos del álbum de lo que suena (o del álbum de la sesión si aún no suena).
  const album = mine ? t.album : d.kind === "album" ? d.ref : null;
  if (album !== SESSION.credAlbum) {
    SESSION.credAlbum = album;
    if (album != null && !SESSION.cred[album]) {
      SESSION.cred[album] = await window.pywebview.api.session_credits(album);
    }
  }
  renderSessionStage();
  renderSessionCol();
}

function hasLyrics() {
  const l = SESSION.lyr;
  return !!(l && l.found && l.lines && l.lines.length);
}

// Centro: lo que suena + su letra; sin letra, sus créditos; sin sonar, el inicio.
function renderSessionStage() {
  const box = $("#ss-stage");
  if (!box) return;
  const d = SESSION.data;
  const t = CURRENT_TRACK;
  if (!inSession(t)) {
    box.innerHTML = `<div class="ss-start">
        <span class="ss-now-k">Listo para escuchar</span>
        <h2 class="ss-now-t">${escapeHtml(d.title)}</h2>
        <p>${d.kind === "album" ? "El disco entero" : "Toda la playlist"}, en su orden y sin aleatorio.
          Mientras dure, la app solo se ocupa de la música.</p>
        <button class="primary" data-ss="start"><i class="ph-bold ph-play"></i>Empezar la sesión</button>
      </div>${d.kind === "album" ? creditsHTML() : ""}`;
    return;
  }
  const idx = d.tracks.findIndex((x) => x.id === t.id);
  const head = `<div class="ss-now">
      <span class="ss-now-k">Ahora suena · ${String(idx + 1).padStart(2, "0")} / ${String(d.tracks.length).padStart(2, "0")}</span>
      <h2 class="ss-now-t">${escapeHtml(t.title || "—")}</h2>
      <div class="ss-now-a">${escapeHtml([t.artist, d.kind !== "album" ? t.album : ""].filter(Boolean).join(" · "))}</div>
    </div>`;
  if (hasLyrics()) {
    const L = SESSION.lyr;
    box.innerHTML = head + `<div class="ss-lyr${L.synced ? " sync" : ""}" id="ss-lyr">
        ${L.lines.map((ln, i) => `<p data-ss="${L.synced ? "lyr" : ""}" data-i="${i}">${escapeHtml(ln.text) || "&nbsp;"}</p>`).join("")}
      </div>`;
    SESSION.lyrIdx = -1;
    sessionTick(true);
  } else {
    box.innerHTML = head + `<p class="ss-note ss-nolyr">Esta pista no tiene letra. Puedes añadirla desde
      Reproduciendo › Letras (importar .lrc).</p>` + creditsHTML();
  }
}

// Derecha: pistas y, si el centro lo ocupa la letra, también los créditos.
function renderSessionCol() {
  const box = $("#ss-col");
  if (!box) return;
  const d = SESSION.data;
  const credTab = hasLyrics() && inSession(CURRENT_TRACK);
  if (!credTab) SESSION.tab = "tracks";
  const curId = CURRENT_TRACK && CURRENT_TRACK.id;
  const tracks = d.tracks.map((t, i) => `<button class="ss-tr${t.id === curId ? " on" : ""}" data-ss="play" data-i="${i}">
      <span class="ss-no">${String(i + 1).padStart(2, "0")}</span>
      <span class="ss-tt">${escapeHtml(t.title || "—")}${t.artist && t.artist !== d.artist ? `<small>${escapeHtml(t.artist)}</small>` : ""}</span>
      <span class="ss-du">${fmtDur(t.duration || 0)}</span></button>`).join("");
  box.innerHTML = `<div class="ss-tabs" role="tablist">
      <button role="tab" data-ss="tab" data-tab="tracks" aria-selected="${SESSION.tab === "tracks"}">Pistas</button>
      ${credTab ? `<button role="tab" data-ss="tab" data-tab="credits" aria-selected="${SESSION.tab === "credits"}">Créditos</button>` : ""}
    </div>
    ${SESSION.tab === "credits" ? creditsHTML() : `<div class="ss-list">${tracks}</div>`}`;
  if (SESSION.tab === "tracks") {
    const on = box.querySelector(".ss-tr.on");
    if (on) on.scrollIntoView({ block: "nearest" });
  }
}

// Créditos del álbum de lo que suena: MusicBrainz (si se pidió) o las etiquetas.
function creditsHTML() {
  const album = SESSION.credAlbum;
  const c = album != null ? SESSION.cred[album] : null;
  if (!c || !c.ok) return "";
  const mb = c.credits && c.credits.ok ? c.credits : null;
  const rel = { ...(c.local.release || {}), ...((mb && mb.release) || {}) };
  const rows = (mb ? mb.credits : c.local.credits) || [];
  const places = (mb && mb.places) || [];
  const info = [
    ["Sello", rel.label], ["Catálogo", rel.catalog],
    ["Publicado", rel.first_date || rel.date || c.date], ["Esta edición", rel.first_date && rel.date !== rel.first_date ? rel.date : ""],
    ["País", rel.country], ["Formato", rel.format], ["Código", rel.barcode],
  ].filter(([, v]) => v);
  const failed = c.credits && !c.credits.ok ? `<p class="ss-note warn">${escapeHtml(c.credits.error)}</p>` : "";
  const source = mb
    ? `<button class="ss-src" data-ss="mb-open" title="Abrir en el navegador">MusicBrainz <i class="ph-bold ph-arrow-square-out"></i></button>`
    : rows.length ? `<span class="ss-src">etiquetas del archivo</span>` : "";
  const fetchBtn = `<button class="secondary" data-ss="fetch"${SESSION.fetching ? " disabled" : ""}>
      <i class="ph-bold ph-magnifying-glass"></i>${SESSION.fetching ? "Consultando…" : mb ? "Volver a consultar" : "Buscar créditos en MusicBrainz"}</button>`;
  const credits = rows.length || places.length ? `<dl class="ss-cred">
      ${rows.map((r) => `<dt>${escapeHtml(r.role)}</dt><dd>${r.names.map(escapeHtml).join(" · ")}</dd>`).join("")}
      ${places.map((p) => `<dt>${escapeHtml(p.role)}</dt><dd>${escapeHtml(p.name)}</dd>`).join("")}
    </dl>` : `<p class="ss-note">Sin créditos todavía. MusicBrainz suele saber quién masterizó, mezcló y grabó
      el disco: se envía solo el artista y el título del álbum, y el resultado se guarda.</p>`;
  return `<section class="ss-card">
      <h3>Créditos <small>${escapeHtml(album || "")}</small>${source}</h3>
      ${credits}${failed}
      ${info.length ? `<dl class="ss-info">${info.map(([k, v]) => `<dt>${k}</dt><dd>${escapeHtml(String(v))}</dd>`).join("")}</dl>` : ""}
      <div class="ss-actions">${fetchBtn}</div>
    </section>`;
}

function renderSessionPlay() {
  const i = $("#ss-pp-i");
  if (i) i.className = "ph-bold " + (SESSION.playing ? "ph-pause" : "ph-play");
}

function renderSessionQuality(sp) {
  SESSION.sp = sp;
  const el = $("#ss-q");
  if (!el || !sp) return;
  el.textContent = sp.bit_perfect ? "BIT-PERFECT" : (sp.quality || "").toUpperCase();
  el.classList.toggle("ok", !!sp.bit_perfect);
  el.title = sp.bit_perfect ? "La señal llega intacta al DAC."
    : "Para bit-perfect falta: " + (sp.blockers || []).join(" · ");
}

// Posición interpolada entre los avisos (llegan a 1 Hz): letra, tiempo y barra.
function sessionTick(force = false) {
  if (!sessionOpen() || (!SESSION.playing && !force)) return;
  const pos = SESSION.pos + (SESSION.playing ? (performance.now() - SESSION.stamp) / 1000 : 0);
  const cur = $("#ss-cur");
  if (cur) cur.textContent = fmtDur(pos);
  paintSessionWave(pos);
  const L = SESSION.lyr;
  if (!L || !L.synced || !hasLyrics()) return;
  const off = L.offset || 0;     // desfase positivo = la letra aparece más tarde
  let idx = -1;
  for (let i = 0; i < L.lines.length; i++) {
    if (L.lines[i].t + off <= pos) idx = i; else break;
  }
  if (idx === SESSION.lyrIdx) return;
  SESSION.lyrIdx = idx;
  const box = $("#ss-lyr");
  if (!box) return;
  box.querySelectorAll("p.on, p.past").forEach((p) => p.classList.remove("on", "past"));
  for (let i = 0; i < idx; i++) box.children[i].classList.add("past");
  const el = box.children[idx];
  if (el) {
    el.classList.add("on");
    box.scrollTo({ top: el.offsetTop - box.clientHeight * 0.38, behavior: force ? "auto" : "smooth" });
  }
}

function paintSessionWave(pos) {
  const cv = $("#ss-wave-cv");
  if (!cv) return;
  const p = pos ?? SESSION.pos;
  const pct = SESSION.dur ? Math.min(1, p / SESSION.dur) : 0;
  $("#ss-prog").style.width = pct * 100 + "%";
  $("#ss-wave").classList.toggle("no-wave", !SESSION.wave);
  if (SESSION.wave) drawWaveOn(cv, SESSION.wave, pct);
}

async function onSessionClick(e) {
  const el = e.target.closest("[data-ss]");
  if (!el || !el.dataset.ss) return;
  const api = window.pywebview.api;
  const act = el.dataset.ss;
  if (act === "close") return closeSession();
  if (act === "prev") return api.player_prev();
  if (act === "next") return api.player_next();
  if (act === "toggle") return api.player_toggle();
  if (act === "tab") { SESSION.tab = el.dataset.tab; return renderSessionCol(); }
  if (act === "lyr") {                  // clic en una línea sincronizada = ir ahí
    const L = SESSION.lyr;
    const ln = L && L.lines[+el.dataset.i];
    if (ln) api.player_seek(Math.max(0, ln.t + (L.offset || 0)));
    return;
  }
  if (act === "start" || act === "play") {
    const res = await api.session_play(SESSION.kind, SESSION.ref, act === "play" ? +el.dataset.i : 0);
    if (!res.ok) toast(res.error, true);
    return;
  }
  const album = SESSION.credAlbum;
  if (act === "mb-open") return api.open_musicbrainz(SESSION.cred[album].credits.url);
  if (act === "fetch") {
    SESSION.fetching = true;
    renderSessionStage();
    renderSessionCol();
    const res = await api.album_credits_fetch(album);
    SESSION.fetching = false;
    if (!SESSION.data || !SESSION.cred[album]) return;
    SESSION.cred[album].credits = res;
    renderSessionStage();
    renderSessionCol();
    if (res.ok && !res.credits.length) toast("MusicBrainz tiene el álbum, pero sin créditos de producción.");
  }
}

function wireSession() {
  const box = $("#session");
  box.addEventListener("click", onSessionClick);
  // Barra de posición: clic = buscar. Volumen: el mismo que el resto de la app.
  box.addEventListener("click", (e) => {
    const w = e.target.closest("#ss-wave");
    if (!w || !SESSION.dur) return;
    const r = w.getBoundingClientRect();
    window.pywebview.api.player_seek(Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)) * SESSION.dur);
  });
  box.addEventListener("input", (e) => {
    if (e.target.id !== "ss-volume") return;
    syncVolumeUi(e.target.value);
    paintRange(e.target);
    window.pywebview.api.player_volume(e.target.value);
  });
  window.hub.on("player:track", (p) => onSessionTrack(p.track));
  window.hub.on("player:position", (p) => {
    if (typeof p.position === "number") { SESSION.pos = p.position; SESSION.stamp = performance.now(); }
    if (typeof p.duration === "number") {
      SESSION.dur = p.duration;
      const d = $("#ss-dur");
      if (d) d.textContent = fmtDur(p.duration);
    }
    if (!SESSION.playing) sessionTick(true);
  });
  window.hub.on("player:state", (p) => {
    SESSION.playing = !!p.playing;
    SESSION.stamp = performance.now();
    renderSessionPlay();
  });
  window.hub.on("player:signalpath", renderSessionQuality);
  // La franja de «dispositivo ocupado» queda tapada por la sesión: aquí, aviso.
  window.hub.on("player:device-busy", () => {
    if (sessionOpen()) toast("Otra aplicación tiene el dispositivo de audio en exclusiva: no suena nada hasta que lo suelte.", true);
  });
  const syncVol = () => {
    const v = $("#ss-volume");
    if (v) { v.value = $("#np-volume").value; paintRange(v); }
  };
  window.hub.on("player:volume", syncVol);
  window.hub.on("player:modes", syncVol);
}

// ============ RADIO SÓNICA Y VIAJE DE A A B ============
// Desde el menú de cada pista (app.js añade estas acciones). Si la biblioteca aún
// no está analizada, se ofrece analizarla y al terminar empieza lo pedido.
const SONIC = { then: null, from: null, fromTitle: "", shown: -1 };

function escuchaTrackActions(trackId) {
  const acts = [["Radio sónica a partir de aquí", () => startRadio(trackId)]];
  if (SONIC.from != null && SONIC.from !== trackId) {
    acts.push([`Viaje hasta aquí desde «${SONIC.fromTitle}»`, () => startJourney(SONIC.from, trackId)]);
  }
  acts.push(["Viaje: empezar en esta…", async () => {
    const t = await window.pywebview.api.get_track(trackId);
    SONIC.from = trackId;
    SONIC.fromTitle = (t && t.title) || "esta pista";
    toast("Origen del viaje marcado. Abre el menú de otra canción y elige «Viaje hasta aquí».");
  }]);
  return acts;
}

async function startRadio(trackId) {
  const res = await window.pywebview.api.radio_start(trackId);
  if (res.ok) {
    return toast(`Radio sónica: ${res.count} pistas parecidas. La cola se alarga sola mientras suene.` +
      (res.partial ? " (Aún hay pistas sin analizar.)" : ""));
  }
  if (res.need_analysis) return offerSonicAnalysis(() => startRadio(trackId), res.pending);
  toast(res.error, true);
}

async function startJourney(from, to) {
  const res = await window.pywebview.api.journey_play(from, to, 8);
  if (res.ok) {
    SONIC.from = null;
    return toast(`Viaje de ${res.count} pistas: cada una se parece a la anterior y la última es tu destino.`);
  }
  if (res.need_analysis) return offerSonicAnalysis(() => startJourney(from, to), res.pending);
  toast(res.error, true);
}

async function offerSonicAnalysis(then, pending) {
  const ok = await confirmDialog({
    kick: "Radio sónica", title: "Analizar cómo suena tu biblioteca", okLabel: "Analizar", danger: false,
    msg: `Hay ${pending} pistas sin analizar. Se escuchan 30 s de cada una en segundo plano (medido: ` +
      "≈0,07 s por pista) y no se modifica ningún archivo ni sale nada del equipo. Al terminar, empieza.",
  });
  if (!ok) return;
  const res = await window.pywebview.api.sonic_start();
  if (!res.ok) return toast(res.error, true);
  SONIC.then = then;
  SONIC.shown = -1;
}

// ============ AUTOEQ POR CURVA ============
const AQ = { path: null, last: null, timer: 0 };

function aqOpts() {
  return { bass: +$("#aq-bass").value, tilt: +$("#aq-tilt").value,
    max_gain: +$("#aq-max").value, filters: +$("#aq-n").value };
}

function aqLabels() {
  const o = aqOpts();
  const sign = (v) => (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toString().replace(".", ",");
  $("#aq-bass-v").textContent = sign(o.bass) + " dB";
  $("#aq-tilt-v").textContent = sign(o.tilt) + " dB/oct";
  $("#aq-max-v").textContent = "+" + o.max_gain + " dB";
  $("#aq-n-v").textContent = o.filters;
  ["#aq-bass", "#aq-tilt", "#aq-max", "#aq-n"].forEach((s) => paintRange($(s)));
}

// Recalcula al mover un ajuste (con un respiro: el ajuste tarda ≈1 s).
function aqSchedule() {
  aqLabels();
  clearTimeout(AQ.timer);
  if (AQ.path) AQ.timer = setTimeout(aqCompute, 350);
}

async function aqCompute(name = null) {
  if (!AQ.path) return;
  $("#aq-res").textContent = "Calculando…";
  const res = await window.pywebview.api.autoeq_fit(AQ.path, aqOpts(), name);
  if (!res.ok) { $("#aq-res").textContent = ""; return toast(res.error, true); }
  AQ.last = res;
  $("#aq-save").disabled = false;
  const n = (v) => v.toFixed(2).replace(".", ",");
  $("#aq-res").textContent = `Error frente al objetivo: ${n(res.rms_before)} dB → ${n(res.rms_after)} dB ` +
    `con ${res.filters} filtros · preamp ${res.preamp.toFixed(1).replace(".", ",")} dB (nunca recorta).`;
  drawAqCurve(res);
  return res;
}

// Curva buscada (blanca, discontinua) y la que dan los filtros (cian).
function drawAqCurve(res) {
  const cv = $("#aq-curve");
  const ctx = cv.getContext("2d");
  const w = cv.width, h = cv.height;
  ctx.clearRect(0, 0, w, h);
  const lo = Math.log(20), hi = Math.log(20000);
  const x = (f) => ((Math.log(f) - lo) / (hi - lo)) * w;
  const y = (db) => h / 2 - (db / 15) * (h / 2 - 6);
  ctx.strokeStyle = "rgba(255,255,255,.12)";
  ctx.lineWidth = 1;
  [100, 1000, 10000].forEach((f) => { ctx.beginPath(); ctx.moveTo(x(f), 0); ctx.lineTo(x(f), h); ctx.stroke(); });
  ctx.beginPath(); ctx.moveTo(0, y(0)); ctx.lineTo(w, y(0)); ctx.stroke();
  const line = (vals, color, dash) => {
    ctx.setLineDash(dash);
    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.beginPath();
    res.freqs.forEach((f, i) => (i ? ctx.lineTo(x(f), y(vals[i])) : ctx.moveTo(x(f), y(vals[i]))));
    ctx.stroke();
  };
  line(res.wanted, "rgba(255,255,255,.75)", [5, 4]);
  line(res.got, getComputedStyle(cv).getPropertyValue("--voltage-cyan").trim() || "#00e5ff", []);
  ctx.setLineDash([]);
}

function wireAutoEqFit() {
  $("#aq-pick").addEventListener("click", async () => {
    const path = await window.pywebview.api.autoeq_choose_measurement();
    if (!path) return;
    AQ.path = path;
    $("#aq-file").textContent = path.split(/[\\/]/).pop();
    if (!$("#aq-name").value) $("#aq-name").value = $("#aq-file").textContent.replace(/\.(csv|txt)$/i, "") + " (curva propia)";
    aqCompute();
  });
  ["#aq-bass", "#aq-tilt", "#aq-max", "#aq-n"].forEach((s) => $(s).addEventListener("input", aqSchedule));
  $("#aq-save").addEventListener("click", async () => {
    const name = $("#aq-name").value.trim() || "Mi auricular";
    const res = await aqCompute(name);
    if (!res || !res.ok) return;
    await initHeadphones(true);
    $("#hp-select").value = res.name;
    toast(`Corrección «${res.name}» guardada y activa.`);
  });
  aqLabels();
}

// ============ ENGANCHES ============
function wireEscucha() {
  $("#cfg-volmax").addEventListener("input", paintVolMax);
  $("#cfg-devprofiles").addEventListener("change", renderProfiles);
  $("#devprof-list").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-dp]");
    if (!b) return;
    await window.pywebview.api.device_profile_delete(b.dataset.dp);
    renderProfiles();
  });
  wireSession();
  wireAutoEqFit();
  // Análisis para la radio: aviso cada ~10 % (no un aviso por pista).
  window.hub.on("sonic:progress", (p) => {
    if (!p.total) return;
    const step = Math.floor((p.done / p.total) * 10);
    if (step === SONIC.shown) return;
    SONIC.shown = step;
    toast(`Analizando cómo suena la biblioteca: ${p.done}/${p.total}`);
  });
  window.hub.on("sonic:complete", (res) => {
    if (res.error) return toast("Análisis para la radio: " + res.error, true);
    toast(res.cancelled ? "Análisis detenido." : "Biblioteca analizada para la radio sónica.");
    const then = SONIC.then;
    SONIC.then = null;
    if (then && !res.cancelled) then();
  });
  // Escuchar antes de descargar: busca en YouTube y suena sin guardar nada.
  $("#btn-listen").addEventListener("click", async (e) => {
    const text = $("#url").value.trim();
    if (!text) return toast("Introduce un enlace o el nombre de una canción.", true);
    const btn = e.currentTarget;
    btn.disabled = true;
    toast("Buscando el audio…");
    try {
      const res = await window.pywebview.api.preview_stream(text);
      if (!res.ok) return toast(res.error, true);
      toast(`Escuchando sin descargar: ${res.artist ? res.artist + " — " : ""}${res.title}`);
      switchView("reproduciendo");
    } finally {
      btn.disabled = false;
    }
  });
  // Tras «Guardar» en Ajustes: el estado del volumen y la lista de perfiles.
  $("#btn-save-cfg").addEventListener("click", () => {
    applyVolumeState({ max: +$("#cfg-volmax").value, dac: $("#cfg-dacvol").checked });
    setTimeout(renderProfiles, 600);
  });

  window.hub.on("player:volume", applyVolumeState);
  // Se aplicó el perfil de otra salida: lo que muestran Ajustes y los paneles
  // de DSP ya no es lo que suena. Se vuelven a leer.
  window.hub.on("player:profile", async (p) => {
    toast(`Perfil de «${p.description}» aplicado.`);
    escuchaInit(await window.pywebview.api.get_config());
    initEq(true);
    initHeadphones(true);
    initConvolution(true);
  });
}

window.addEventListener("pywebviewready", wireEscucha);

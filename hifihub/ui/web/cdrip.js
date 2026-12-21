"use strict";

// ============================================================================
// IMPORTAR › RIPEAR UN CD (engine/cdrip.py + audio/cdrom.py)
// Unidad → disco (TOC y Disc ID al instante) → edición de MusicBrainz → ripeo con
// cyanrip (cd-paranoia + AccurateRip) → biblioteca. Cada pista termina con su
// veredicto: EXACTO (coincide con AccurateRip), SIN VERIFICAR (el disco no está en
// la base de datos), NO COINCIDE o PARCIAL. Cada ripeo deja un informe.
//
// Sin conexión se ripea igual (con los datos a mano y títulos «Pista NN» si no se
// escriben) y el álbum queda en «Pendientes»: con conexión, «Completar» le pone
// los datos y la portada de MusicBrainz y lo verifica con AccurateRip.
//
// Estética Tanatos (P3R): etiquetas blancas en bisel, cifras en cursiva y filas
// que se inclinan. Usa de app.js: $, toast, escapeHtml, fmtDur, openAlbum,
// refreshLibrary.
// ============================================================================

const CD = {
  drives: [], letter: null, engine: true, busy: false,
  disc: null, loading: false, release: 0,      // índice de la edición elegida (-1 = a mano)
  searching: false,                             // consultando MusicBrainz
  rip: null,                                    // {tracks:{n:{pct,verdict…}}, overall, eta…}
  done: null, offsetBusy: false, offsetLine: "", offsetEdit: false,
  titles: {},                                   // títulos escritos a mano, por pista
  pending: [],                                  // ripeos por completar
  fix: null,                                    // completando uno: {item, releases, choice…}
  lastAlbum: "",                                // título con el que se ripeó (para «Ver el álbum»)
};

const VERDICT = {
  "exacto": ["EXACTO", "ok"], "parcial": ["PARCIAL", "warn"],
  "no-coincide": ["NO COINCIDE", "bad"], "sin-verificar": ["SIN VERIFICAR", "muted"],
};

async function cdRefresh() {
  const [res, pend] = await Promise.all([window.pywebview.api.cd_drives(), window.pywebview.api.rip_pending()]);
  Object.assign(CD, { drives: res.drives, engine: res.engine, busy: res.busy, pending: pend.items || [] });
  if (!CD.drives.some((d) => d.letter === CD.letter)) CD.letter = CD.drives[0] ? CD.drives[0].letter : null;
  renderCd();
}

async function cdReadDisc() {
  if (!CD.letter) return;
  CD.loading = true;
  CD.disc = null;
  CD.done = null;
  renderCd();
  const res = await window.pywebview.api.cd_disc(CD.letter);
  CD.loading = false;
  if (!res.ok) { renderCd(); return toast(res.error, true); }
  CD.disc = res;
  CD.release = 0;
  CD.searching = true;
  renderCd();
  // Las ediciones llegan aparte: el disco ya se ve mientras se consulta.
  const found = await window.pywebview.api.cd_lookup(res.letter);
  CD.searching = false;
  if (!CD.disc || CD.disc.discid !== res.discid) return;     // otro disco entretanto
  Object.assign(CD.disc, { releases: found.releases || [], stub: found.stub || null,
    lookup_error: found.lookup_error || found.error || null, offline: !!found.offline });
  if (CD.release !== -1) CD.release = CD.disc.releases.length ? 0 : -1;
  CD.titles = {};
  renderCd();
}

// --- Pintado -----------------------------------------------------------------------

function renderCd() {
  const box = $("#cd-box");
  if (!box) return;
  if (!CD.engine) {
    box.innerHTML = `<p class="hint">Falta <b>herramientas/cyanrip.exe</b>: no se puede ripear.</p>`;
    return;
  }
  if (CD.fix) { box.innerHTML = cdFixHTML(); return; }
  if (CD.rip || CD.done) { box.innerHTML = cdRipHTML(); return; }
  const drives = CD.drives.length
    ? `<select id="cd-drive" aria-label="Unidad">${CD.drives.map((d) => `<option value="${d.letter}"${d.letter === CD.letter ? " selected" : ""}>
        ${escapeHtml(d.letter)} · ${escapeHtml(d.model || "Unidad óptica")}${d.disc ? ` · CD de ${d.tracks} pistas` : " · sin disco"}</option>`).join("")}</select>`
    : `<span class="hint">No se encontró ninguna unidad de CD. Conéctala y pulsa «Buscar».</span>`;
  const cur = CD.drives.find((d) => d.letter === CD.letter);
  box.innerHTML = `<div class="cd-bar">
      ${drives}
      <button class="secondary" data-cd="refresh"><i class="ph-bold ph-arrows-clockwise"></i>Buscar</button>
      ${cur ? `<button class="primary" data-cd="read"${CD.loading ? " disabled" : ""}><i class="ph-bold ph-disc"></i>${CD.loading ? "Leyendo…" : "Leer disco"}</button>` : ""}
    </div>
    ${CD.disc ? cdDiscHTML() : ""}
    ${cdPendingHTML()}`;
}

function cdOffsetHTML() {
  const off = CD.disc.offset;
  if (CD.offsetEdit) {
    return `<div class="cd-off"><i class="ph-bold ph-crosshair"></i><span>Offset de lectura en muestras
      <small>Búscalo por el modelo de tu unidad en la lista de offsets de AccurateRip (p. ej. +6 o −472).</small></span>
      <input id="cd-off-v" type="text" inputmode="numeric" value="${off ? off.offset : ""}" placeholder="+6">
      <button class="secondary" data-cd="offset-save">Guardar</button>
      <button class="cd-link" data-cd="offset-cancel">Cancelar</button></div>`;
  }
  if (CD.offsetBusy) {
    return `<div class="cd-off busy"><i class="ph-bold ph-crosshair"></i><span>Calibrando la unidad…
      <small>${escapeHtml(CD.offsetLine)}</small></span></div>`;
  }
  if (off) {
    const v = (off.offset > 0 ? "+" : "") + off.offset;
    return `<div class="cd-off ok"><i class="ph-bold ph-crosshair"></i><span>Offset de la unidad <b>${v}</b>
      <small>${escapeHtml(off.source)}${off.confidence ? ` · confianza ${off.confidence}` : ""}</small></span>
      <button class="cd-link" data-cd="offset-manual">Cambiar</button></div>`;
  }
  return `<div class="cd-off warn"><i class="ph-bold ph-warning"></i><span>Unidad sin calibrar
      <small>La copia sale bien, pero AccurateRip no podrá confirmarla. Calíbrala una vez con un CD conocido.</small></span>
      <button class="secondary" data-cd="offset-find">Calibrar con este CD</button>
      <button class="cd-link" data-cd="offset-manual">Escribirlo…</button></div>`;
}

function cdDiscHTML() {
  const d = CD.disc;
  const audio = d.tracks.filter((t) => !t.data);
  const eds = d.releases.map((r, i) => `<label class="cd-ed${CD.release === i ? " on" : ""}">
      <input type="radio" name="cd-ed" value="${i}"${CD.release === i ? " checked" : ""}>
      <img src="${escapeHtml(r.cover)}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">
      <span class="cd-ed-t"><b>${escapeHtml(r.title || "—")}</b>${escapeHtml(r.artist || "")}
        <small>${escapeHtml([r.date, r.country, r.label, r.catalog, r.format,
          r.cds > 1 ? `CD ${r.cd_number} de ${r.cds}` : "", r.disambiguation].filter(Boolean).join(" · "))}</small></span>
    </label>`).join("");
  const wait = CD.searching ? `<div class="cd-ed cd-ed-wait"><span class="cd-ed-ph"><i class="ph-bold ph-circle-notch"></i></span>
      <span class="cd-ed-t"><b>Buscando la edición…</b><small>MusicBrainz, por el Disc ID del disco</small></span></div>` : "";
  const manual = `<label class="cd-ed${CD.release === -1 ? " on" : ""}">
      <input type="radio" name="cd-ed" value="-1"${CD.release === -1 ? " checked" : ""}>
      <span class="cd-ed-ph"><i class="ph-bold ph-pencil-simple"></i></span>
      <span class="cd-ed-t"><b>Escribir los datos a mano</b>
        <small>${CD.searching ? "Si prefieres no esperar." : d.releases.length ? "Si ninguna edición es la tuya."
          : d.lookup_error ? escapeHtml(d.lookup_error)
          : "MusicBrainz no conoce este disco" + (d.stub ? ` (hay un borrador: «${escapeHtml(d.stub.title || "")}»)` : "") + "."}</small></span>
    </label>`;
  const form = CD.release === -1 ? `<div class="cd-manual">
      <input id="cd-album" type="text" placeholder="Álbum" value="${escapeHtml((d.stub && d.stub.title) || "")}">
      <input id="cd-artist" type="text" placeholder="Artista del álbum" value="${escapeHtml((d.stub && d.stub.artist) || "")}">
    </div>` : "";
  return `<section class="cd-disc">
      <div class="cd-head">
        <span class="cd-kick">CD de audio</span>
        <span class="cd-big"><b>${audio.length}</b><small>pistas</small></span>
        <span class="cd-big"><b>${fmtDur(d.duration)}</b><small>duración</small></span>
        <span class="cd-id" title="Disc ID de MusicBrainz">${escapeHtml(d.discid)}</span>
      </div>
      ${cdOffsetHTML()}
      ${d.offline ? `<div class="cd-off net"><i class="ph-bold ph-wifi-slash"></i><span>Sin conexión
        <small>El ripeo sale igual de exacto. Escribe el álbum y, si quieres, los títulos; los que falten quedarán
        como «Pista NN». Quedará en «Pendientes» para ponerle datos, portada y verificación cuando haya conexión.</small></span></div>` : ""}
      <h4 class="cd-h">Edición <small>de MusicBrainz: de ella salen los títulos, la portada y los créditos</small></h4>
      <div class="cd-eds">${eds}${wait}${manual}</div>${form}
      <div class="cd-go">
        <label class="check"><input id="cd-rg" type="checkbox" checked>Volumen uniforme (ReplayGain)</label>
        <label class="check"><input id="cd-eject" type="checkbox">Expulsar al terminar</label>
        <button class="primary" data-cd="rip"${CD.busy || (CD.searching && CD.release !== -1) ? " disabled" : ""}><i class="ph-bold ph-record"></i>Ripear a FLAC</button>
      </div>
      ${cdTracksHTML()}
    </section>`;
}

function cdTracksHTML() {
  const d = CD.disc;
  const st = (CD.rip && CD.rip.tracks) || (CD.done && CD.done.byTrack) || {};
  // Títulos de la edición elegida (si MusicBrainz los dio), en el orden del disco.
  const rel = CD.release >= 0 ? d.releases[CD.release] : null;
  const titles = (rel && rel.titles) || [];
  const first = (d.tracks.find((t) => !t.data) || { n: 1 }).n;
  return `<div class="cd-tracks">${d.tracks.filter((t) => !t.data).map((t) => {
    const s = st[t.n] || {};
    let right = `<span class="cd-time">${t.time}</span>`;
    if (s.verdict) {
      const [label, cls] = VERDICT[s.verdict] || [s.verdict, "muted"];
      right = `<span class="cd-v ${cls}">${label}${s.confidence ? ` · ${s.confidence}` : ""}</span>`;
    } else if (s.pct != null) {
      right = `<span class="cd-pbar"><i style="width:${s.pct}%"></i></span><span class="cd-time">${Math.floor(s.pct)} %</span>`;
    }
    const editable = CD.release === -1 && !CD.rip && !CD.done;
    const name = editable
      ? `<input class="cd-tt-in" data-n="${t.n}" type="text" value="${escapeHtml(CD.titles[t.n] || "")}"
          placeholder="Pista ${String(t.n).padStart(2, "0")}" aria-label="Título de la pista ${t.n}">`
      : escapeHtml(titles[t.n - first] || CD.titles[t.n] || "Pista " + t.n);
    return `<div class="cd-tr${s.pct != null && !s.verdict ? " now" : ""}${s.verdict ? " fin" : ""}">
        <span class="cd-no">${String(t.n).padStart(2, "0")}</span>
        <span class="cd-tt">${name}${s.crc ? `<small>CRC ${s.crc}</small>` : ""}</span>${right}</div>`;
  }).join("")}</div>`;
}

function cdRipHTML() {
  const r = CD.rip, f = CD.done;
  const n = (v) => String(v).replace(".", ",");
  let head;
  if (f) {
    const acc = f.accurate ? `${f.accurate[0]}/${f.accurate[1]}` : "—";
    head = f.ok ? `<div class="cd-result">
        <span class="cd-kick">Ripeo terminado</span>
        <div class="cd-res-big"><b>${acc}</b><small>pistas confirmadas por AccurateRip</small></div>
        <div class="cd-res-row"><span><b>${f.speed ? n(f.speed) + "×" : "—"}</b> velocidad</span>
          <span><b>${fmtDur(f.elapsed)}</b> tiempo</span><span><b>${f.errors ?? 0}</b> errores de lectura</span>
          <span><b>${f.imported}</b> pistas en la biblioteca</span></div>
        ${f.ar_status === "sin-conexion" ? `<p class="hint">AccurateRip no se pudo consultar (sin conexión): la copia es la
          de cd-paranoia, que releyó lo dudoso. Se verificará al completarla.</p>`
          : !f.accurate ? `<p class="hint">El disco no está en AccurateRip (o la unidad no está calibrada): la copia es la de
          cd-paranoia, que releyó lo dudoso, pero nadie más la confirma.</p>` : ""}
        ${f.mode === "sin-conexion" ? `<p class="hint">MusicBrainz dejó de responder a mitad: los datos son los de la
          edición que elegiste.</p>` : ""}
        ${f.pending ? `<p class="hint cd-pend-note"><i class="ph-bold ph-clock-countdown"></i> Quedó en «Pendientes de
          completar»: con conexión, un clic le pone ${f.mode === "musicbrainz" ? "la verificación" : "datos, portada y verificación"}.</p>` : ""}
        <div class="actions">
          <button class="primary" data-cd="album"><i class="ph-bold ph-vinyl-record"></i>Ver el álbum</button>
          ${f.report ? `<button class="secondary" data-cd="report"><i class="ph-bold ph-file-text"></i>Abrir informe</button>` : ""}
          <button class="secondary" data-cd="again"><i class="ph-bold ph-disc"></i>Ripear otro CD</button>
        </div></div>`
      : `<div class="cd-result bad"><span class="cd-kick">No se pudo ripear</span>
        <p>${escapeHtml(f.error || "Error desconocido.")}</p>
        <div class="actions">${f.report ? `<button class="secondary" data-cd="report"><i class="ph-bold ph-file-text"></i>Abrir informe</button>` : ""}
          <button class="secondary" data-cd="again">Volver</button></div></div>`;
  } else {
    head = `<div class="cd-live">
        <span class="cd-kick">Ripeando</span>
        <div class="cd-res-big"><b>${n(r.overall || 0)}<i>%</i></b><small>${escapeHtml(r.status || "")}</small></div>
        <div class="cd-pbar big"><i style="width:${r.overall || 0}%"></i></div>
        <div class="cd-res-row"><span>Pista <b>${r.track || "—"}</b> de ${r.total || "—"}</span>
          <span>Queda <b>${escapeHtml(r.eta || "—")}</b></span><span><b>${r.errors || 0}</b> errores de lectura</span></div>
        <div class="actions"><button class="secondary" data-cd="cancel">Cancelar</button></div></div>`;
  }
  return head + (CD.disc ? cdTracksHTML() : "");
}

// --- Acciones -----------------------------------------------------------------------

async function onCdClick(e) {
  const el = e.target.closest("[data-cd]");
  if (!el) return;
  const api = window.pywebview.api;
  const act = el.dataset.cd;
  if (act === "refresh") return cdRefresh();
  if (act === "read") return cdReadDisc();
  if (act === "offset-find") {
    const res = await api.cd_find_offset(CD.letter);
    if (!res.ok) return toast(res.error, true);
    CD.offsetBusy = true;
    CD.offsetLine = "";
    return renderCd();
  }
  if (act === "offset-manual") { CD.offsetEdit = true; return renderCd(); }
  if (act === "offset-cancel") { CD.offsetEdit = false; return renderCd(); }
  if (act === "offset-save") {
    const v = ($("#cd-off-v").value || "").trim().replace("−", "-");
    const res = await api.cd_set_offset(CD.letter, parseInt(v, 10));
    if (!res.ok) return toast(res.error, true);
    CD.disc.offset = res.offset;
    CD.offsetEdit = false;
    return renderCd();
  }
  if (act === "rip") {
    const rel = CD.release >= 0 ? CD.disc.releases[CD.release] : null;
    const audio = CD.disc.tracks.filter((t) => !t.data);
    const manual = CD.release === -1
      ? { album: ($("#cd-album") || {}).value || "", album_artist: ($("#cd-artist") || {}).value || "",
          artist: ($("#cd-artist") || {}).value || "",
          titles: audio.map((t) => (CD.titles[t.n] || "").trim()) } : null;
    CD.lastAlbum = rel ? rel.title : (manual.album || "");
    const res = await api.cd_rip_start({ letter: CD.letter, release: rel, manual,
      eject: $("#cd-eject").checked, replaygain: $("#cd-rg").checked });
    if (!res.ok) return toast(res.error, true);
    CD.rip = { tracks: {}, overall: 0, total: res.tracks, status: "Leyendo el disco…" };
    CD.done = null;
    return renderCd();
  }
  if (act === "cancel") return api.cd_rip_cancel();
  if (act === "report") return api.cd_open_report(CD.done.report);
  if (act === "again") { CD.done = null; CD.rip = null; return cdReadDisc(); }
  if (act === "album") return openAlbum(CD.lastAlbum);
  // --- Completar un ripeo pendiente ---
  if (act === "fix") return cdFixOpen(CD.pending[+el.dataset.i]);
  if (act === "fix-close") { CD.fix = null; return cdRefresh(); }
  if (act === "fix-go") {
    const f = CD.fix;
    const rel = f.choice >= 0 ? f.releases[f.choice] : null;
    const res = await api.rip_complete_apply(f.item.sidecar, rel);
    if (!res.ok) return toast(res.error, true);
    Object.assign(f, { running: true, status: "Empezando…" });
    return renderCd();
  }
  if (act === "fix-album") return openAlbum(CD.fix.result.album);
}

// --- Pendientes de completar --------------------------------------------------------

const FIX_BADGES = (it) => [
  it.mode !== "musicbrainz" ? "SIN DATOS" : "",
  !it.cover ? "SIN PORTADA" : "",
  it.accuraterip === "sin-conexion" ? "SIN VERIFICAR" : "",
].filter(Boolean);

function cdPendingHTML() {
  if (!CD.pending.length) return "";
  return `<section class="cd-pend">
      <h4 class="cd-h">Pendientes de completar <small>ripeos hechos sin conexión o sin edición de MusicBrainz</small></h4>
      ${CD.pending.map((it, i) => `<div class="cd-pend-row">
        <span class="cd-ed-t"><b>${escapeHtml(it.album)}</b>${escapeHtml(it.artist || "")}
          <small>${it.tracks} pistas · ripeado ${escapeHtml(it.ripped || "")}</small></span>
        <span class="cd-badges">${FIX_BADGES(it).map((b) => `<i>${b}</i>`).join("")}</span>
        <button class="secondary" data-cd="fix" data-i="${i}"><i class="ph-bold ph-sparkle"></i>Completar</button>
      </div>`).join("")}
    </section>`;
}

async function cdFixOpen(item) {
  CD.fix = { item, releases: [], choice: -1, searching: true, running: false, status: "", result: null };
  renderCd();
  const res = await window.pywebview.api.rip_complete_lookup(item.sidecar);
  if (!CD.fix || CD.fix.item !== item) return;
  Object.assign(CD.fix, { searching: false, releases: res.releases || [],
    error: res.ok ? res.lookup_error : res.error, offline: !!res.offline });
  const keep = CD.fix.releases.findIndex((r) => r.id === res.release_id);
  CD.fix.choice = keep >= 0 ? keep : (item.mode === "musicbrainz" ? -1 : (CD.fix.releases.length ? 0 : -1));
  renderCd();
}

function cdFixHTML() {
  const f = CD.fix, it = f.item;
  const back = `<button class="secondary" data-cd="fix-close">Volver</button>`;
  if (f.result) {
    const r = f.result;
    if (!r.ok) {
      return `<div class="cd-result bad"><span class="cd-kick">No se pudo completar</span>
        <p>${escapeHtml(r.error || "")}</p><div class="actions">${back}</div></div>`;
    }
    const ar = { verificado: "confirmadas por AccurateRip", "no-coincide": "confirmadas por AccurateRip",
      "no-en-db": "— el disco no está en AccurateRip", "sin-conexion": "— AccurateRip sigue sin responder",
      "sin-verificar": "sin verificar" }[r.accuraterip] || "";
    return `<div class="cd-result">
        <span class="cd-kick">Ripeo completado</span>
        <div class="cd-res-big"><b>${r.accurate[0]}/${r.accurate[1]}</b><small>pistas ${ar}</small></div>
        <div class="cd-res-row"><span><b>${escapeHtml(r.album || "")}</b></span><span><b>${r.imported}</b> pistas actualizadas</span></div>
        ${(r.notes || []).map((n) => `<p class="hint">${escapeHtml(n)}</p>`).join("")}
        ${r.complete ? "" : `<p class="hint">Sigue en «Pendientes»: falta lo que necesita conexión.</p>`}
        <div class="actions"><button class="primary" data-cd="fix-album"><i class="ph-bold ph-vinyl-record"></i>Ver el álbum</button>${back}</div>
      </div>`;
  }
  if (f.running) {
    return `<div class="cd-live"><span class="cd-kick">Completando</span>
        <div class="cd-res-big"><b>${escapeHtml(it.album)}</b><small>${escapeHtml(f.status || "")}</small></div></div>`;
  }
  const eds = f.releases.map((r, i) => `<label class="cd-ed${f.choice === i ? " on" : ""}">
      <input type="radio" name="cd-fix" value="${i}"${f.choice === i ? " checked" : ""}>
      <img src="${escapeHtml(r.cover)}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">
      <span class="cd-ed-t"><b>${escapeHtml(r.title || "—")}</b>${escapeHtml(r.artist || "")}
        <small>${escapeHtml([r.date, r.country, r.label, r.catalog, r.format,
          r.cds > 1 ? `CD ${r.cd_number} de ${r.cds}` : ""].filter(Boolean).join(" · "))}</small></span>
    </label>`).join("");
  const keep = `<label class="cd-ed${f.choice === -1 ? " on" : ""}">
      <input type="radio" name="cd-fix" value="-1"${f.choice === -1 ? " checked" : ""}>
      <span class="cd-ed-ph"><i class="ph-bold ph-seal-check"></i></span>
      <span class="cd-ed-t"><b>Mantener los datos actuales</b><small>Solo verificar con AccurateRip.</small></span>
    </label>`;
  const wait = f.searching ? `<div class="cd-ed cd-ed-wait"><span class="cd-ed-ph"><i class="ph-bold ph-circle-notch"></i></span>
      <span class="cd-ed-t"><b>Buscando la edición…</b><small>MusicBrainz, por el Disc ID guardado</small></span></div>` : "";
  return `<section class="cd-disc">
      <div class="cd-head"><span class="cd-kick">Completar ripeo</span>
        <span class="cd-ed-t"><b>${escapeHtml(it.album)}</b>${escapeHtml(it.artist || "")}</span>
        <span class="cd-badges">${FIX_BADGES(it).map((b) => `<i>${b}</i>`).join("")}</span></div>
      ${f.offline ? `<div class="cd-off net"><i class="ph-bold ph-wifi-slash"></i><span>Sigue sin conexión
        <small>${escapeHtml(f.error || "")} Inténtalo cuando haya internet.</small></span></div>`
        : f.error ? `<p class="hint">${escapeHtml(f.error)}</p>` : ""}
      <h4 class="cd-h">Edición <small>sus datos y su portada sustituyen a los escritos a mano; el audio no se toca</small></h4>
      <div class="cd-eds">${eds}${wait}${keep}</div>
      <div class="cd-go">${back}
        <button class="primary" data-cd="fix-go"${f.searching ? " disabled" : ""}><i class="ph-bold ph-sparkle"></i>Completar</button></div>
    </section>`;
}

function wireCdRip() {
  const box = $("#cd-box");
  box.addEventListener("click", onCdClick);
  // Los títulos a mano se guardan al escribir (sin repintar: no se pierde el foco).
  box.addEventListener("input", (e) => {
    if (e.target.classList.contains("cd-tt-in")) CD.titles[+e.target.dataset.n] = e.target.value;
  });
  box.addEventListener("change", (e) => {
    if (e.target.name === "cd-fix") { CD.fix.choice = +e.target.value; renderCd(); }
    if (e.target.name === "cd-ed") { CD.release = +e.target.value; renderCd(); }
    if (e.target.id === "cd-drive") { CD.letter = e.target.value; CD.disc = null; renderCd(); }
  });
  // Al entrar en Importar se buscan las unidades (enumerarlas es instantáneo).
  new MutationObserver(() => {
    if ($("#view-importar").classList.contains("active") && !CD.rip) cdRefresh();
  }).observe($("#view-importar"), { attributes: true, attributeFilter: ["class"] });

  window.hub.on("cdrip:status", (p) => {
    if (p.phase === "offset") { CD.offsetLine = p.text; if (CD.disc) renderCd(); return; }
    if (!CD.rip) return;
    CD.rip.status = p.text;
    renderCd();
  });
  window.hub.on("cdrip:progress", (p) => {
    if (!CD.rip) return;
    Object.assign(CD.rip, { track: p.track, total: p.total, overall: p.overall, eta: p.eta,
      errors: p.errors, status: "Leyendo con cd-paranoia" });
    CD.rip.tracks[p.track] = { ...(CD.rip.tracks[p.track] || {}), pct: p.pct };
    renderCd();
  });
  window.hub.on("cdrip:track", (p) => {
    if (!CD.rip) return;
    CD.rip.tracks[p.track] = { ...(CD.rip.tracks[p.track] || {}), pct: 100, verdict: p.verdict,
      confidence: p.confidence, crc: p.crc };
    renderCd();
  });
  window.hub.on("cdrip:complete", (p) => {
    const byTrack = {};
    (p.tracks || []).forEach((t) => (byTrack[t.track] = t));
    CD.done = { ...p, byTrack };
    CD.rip = null;
    CD.busy = false;
    renderCd();
    if (p.ok) {
      toast(`CD ripeado: ${p.imported} pistas añadidas a la biblioteca.`);
      if (typeof refreshLibrary === "function") refreshLibrary();
    }
  });
  window.hub.on("ripfix:status", (p) => {
    if (!CD.fix) return;
    CD.fix.status = p.text;
    renderCd();
  });
  window.hub.on("ripfix:complete", (p) => {
    if (!CD.fix) return;
    Object.assign(CD.fix, { running: false, result: p });
    renderCd();
    if (p.ok && typeof refreshLibrary === "function") refreshLibrary();
  });
  window.hub.on("cdrip:offset", (p) => {
    CD.offsetBusy = false;
    if (!p.ok) { toast(p.error, true); return renderCd(); }
    toast(`Unidad calibrada: offset ${p.offset > 0 ? "+" : ""}${p.offset} (confianza ${p.confidence}).`);
    if (CD.disc) cdReadDisc(); else renderCd();
  });
}

window.addEventListener("pywebviewready", wireCdRip);

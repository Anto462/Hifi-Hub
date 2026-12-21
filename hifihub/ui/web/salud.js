"use strict";

// ============================================================================
// BIBLIOTECA › SALUD
// Diagnóstico de la colección (library/health.py): DR, sonoridad, true peak,
// integridad (MD5 de FLAC y errores de decodificación), falso lossless y la misma
// grabación en varios archivos. Es SOLO diagnóstico: no descarga ni cambia nada.
//
// La pestaña la pinta renderLib (biblioteca.js) llamando a healthHTML(). Las
// acciones llevan data-health="…" (onLibClick no las conoce) y las atiende
// este archivo. Usa de app.js / biblioteca.js: $, LIB, libMatch, renderLib,
// escapeHtml, toast, plural, fmtDur, startAbxVersions (herramientas.js).
// ============================================================================

const HEALTH = { data: null, running: false, done: 0, total: 0, current: "" };
const fmtNum = (v, d = 1) => (v == null ? "—" : (v < 0 ? "−" : "") + Math.abs(v).toFixed(d).replace(".", ","));

async function healthHTML() {
  if (!HEALTH.data || !HEALTH.running) HEALTH.data = await window.pywebview.api.health_summary();
  const d = HEALTH.data;
  const pct = (a, b) => (b ? Math.round((a / b) * 100) : 0);
  const pending = d.pending;

  const hero = `<section class="hl-hero">
      <span class="hl-ghost" aria-hidden="true">HEALTH</span>
      <div class="hl-kick">Salud de la biblioteca</div>
      <div class="hl-stats">
        ${stat("Analizadas", `${d.analyzed}<i>/</i>${d.total}`)}
        ${stat("DR medio", fmtNum(d.dr_avg), "rango dinámico")}
        ${stat("Sonoridad", fmtNum(d.lufs_avg), "LUFS de media")}
        ${stat("Sobre 0 dBTP", pct(d.over_0dbtp, d.analyzed) + "<i>%</i>", "picos intermuestra")}
        ${stat("Lossless", pct(d.lossless, d.total) + "<i>%</i>", `${d.lossless} de ${d.total}`)}
      </div>
      <div class="hl-actions">${progressHTML(pending)}</div>
    </section>`;

  if (!d.analyzed) {
    return hero + `<div class="hl-empty">Aún no hay nada analizado. El análisis decodifica cada pista una vez
      (≈0,4 s por pista) y no modifica ningún archivo.</div>`;
  }

  const maxBar = Math.max(1, ...d.dr_hist.map((b) => b.n));
  const hist = `<section class="hl-card hl-hist"><h4>Rango dinámico <small>DR (ffmpeg) · más es más vivo</small></h4>
      <div class="hl-bars">${d.dr_hist.map((b, i) => `<div class="hl-col dr${i}">
          <span class="hl-n">${b.n}</span><i style="--h:${(b.n / maxBar) * 100}%"></i><span class="hl-lb">${b.label}</span></div>`).join("")}
      </div>
      <p class="hint">DR ≤ 6 suele ser un máster de la «guerra del volumen»; 11 o más, uno que respira.
        El DR de ffmpeg puede diferir ±1–2 del medidor DR14 oficial.</p></section>`;

  const flags = `<section class="hl-card hl-flags">
      ${flag(d.corrupt.length, "Dañados", "MD5 o decodificación", d.corrupt.length ? "bad" : "ok")}
      ${flag(d.suspects.length, "Falso lossless", "corte de agudos sospechoso", d.suspects.length ? "warn" : "ok")}
      ${flag(d.no_replaygain, "Sin ReplayGain", "se oirán a distinto volumen", d.no_replaygain ? "warn" : "ok")}
      ${flag(d.no_cover, "Sin portada", "", d.no_cover ? "warn" : "ok")}
      ${flag(d.md5_unverifiable, "FLAC sin MD5", "no se pueden verificar", d.md5_unverifiable ? "warn" : "ok")}
    </section>`;

  const list = (title, sub, items, cell) => {
    const rows = items.filter((t) => libMatch(t.title, t.artist, t.album));
    if (!rows.length) return "";
    return `<section class="hl-card"><h4>${title} <small>${sub}</small></h4>
      <div class="hl-list">${rows.map((t) => `<button class="hl-row" data-health="play" data-id="${t.id}">
          <span class="hl-t">${escapeHtml(t.title || "—")}<small>${escapeHtml([t.artist, t.album].filter(Boolean).join(" · "))}</small></span>
          ${cell(t)}</button>`).join("")}</div></section>`;
  };

  const corrupt = list("Archivos dañados", "suenan mal o no coinciden con su firma", d.corrupt,
    (t) => `<span class="hl-tag bad">${escapeHtml(t.reason)}</span>`);
  const suspects = list("Falso lossless", "lossless por fuera, con pérdida por dentro", d.suspects,
    (t) => `<span class="hl-tag warn">corte ~${fmtNum(t.cutoff_khz)} kHz</span>`);

  const albumRow = (a) => `<div class="hl-alb"><span class="hl-dr">${fmtNum(a.dr)}</span>
      <span class="hl-t">${escapeHtml(a.album)}<small>${escapeHtml(a.artist || "")} · ${plural(a.n, "pista", "pistas")}</small></span></div>`;
  const albums = d.albums_best.length ? `<section class="hl-card hl-albums">
      <div><h4>Másters más vivos <small>DR medio del álbum</small></h4>${d.albums_best.map(albumRow).join("")}</div>
      ${d.albums_worst.length ? `<div><h4>Más comprimidos</h4>${d.albums_worst.map(albumRow).join("")}</div>` : ""}
    </section>` : "";

  const groups = d.versions.filter((g) => libMatch(g.title, g.artist));
  const versions = groups.length ? `<section class="hl-card"><h4>Misma grabación, varios archivos
      <small>la recomendada es la menos comprimida (más DR)</small></h4>
      ${groups.map((g) => {
        const best = g.items.find((i) => i.best) || g.items[0];
        const same = g.same_master ? `<span class="hl-tag same">mismo máster · DR igual</span>` : "";
        return `<div class="hl-ver"><div class="hl-ver-h">${escapeHtml(g.title)}<small>${escapeHtml(g.artist || "")}</small>${same}</div>
          ${g.items.map((i) => `<div class="hl-ver-i${i.best ? " best" : ""}">
            <span class="hl-dr">${fmtNum(i.dr)}</span>
            <span class="hl-t">${escapeHtml(i.title)}<small>${escapeHtml([i.album, (i.codec || "").toUpperCase(),
              i.sample_rate ? i.sample_rate / 1000 + " kHz" : ""].filter(Boolean).join(" · "))}</small></span>
            ${i.best ? `<span class="hl-tag ok"><i class="ph-bold ph-seal-check"></i>recomendada</span>` :
              i.id === best.id ? "" :
              `<button class="hl-mini" data-health="abx" data-a="${best.id}" data-b="${i.id}" title="Comparar a ciegas">
                <i class="ph-bold ph-scales"></i>ABX</button>`}
            <button class="hl-mini ico" data-health="play" data-id="${i.id}" title="Reproducir" aria-label="Reproducir"><i class="ph-bold ph-play"></i></button>
          </div>`).join("")}</div>`;
      }).join("")}</section>` : "";

  return hero + `<div class="hl-grid">${hist}${flags}</div>` + corrupt + suspects + albums + versions;
}

function stat(label, value, sub = "") {
  return `<div class="hl-stat"><span class="hl-sl">${label}</span><b>${value}</b>${sub ? `<small>${sub}</small>` : ""}</div>`;
}

function flag(n, label, sub, cls) {
  return `<div class="hl-flag ${cls}"><b>${n}</b><span>${label}${sub ? `<small>${sub}</small>` : ""}</span></div>`;
}

function progressHTML(pending) {
  if (HEALTH.running) {
    const p = HEALTH.total ? (HEALTH.done / HEALTH.total) * 100 : 0;
    return `<div class="hl-prog"><div class="hl-prog-bar"><i style="width:${p}%"></i></div>
        <span>${HEALTH.done}/${HEALTH.total} · ${escapeHtml(HEALTH.current || "")}</span>
        <button class="secondary" data-health="cancel">Detener</button></div>`;
  }
  return `<button class="primary" data-health="start"${pending ? "" : " disabled"}>
      <i class="ph-bold ph-stethoscope"></i>${pending ? `Analizar ${plural(pending, "pista", "pistas")}` : "Todo analizado"}</button>
    <button class="secondary" data-health="force" title="Volver a medir toda la biblioteca">Reanalizar todo</button>`;
}

// Solo repinta si la pestaña está a la vista (evita trabajo con la app en otra parte).
function healthVisible() {
  return typeof LIB !== "undefined" && LIB.tab === "health" && !LIB.stack.length &&
    $("#view-biblioteca").classList.contains("active");
}

function updateProgress() {
  const box = document.querySelector(".hl-actions");
  if (box && healthVisible()) box.innerHTML = progressHTML(0);
}

function wireHealth() {
  $("#lib-view").addEventListener("click", async (e) => {
    const el = e.target.closest("[data-health]");
    if (!el) return;
    const api = window.pywebview.api;
    const act = el.dataset.health;
    if (act === "start" || act === "force") {
      const res = await api.health_start(act === "force");
      if (!res.ok) return toast(res.error, true);
      Object.assign(HEALTH, { running: true, done: 0, total: res.pending, current: "" });
      return updateProgress();
    }
    if (act === "cancel") return api.health_cancel();
    if (act === "play") return api.play_ids([+el.dataset.id], 0);
    if (act === "abx") return startAbxVersions(+el.dataset.a, +el.dataset.b);
  });
  window.hub.on("health:progress", (p) => {
    Object.assign(HEALTH, { running: true, done: p.done, total: p.total, current: p.current || "" });
    updateProgress();
  });
  window.hub.on("health:complete", (res) => {
    HEALTH.running = false;
    if (res.error) toast("Análisis de salud: " + res.error, true);
    else {
      HEALTH.data = res;
      toast(res.cancelled ? "Análisis detenido." : `Biblioteca analizada: ${res.analyzed} pistas.`);
    }
    if (healthVisible()) renderLib(false);
  });
}

window.addEventListener("pywebviewready", wireHealth);

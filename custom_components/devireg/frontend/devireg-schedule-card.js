/*
 * DEVIreg Smart schedule card.
 *
 * Shows the weekly comfort periods of a thermostat's "Schedule" sensor and
 * edits them through the devireg.set_schedule action. Served by the
 * integration; no build step and no external files.
 *
 *   type: custom:devireg-schedule-card
 *   entity: sensor.bathroom_schedule
 *   title: Bathroom        # optional
 *
 * For thermostats that share a schedule (a zone in the app), list them all;
 * the card shows the first one's week and Save writes to every one:
 *
 *   entities:
 *     - sensor.living_room_schedule
 *     - sensor.kitchen_schedule
 */

const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
// The card's text, following Home Assistant's language
const STRINGS = {
  en: {
    days: { mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun" },
    schedule: "Schedule",
    not_found: "Entity {entity} not found.",
    not_received: "The schedule hasn't been received from the thermostat yet.",
    economy_all_day: "Economy all day",
    edit_day: "Edit {day}: {times}",
    now: "Now:",
    comfort: "Comfort",
    economy: "Economy",
    until: "until",
    hint: "Tap a day to change it. Shaded = comfort, the rest is economy.",
    no_schedule_from: "No schedule yet from {names}.",
    same_schedule: "Same schedule on all {count} thermostats.",
    differ: "The thermostats' schedules differ. Showing {name}. Saving a day writes it to all of them.",
    earlier: "{label} 15 minutes earlier",
    later: "{label} 15 minutes later",
    period_start: "Period {n} start",
    period_end: "Period {n} end",
    remove_period: "Remove period {n}",
    comfort_periods: "{day}: comfort periods",
    save_writes_all: "Save writes to all {count} thermostats.",
    no_periods: "No comfort periods: economy all day.",
    add_period: "+ Add period",
    also_apply: "Also apply to",
    cancel: "Cancel",
    save: "Save",
    saving: "Saving…",
    fill_every_time: "Fill in every time.",
    quarter_hour: "Times must be on a quarter hour (:00, :15, :30, :45).",
    not_before: "{start} is not before {end}.",
    overlap: "Periods overlap.",
  },
  fr: {
    days: { mon: "Lun", tue: "Mar", wed: "Mer", thu: "Jeu", fri: "Ven", sat: "Sam", sun: "Dim" },
    schedule: "Programme",
    not_found: "Entité {entity} introuvable.",
    not_received: "Le programme n'a pas encore été reçu du thermostat.",
    economy_all_day: "Éco toute la journée",
    edit_day: "Modifier {day} : {times}",
    now: "Maintenant :",
    comfort: "Confort",
    economy: "Éco",
    until: "jusqu'à",
    hint: "Touchez un jour pour le modifier. Zone colorée = confort, le reste est en éco.",
    no_schedule_from: "Pas encore de programme de {names}.",
    same_schedule: "Même programme sur les {count} thermostats.",
    differ: "Les programmes des thermostats diffèrent. Affiché : {name}. Enregistrer un jour l'écrit sur tous.",
    earlier: "{label} 15 minutes plus tôt",
    later: "{label} 15 minutes plus tard",
    period_start: "Début de la période {n}",
    period_end: "Fin de la période {n}",
    remove_period: "Supprimer la période {n}",
    comfort_periods: "{day} : périodes de confort",
    save_writes_all: "Enregistrer écrit sur les {count} thermostats.",
    no_periods: "Aucune période de confort : éco toute la journée.",
    add_period: "+ Ajouter une période",
    also_apply: "Appliquer aussi à",
    cancel: "Annuler",
    save: "Enregistrer",
    saving: "Enregistrement…",
    fill_every_time: "Renseignez toutes les heures.",
    quarter_hour: "Les heures doivent tomber au quart d'heure (:00, :15, :30, :45).",
    not_before: "{start} n'est pas avant {end}.",
    overlap: "Les périodes se chevauchent.",
  },
};
const MAX_PERIODS = 5;
const STEP = 15; // minutes per tap

const toMinutes = (text) => {
  const [h, m] = String(text).split(":").map(Number);
  return h * 60 + m;
};
const pad = (n) => String(n).padStart(2, "0");
// A moment as the thermostats see it: weekday, date and minutes in Home
// Assistant's time zone, whatever the browser's (away from home, say)
const WEEKDAYS = { Mon: "mon", Tue: "tue", Wed: "wed", Thu: "thu", Fri: "fri", Sat: "sat", Sun: "sun" };
const homeClock = (date, timeZone) => {
  let parts;
  try {
    parts = new Intl.DateTimeFormat("en-US", {
      timeZone, weekday: "short", year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    }).formatToParts(date);
  } catch (err) {
    // Unknown zone: the browser's clock is the best left
    return {
      day: DAYS[(date.getDay() + 6) % 7],
      date: `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`,
      minutes: date.getHours() * 60 + date.getMinutes(),
    };
  }
  const part = Object.fromEntries(parts.map((p) => [p.type, p.value]));
  return {
    day: WEEKDAYS[part.weekday],
    date: `${part.year}-${part.month}-${part.day}`,
    minutes: (Number(part.hour) % 24) * 60 + Number(part.minute),
  };
};
const toText = (minutes) => `${pad(Math.floor(minutes / 60))}:${pad(minutes % 60)}`;
const escapeHtml = (text) =>
  String(text).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

class DeviRegScheduleCard extends HTMLElement {
  setConfig(config) {
    const entities = config && (config.entities || (config.entity ? [config.entity] : []));
    if (!Array.isArray(entities) || !entities.length || entities.some((e) => typeof e !== "string")) {
      throw new Error("Set 'entity' (or 'entities') to DEVIreg Smart schedule sensors");
    }
    this._config = { ...config, entity: entities[0] };
    this._entities = entities;
    this._editing = null; // { day, periods: [[start, end]], copyTo: Set }
    this._error = "";
    this._saving = false;
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this._render();
  }

  set hass(hass) {
    const changed = !this._hass || this._entities.some((id) => this._hass.states[id] !== hass.states[id]);
    this._hass = hass;
    // Don't redraw under the user's fingers while editing
    if (changed && !this._editing) this._render();
  }

  // The "now" marker and today's row move with the clock, not only with the sensor
  connectedCallback() {
    clearInterval(this._clock);
    this._clock = setInterval(() => {
      if (!this._editing) this._render();
    }, 60000);
  }

  disconnectedCallback() {
    clearInterval(this._clock);
    this._clock = null;
    this._stopHold();
  }

  getCardSize() {
    return this._editing ? 9 : 5;
  }

  static getStubConfig(hass) {
    const entity = Object.keys(hass.states).find(
      (id) => id.startsWith("sensor.") && hass.states[id].attributes.schedule && "next_change" in hass.states[id].attributes,
    );
    return { entity: entity || "sensor.example_schedule" };
  }

  _t(key, params = {}) {
    const language = ((this._hass && this._hass.language) || "en").split("-")[0];
    const table = STRINGS[language] || STRINGS.en;
    const text = table[key] !== undefined ? table[key] : STRINGS.en[key];
    return text.replace(/\{(\w+)\}/g, (_, name) => String(params[name]));
  }

  _day(day) {
    const language = ((this._hass && this._hass.language) || "en").split("-")[0];
    return (STRINGS[language] || STRINGS.en).days[day];
  }

  _week() {
    const state = this._hass && this._hass.states[this._config.entity];
    return state && state.attributes.schedule ? state.attributes.schedule : null;
  }

  _render() {
    if (!this.shadowRoot || !this._config) return;
    const state = this._hass && this._hass.states[this._config.entity];
    const week = this._week();
    const title = this._config.title || (state && state.attributes.friendly_name) || this._t("schedule");
    let body;
    // The editor first: a save that fails because the thermostat went away
    // leaves the sensor without its schedule, and the editor must stay usable
    // (its Cancel and Save buttons are bound below)
    if (this._editing) {
      body = this._editorHtml();
    } else if (!state) {
      body = `<div class="msg">${this._t("not_found", { entity: escapeHtml(this._config.entity) })}</div>`;
    } else if (!week) {
      body = `<div class="msg">${this._t("not_received")}</div>`;
    } else {
      body = this._weekHtml(week, state);
    }
    this.shadowRoot.innerHTML = `<style>${STYLE}</style><ha-card><div class="head">${escapeHtml(title)}</div>${body}</ha-card>`;
    this._bind();
  }

  _weekHtml(week, state) {
    const timeZone = this._hass.config && this._hass.config.time_zone;
    const now = homeClock(new Date(), timeZone);
    const today = now.day;
    const nowPct = (now.minutes / 1440) * 100;
    const rows = DAYS.map((day) => {
      const blocks = (week[day] || [])
        .map(([start, end]) => {
          const left = (toMinutes(start) / 1440) * 100;
          const width = ((toMinutes(end) - toMinutes(start)) / 1440) * 100;
          return `<div class="block" style="left:${left}%;width:${width}%" title="${start}–${end}"></div>`;
        })
        .join("");
      const marker = day === today ? `<div class="now" style="left:${nowPct}%"></div>` : "";
      const times = (week[day] || []).map(([s, e]) => `${s}–${e}`).join(", ") || this._t("economy_all_day");
      return `<button class="row${day === today ? " today" : ""}" data-day="${day}" aria-label="${this._t("edit_day", { day: this._day(day), times })}">
          <span class="day">${this._day(day)}</span>
          <span class="bar">${blocks}${marker}</span>
        </button>`;
    }).join("");
    const next = state.attributes.next_change ? homeClock(new Date(state.attributes.next_change), timeZone) : null;
    // The day too when the change is not today (an empty day, the weekend)
    const until = next
      ? ` ${this._t("until")} ${next.date === now.date ? "" : `${this._day(next.day)} `}${toText(next.minutes)}`
      : "";
    const status = state.state === "comfort" || state.state === "economy"
      ? `${this._t("now")} <b>${this._t(state.state === "comfort" ? "comfort" : "economy")}</b>${until}`
      : "";
    return `<div class="status">${status}</div>${this._differNote()}
      <div class="scale"><span>0</span><span>6</span><span>12</span><span>18</span><span>24</span></div>
      <div class="rows">${rows}</div>
      <div class="hint">${this._t("hint")}</div>`;
  }

  // With several thermostats, say when their schedules don't match
  _differNote() {
    if (this._entities.length < 2) return "";
    const weeks = this._entities.map((id) => {
      const state = this._hass.states[id];
      return state && state.attributes.schedule ? JSON.stringify(state.attributes.schedule) : null;
    });
    const missing = this._entities.filter((_, i) => weeks[i] === null);
    if (missing.length) {
      return `<div class="note">${this._t("no_schedule_from", { names: missing.map(escapeHtml).join(", ") })}</div>`;
    }
    if (weeks.every((w) => w === weeks[0])) {
      return `<div class="note">${this._t("same_schedule", { count: this._entities.length })}</div>`;
    }
    const first = this._hass.states[this._entities[0]];
    const name = (first && first.attributes.friendly_name) || this._entities[0];
    return `<div class="note warn">${this._t("differ", { name: escapeHtml(name) })}</div>`;
  }

  _editorHtml() {
    const { day, periods, copyTo } = this._editing;
    const stepper = (i, k, label) => `
          <div class="stepper" role="group" aria-label="${label}">
            <button class="step" data-step="-1" data-i="${i}" data-k="${k}" aria-label="${this._t("earlier", { label })}">−</button>
            <select class="time" data-time="${i}-${k}" aria-label="${label}">${this._options(i, k)}</select>
            <button class="step" data-step="1" data-i="${i}" data-k="${k}" aria-label="${this._t("later", { label })}">+</button>
          </div>`;
    const list = periods.map((_, i) => `
        <div class="period">
          <div class="times">
            ${stepper(i, 0, this._t("period_start", { n: i + 1 }))}
            <span class="dash">–</span>
            ${stepper(i, 1, this._t("period_end", { n: i + 1 }))}
          </div>
          <button class="icon" data-remove="${i}" aria-label="${this._t("remove_period", { n: i + 1 })}">✕</button>
        </div>`).join("");
    const copies = DAYS.filter((d) => d !== day).map((d) => `
        <label class="copy"><input type="checkbox" data-copy="${d}" ${copyTo.has(d) ? "checked" : ""}>${this._day(d)}</label>`).join("");
    return `<div class="editor">
        <div class="etitle">${this._t("comfort_periods", { day: this._day(day) })}</div>
        ${this._entities.length > 1 ? `<div class="note">${this._t("save_writes_all", { count: this._entities.length })}</div>` : ""}
        ${list || `<div class="msg">${this._t("no_periods")}</div>`}
        <button class="link" data-add ${this._freeSlot() ? "" : "disabled"}>${this._t("add_period")}</button>
        <div class="etitle small">${this._t("also_apply")}</div>
        <div class="copies">${copies}</div>
        ${this._error ? `<div class="error">${escapeHtml(this._error)}</div>` : ""}
        <div class="actions">
          <button class="btn" data-cancel>${this._t("cancel")}</button>
          <button class="btn primary" data-save ${this._saving ? "disabled" : ""}>${this._t(this._saving ? "saving" : "save")}</button>
        </div>
      </div>`;
  }

  // How far a time may move: only the neighbouring periods bound it, as
  // moving a start past its end pushes the end along, and the other way round
  _limits(i, k) {
    const periods = this._editing.periods;
    const previousEnd = i > 0 ? toMinutes(periods[i - 1][1]) : 0;
    const nextStart = i < periods.length - 1 ? toMinutes(periods[i + 1][0]) : 1440;
    return k === 0 ? [previousEnd, nextStart - STEP] : [previousEnd + STEP, nextStart];
  }

  // The quarter hours a time may take, for its list
  _options(i, k) {
    const [low, high] = this._limits(i, k);
    const current = toMinutes(this._editing.periods[i][k]);
    let html = "";
    for (let value = low; value <= high; value += STEP) {
      html += `<option value="${toText(value)}"${value === current ? " selected" : ""}>${toText(value)}</option>`;
    }
    return html;
  }

  _set(i, k, value) {
    const [low, high] = this._limits(i, k);
    if (Number.isNaN(value) || value < low || value > high) return false;
    const period = this._editing.periods[i];
    period[k] = toText(value);
    // Keep at least a quarter hour between start and end
    if (k === 0 && toMinutes(period[1]) < value + STEP) period[1] = toText(value + STEP);
    if (k === 1 && toMinutes(period[0]) > value - STEP) period[0] = toText(value - STEP);
    this._error = "";
    this._refreshSteppers();
    return true;
  }

  _step(i, k, direction) {
    return this._set(i, k, toMinutes(this._editing.periods[i][k]) + direction * STEP);
  }

  // Update the times and buttons in place, so a held button keeps working
  _refreshSteppers() {
    const root = this.shadowRoot;
    this._editing.periods.forEach((period, i) =>
      [0, 1].forEach((k) => {
        const [low, high] = this._limits(i, k);
        const value = toMinutes(period[k]);
        const list = root.querySelector(`[data-time="${i}-${k}"]`);
        if (list) {
          list.innerHTML = this._options(i, k);
          list.value = period[k];
        }
        const minus = root.querySelector(`[data-step="-1"][data-i="${i}"][data-k="${k}"]`);
        const plus = root.querySelector(`[data-step="1"][data-i="${i}"][data-k="${k}"]`);
        if (minus) minus.disabled = value - STEP < low;
        if (plus) plus.disabled = value + STEP > high;
      }),
    );
    const add = root.querySelector("[data-add]");
    if (add) add.disabled = !this._freeSlot();
    const error = root.querySelector(".error");
    if (error && !this._error) error.remove();
  }

  // The widest gap between periods, if another period fits and the day has room
  _freeSlot() {
    const periods = this._editing.periods;
    if (periods.length >= MAX_PERIODS) return null;
    let best = null;
    let from = 0;
    for (const [start, end] of [...periods, ["24:00", "24:00"]]) {
      const gap = [from, toMinutes(start)];
      if (gap[1] - gap[0] >= STEP && (!best || gap[1] - gap[0] > best[1] - best[0])) best = gap;
      from = toMinutes(end);
    }
    return best;
  }

  _stopHold() {
    clearTimeout(this._holdTimer);
    clearInterval(this._holdTimer);
    this._holdTimer = null;
  }

  _bind() {
    const root = this.shadowRoot;
    root.querySelectorAll(".row").forEach((row) =>
      row.addEventListener("click", () => {
        const day = row.dataset.day;
        const periods = (this._week()[day] || []).map((p) => [...p]);
        periods.sort((a, b) => toMinutes(a[0]) - toMinutes(b[0]));
        this._editing = { day, periods, copyTo: new Set() };
        this._error = "";
        this._render();
      }),
    );
    if (!this._editing) return;
    root.querySelectorAll("[data-step]").forEach((button) => {
      const i = Number(button.dataset.i);
      const k = Number(button.dataset.k);
      const direction = Number(button.dataset.step);
      // Press: one step, then repeat while held
      button.addEventListener("pointerdown", (event) => {
        if (event.button !== 0 || button.disabled) return;
        event.preventDefault();
        this._stopHold();
        this._step(i, k, direction);
        this._holdTimer = setTimeout(() => {
          this._holdTimer = setInterval(() => {
            if (!this._step(i, k, direction)) this._stopHold();
          }, 120);
        }, 400);
      });
      ["pointerup", "pointerleave", "pointercancel"].forEach((name) =>
        button.addEventListener(name, () => this._stopHold()),
      );
      // Keyboard (Enter/Space) clicks have no pointer press before them
      button.addEventListener("click", (event) => {
        if (event.detail === 0) this._step(i, k, direction);
      });
      button.addEventListener("contextmenu", (event) => event.preventDefault());
    });
    root.querySelectorAll("select[data-time]").forEach((list) => {
      const [i, k] = list.dataset.time.split("-").map(Number);
      list.addEventListener("change", () => this._set(i, k, toMinutes(list.value)));
    });
    this._refreshSteppers();
    root.querySelectorAll("[data-remove]").forEach((button) =>
      button.addEventListener("click", () => {
        this._editing.periods.splice(Number(button.dataset.remove), 1);
        this._render();
      }),
    );
    root.querySelectorAll("[data-copy]").forEach((box) =>
      box.addEventListener("change", () => {
        if (box.checked) this._editing.copyTo.add(box.dataset.copy);
        else this._editing.copyTo.delete(box.dataset.copy);
      }),
    );
    const add = root.querySelector("[data-add]");
    if (add) add.addEventListener("click", () => {
      const slot = this._freeSlot();
      if (!slot) return;
      const periods = this._editing.periods;
      periods.push([toText(slot[0]), toText(Math.min(slot[0] + 60, slot[1]))]);
      periods.sort((a, b) => toMinutes(a[0]) - toMinutes(b[0]));
      this._render();
    });
    root.querySelector("[data-cancel]").addEventListener("click", () => {
      this._stopHold();
      this._editing = null;
      this._error = "";
      this._render();
    });
    root.querySelector("[data-save]").addEventListener("click", () => this._save());
  }

  _check(periods) {
    const sorted = [...periods].sort((a, b) => toMinutes(a[0]) - toMinutes(b[0]));
    let previousEnd = -1;
    for (const [start, end] of sorted) {
      const s = toMinutes(start);
      const e = toMinutes(end);
      if (Number.isNaN(s) || Number.isNaN(e)) return this._t("fill_every_time");
      if (s % 15 || e % 15) return this._t("quarter_hour");
      if (s >= e) return this._t("not_before", { start, end });
      if (s < previousEnd) return this._t("overlap");
      previousEnd = e;
    }
    return "";
  }

  async _save() {
    const { day, periods, copyTo } = this._editing;
    const error = this._check(periods);
    if (error) {
      this._error = error;
      this._render();
      return;
    }
    const schedule = {};
    for (const d of [day, ...copyTo]) schedule[d] = periods.map((p) => [...p]);
    this._saving = true;
    this._error = "";
    this._render();
    try {
      await this._hass.callService("devireg", "set_schedule", { schedule }, { entity_id: this._entities });
      this._editing = null;
    } catch (err) {
      this._error = (err && err.message) || String(err);
    }
    this._saving = false;
    this._render();
  }
}

const STYLE = `
  ha-card { padding: 12px 16px 16px; }
  .head { font-size: 1.2em; font-weight: 500; margin-bottom: 4px; }
  .status { color: var(--secondary-text-color); margin-bottom: 8px; min-height: 1.2em; }
  .scale { display: flex; justify-content: space-between; margin-left: 44px; font-size: 0.75em; color: var(--secondary-text-color); }
  .rows { display: flex; flex-direction: column; gap: 6px; margin-top: 2px; }
  .row { display: flex; align-items: center; gap: 8px; width: 100%; padding: 0; border: 0; background: none; cursor: pointer; color: inherit; font: inherit; text-align: left; }
  .day { width: 36px; flex: none; font-size: 0.9em; }
  .row.today .day { font-weight: 700; color: var(--primary-color); }
  .bar { position: relative; flex: 1; height: 22px; border-radius: 4px; background: var(--secondary-background-color, #e5e5e5); overflow: hidden; }
  .block { position: absolute; top: 0; bottom: 0; background: var(--state-climate-heat-color, var(--primary-color)); opacity: 0.85; }
  .now { position: absolute; top: 0; bottom: 0; width: 2px; background: var(--primary-text-color); }
  .row:focus-visible .bar { outline: 2px solid var(--primary-color); }
  .note { font-size: 0.85em; color: var(--secondary-text-color); margin: -4px 0 8px; }
  .note.warn { color: var(--warning-color, #ffa600); }
  .hint, .msg { font-size: 0.85em; color: var(--secondary-text-color); margin-top: 8px; }
  .editor { display: flex; flex-direction: column; gap: 8px; }
  .etitle { font-weight: 500; }
  .etitle.small { font-size: 0.9em; margin-top: 4px; }
  .period { display: flex; align-items: center; gap: 4px; }
  .times { flex: 1; min-width: 0; display: flex; flex-wrap: wrap; align-items: center; gap: 4px 6px; }
  .stepper { display: flex; align-items: center; border: 1px solid var(--divider-color); border-radius: 8px; overflow: hidden; }
  .step { width: 40px; height: 40px; flex: none; border: 0; background: var(--secondary-background-color, #eee); color: var(--primary-text-color); font-size: 1.3em; line-height: 1; cursor: pointer; touch-action: manipulation; user-select: none; -webkit-user-select: none; }
  .step:disabled { opacity: 0.35; cursor: default; }
  .step:focus-visible { outline: 2px solid var(--primary-color); outline-offset: -2px; }
  .time { min-width: 4em; height: 40px; border: 0; background: none; color: var(--primary-text-color); font: inherit; text-align: center; text-align-last: center; font-variant-numeric: tabular-nums; padding: 0 4px; cursor: pointer; -webkit-appearance: none; appearance: none; }
  .time:focus-visible { outline: 2px solid var(--primary-color); outline-offset: -2px; }
  .dash { color: var(--secondary-text-color); }
  .copies { display: flex; flex-wrap: wrap; gap: 4px 12px; }
  .copy { display: flex; align-items: center; gap: 4px; font-size: 0.9em; }
  .actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 4px; }
  .btn { font: inherit; padding: 8px 16px; border-radius: 4px; border: 1px solid var(--divider-color); background: none; color: var(--primary-text-color); cursor: pointer; }
  .btn.primary { background: var(--primary-color); border-color: var(--primary-color); color: var(--text-primary-color, #fff); }
  .btn:disabled, .link:disabled { opacity: 0.5; cursor: default; }
  .link { align-self: flex-start; font: inherit; border: 0; background: none; color: var(--primary-color); cursor: pointer; padding: 4px 0; }
  .icon { flex: none; width: 40px; height: 40px; border: 0; background: none; color: var(--secondary-text-color); cursor: pointer; font-size: 1em; }
  .error { color: var(--error-color, #db4437); font-size: 0.9em; }
`;

if (!customElements.get("devireg-schedule-card")) {
  customElements.define("devireg-schedule-card", DeviRegScheduleCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "devireg-schedule-card",
    name: "DEVIreg schedule",
    description: "View and edit the weekly schedule of a DEVIreg Smart thermostat.",
  });
}

/**
 * Leviton breaker panel card.
 *
 * Layout model (matches sensor_descriptions._is_on_leg):
 *   - Row r holds positions 2r-1 (left column) and 2r (right column).
 *   - A 2-pole breaker at position p spans positions p and p+2 (two rows).
 *
 * Breaker face model (from the Gen 2 breaker photos):
 *   - The top of the face points toward the middle of the panel, so the push
 *     switch sits on the inner edge and the indicator lights on the outer edge.
 *   - Status window: green = on, red = tripped, white = physically off.
 *   - Indicators AF / GF / OFF are only present when the breaker has them
 *     (decided by the backend and sent in `indicators`; lit ones in `lit`).
 *
 * Multiple panels:
 *   The backend sends every hub (LWHEM or LDATA) of every Leviton account. The
 *   card shows one panel at a time with a tab per panel above it. Tabs also
 *   respond to the arrow keys, and the panel can be swiped left or right on a
 *   touch screen. A tab carries a red dot while a breaker in that panel is
 *   tripped, or an amber dot while one is remotely shut off (and none are
 *   tripped), so a problem on a panel you aren't looking at is still visible.
 *
 * Operating breakers:
 *   Tapping a smart breaker's face opens a dialog for its current state. Gen 2
 *   can be turned off, and back on after a remote shut-off; Gen 1 can only be
 *   tripped. Every other state (tripped, switched off by hand, offline) is
 *   explained without an action. Commands go through the breaker's regular
 *   switch or trip button entity (`control`), never directly to Leviton.
 *
 * Card config:
 *   type: custom:leviton-panel-card
 *   hub: <hub id or name>        # optional; panel shown first (default: first)
 *   hubs: [<hub id or name>, …]  # optional; which panels to offer, in this order
 *   area: <area id or name>      # optional; only offer the panels whose hub
 *                                #   device is assigned to this area
 *   show_tabs: true              # optional; false locks the card to one panel
 *   title: <string>              # optional; defaults to the panel name (hidden
 *                                #   when tabs show, since the tab names it)
 */
class LevitonPanelCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._layouts = null;
    this._error = null;
    this._unsub = null;
    this._subscribing = false;
    this._selected = null; // hub_id of the panel being shown
    this._touchX = null;
    // The card's content is redrawn on every update; the dialog sits beside it
    // so an open confirmation survives.
    this._root = document.createElement("div");
    this._dialogEl = document.createElement("dialog");
    this._dialog = null; // the open breaker dialog's state, see _openDialog
    this.shadowRoot.append(this._root, this._dialogEl);
    this._dialogEl.addEventListener("click", (ev) => this._onDialogClick(ev));
    this._dialogEl.addEventListener("close", () => this._onDialogClosed());
    this._root.addEventListener("click", (ev) => this._onClick(ev));
    this._root.addEventListener("keydown", (ev) => this._onKeyDown(ev));
    this.shadowRoot.addEventListener("touchstart", (ev) => this._onTouchStart(ev), { passive: true });
    this.shadowRoot.addEventListener("touchend", (ev) => this._onTouchEnd(ev), { passive: true });
    // Full-label popup for labels cut short by wrapping.
    this._popLabel = null;
    this.shadowRoot.addEventListener("pointerover", (ev) => this._onPointerOver(ev));
    this.shadowRoot.addEventListener("pointerout", (ev) => this._onPointerOut(ev));
    this._onOutsidePointer = (ev) => {
      if (this._popLabel && !ev.composedPath().includes(this._popLabel)) this._hideLabelPop();
    };
    this._onScroll = () => this._hideLabelPop();
  }

  setConfig(config) {
    if (config && config.hubs !== undefined && !Array.isArray(config.hubs)) {
      throw new Error("hubs must be a list of hub ids or panel names");
    }
    this._config = config || {};
    this._selected = null;
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._subscribe();
    this._refreshDialog();
  }

  connectedCallback() {
    this._subscribe();
    document.addEventListener("pointerdown", this._onOutsidePointer, true);
    window.addEventListener("scroll", this._onScroll, true);
  }

  disconnectedCallback() {
    document.removeEventListener("pointerdown", this._onOutsidePointer, true);
    window.removeEventListener("scroll", this._onScroll, true);
    this._hideLabelPop();
    if (this._dialogEl.open) this._dialogEl.close();
    if (this._unsub) {
      this._unsub();
      this._unsub = null;
    }
  }

  getCardSize() {
    const layout = this._pickLayout();
    const tabs = this._showTabs() ? 1 : 0;
    return layout ? Math.ceil(layout.size / 2) * 1.2 + 2 + tabs : 8;
  }

  static getStubConfig() {
    return {};
  }

  async _subscribe() {
    if (this._unsub || this._subscribing || !this._hass || !this.isConnected) return;
    this._subscribing = true;
    try {
      this._unsub = await this._hass.connection.subscribeMessage(
        (layouts) => {
          this._layouts = layouts;
          this._error = null;
          this._render();
          this._refreshDialog();
        },
        { type: "leviton_load_center/subscribe_panel_layout" }
      );
    } catch (err) {
      this._error = err && err.message ? err.message : String(err);
      this._render();
    } finally {
      this._subscribing = false;
    }
  }

  /**
   * Panels this card offers: those in the optional `area`, then narrowed and
   * ordered by the optional `hubs` list.
   */
  _visibleLayouts() {
    if (!this._layouts) return [];
    const area = this._config && this._config.area;
    const inArea = area ? this._layouts.filter((l) => this._inArea(l, area)) : this._layouts;
    const wanted = this._config && this._config.hubs;
    if (!wanted || !wanted.length) return inArea;
    const out = [];
    for (const key of wanted) {
      const layout = inArea.find((l) => matchesHub(l, key));
      if (layout && !out.includes(layout)) out.push(layout);
    }
    return out;
  }

  /** True if the panel's hub device is in `area` (an area id or area name). */
  _inArea(layout, area) {
    if (!layout.area_id) return false;
    const k = String(area).trim().toLowerCase();
    if (layout.area_id.toLowerCase() === k) return true;
    const entry = this._hass && this._hass.areas && this._hass.areas[layout.area_id];
    return !!(entry && String(entry.name).trim().toLowerCase() === k);
  }

  _showTabs() {
    return (!this._config || this._config.show_tabs !== false) && this._visibleLayouts().length > 1;
  }

  _pickLayout() {
    const layouts = this._visibleLayouts();
    if (!layouts.length) return null;
    const current = this._selected && layouts.find((l) => l.hub_id === this._selected);
    if (current) return current;
    // Nothing chosen yet, or the chosen panel went away: start from `hub`.
    const hub = this._config && this._config.hub;
    const layout = (hub && layouts.find((l) => matchesHub(l, hub))) || layouts[0];
    this._selected = layout.hub_id;
    return layout;
  }

  _select(hubId, focusTab) {
    if (hubId === this._selected) return;
    this._selected = hubId;
    this._render();
    if (focusTab) this._focusSelectedTab();
    this.dispatchEvent(new Event("iron-resize", { bubbles: true, composed: true }));
  }

  /** Move to the panel `step` places away (wrapping around). */
  _step(step, focusTab) {
    const layouts = this._visibleLayouts();
    if (layouts.length < 2) return;
    const i = layouts.findIndex((l) => l.hub_id === this._selected);
    const next = layouts[(i + step + layouts.length) % layouts.length];
    this._select(next.hub_id, focusTab);
  }

  _onClick(ev) {
    const tab = ev.target.closest && ev.target.closest(".tab");
    if (tab) this._select(tab.dataset.hub, false);
    const face = ev.target.closest && ev.target.closest(".face[data-breaker]");
    if (face) this._openDialog(face.dataset.breaker);
    // A tap on a cut-off label shows its full text; a second tap hides it.
    const label = this._clippedLabel(ev.target);
    if (label) {
      if (this._popLabel === label) this._hideLabelPop();
      else this._showLabelPop(label);
    }
  }

  /** The `.label` around `el`, if its name is cut short; otherwise null. */
  _clippedLabel(el) {
    const label = el && el.closest && el.closest(".label");
    const nm = label && label.querySelector(".nm");
    if (!nm) return null;
    const cut = nm.scrollHeight > nm.clientHeight + 1 || nm.scrollWidth > nm.clientWidth + 1;
    return cut ? label : null;
  }

  _onPointerOver(ev) {
    if (ev.pointerType !== "mouse") return; // touch is handled by _onClick
    const label = this._clippedLabel(ev.target);
    if (label && label !== this._popLabel) this._showLabelPop(label);
  }

  _onPointerOut(ev) {
    if (ev.pointerType !== "mouse" || !this._popLabel) return;
    if (!this._popLabel.contains(ev.relatedTarget)) this._hideLabelPop();
  }

  _showLabelPop(label) {
    this._hideLabelPop();
    const pop = document.createElement("div");
    pop.className = "pop";
    pop.setAttribute("role", "tooltip");
    pop.textContent = label.dataset.full || label.textContent.trim();
    this._root.appendChild(pop);
    // Above the label if it fits, else below; kept inside the viewport.
    const r = label.getBoundingClientRect();
    const p = pop.getBoundingClientRect();
    const margin = 8;
    let top = r.top - p.height - 6;
    if (top < margin) top = r.bottom + 6;
    const left = Math.min(
      Math.max(margin, r.left + r.width / 2 - p.width / 2),
      window.innerWidth - p.width - margin
    );
    pop.style.top = `${Math.round(top)}px`;
    pop.style.left = `${Math.round(left)}px`;
    this._popLabel = label;
  }

  _hideLabelPop() {
    const pop = this.shadowRoot.querySelector(".pop");
    if (pop) pop.remove();
    this._popLabel = null;
  }

  /** The breaker with this id and the panel it is in, or null. */
  _findBreaker(id) {
    for (const layout of this._layouts || []) {
      const breaker = layout.breakers.find((b) => b.id === id);
      if (breaker) return { breaker, layout };
    }
    return null;
  }

  _openDialog(id) {
    const found = this._findBreaker(id);
    if (!found || this._dialogEl.open) return;
    this._hideLabelPop();
    this._dialog = {
      id,
      status: found.breaker.status, // what the user is being asked about
      changed: false, // status changed while open: explain, but offer no action
      busy: false,
      error: null,
      openedAt: performance.now(),
    };
    this._drawDialog();
    this._dialogEl.showModal();
  }

  /** Keep an open dialog in step with live state. */
  _refreshDialog() {
    const d = this._dialog;
    // While a command is in flight the state is expected to change.
    if (!d || d.busy) return;
    const found = this._findBreaker(d.id);
    if (!found) {
      this._dialogEl.close();
      return;
    }
    if (found.breaker.status !== d.status) {
      // Never swap one action for another under the user's finger.
      d.status = found.breaker.status;
      d.changed = true;
      d.error = null;
    }
    this._drawDialog();
  }

  _drawDialog() {
    const d = this._dialog;
    const found = this._findBreaker(d.id);
    if (!found) return;
    const { breaker: b, layout } = found;
    const { title, text, action } = breakerDialog(b, d.status, this._controlState(b));
    const offer = d.changed ? null : action;
    const paragraphs = [...text];
    if (d.changed) {
      paragraphs.push(
        `The breaker's state changed while this was open.${action ? " Close this and tap the breaker again to operate it." : ""}`
      );
    }
    const where = [layout.name, positionText(b), b.rating ? `${b.rating} A` : ""]
      .filter(Boolean)
      .join(" · ");
    const html = `
      <h2 id="dlg-title">${esc(d.changed && action ? breakerName(b) : title)}</h2>
      <p class="where">${esc(where)}</p>
      <div id="dlg-text">${paragraphs.map((p) => `<p>${esc(p)}</p>`).join("")}</div>
      ${d.error ? `<p class="err" role="alert">${esc(d.error)}</p>` : ""}
      <div class="actions">
        <button class="cancel" autofocus${d.busy ? " disabled" : ""}>${offer ? "Cancel" : "Close"}</button>
        ${offer ? `<button class="confirm${offer.danger ? " danger" : ""}"${d.busy ? " disabled" : ""}>${esc(d.busy ? offer.busy : offer.label)}</button>` : ""}
      </div>`;
    // `hass` updates arrive constantly; leave the buttons alone if nothing changed.
    if (html === d.html && this._dialogEl.childElementCount) return;
    d.html = html;
    const focused = this.shadowRoot.activeElement;
    const hadConfirm = !!(focused && focused.classList.contains("confirm"));
    this._dialogEl.setAttribute("aria-labelledby", "dlg-title");
    this._dialogEl.setAttribute("aria-describedby", "dlg-text");
    this._dialogEl.innerHTML = html;
    if (this._dialogEl.open) {
      const next = this._dialogEl.querySelector(hadConfirm && !d.error ? ".confirm" : ".cancel");
      if (next) next.focus();
    }
  }

  /** Whether the breaker's control entity can be used right now. */
  _controlState(b) {
    if (!b.control) return "none";
    const state = this._hass && this._hass.states && this._hass.states[b.control];
    return !state || state.state === "unavailable" ? "unavailable" : "ready";
  }

  _onDialogClick(ev) {
    const d = this._dialog;
    if (!d || d.busy) return;
    if (ev.target === this._dialogEl) {
      // The dialog has no padding of its own, so this is the backdrop.
      const r = this._dialogEl.getBoundingClientRect();
      const inside =
        ev.clientX >= r.left && ev.clientX <= r.right && ev.clientY >= r.top && ev.clientY <= r.bottom;
      if (!inside && performance.now() - d.openedAt > 400) this._dialogEl.close();
      return;
    }
    if (ev.target.closest(".cancel")) this._dialogEl.close();
    // The second tap of a double tap must not land on the confirm button.
    else if (ev.target.closest(".confirm") && performance.now() - d.openedAt > 400) this._confirm();
  }

  async _confirm() {
    const d = this._dialog;
    const found = this._findBreaker(d.id);
    if (!found || d.changed) return;
    const b = found.breaker;
    const { action } = breakerDialog(b, b.status, this._controlState(b));
    if (!action || b.status !== d.status) {
      this._refreshDialog();
      return;
    }
    d.busy = true;
    d.error = null;
    this._drawDialog();
    try {
      const [domain, service] = action.service;
      // Last argument: no toast on failure, the dialog shows the error itself.
      await this._hass.callService(domain, service, {}, { entity_id: b.control }, false);
    } catch (err) {
      d.busy = false;
      d.error = `That didn't work: ${(err && err.message) || err || "unknown error"}`;
      if (this._dialog === d) this._refreshDialog();
      return;
    }
    d.busy = false;
    if (this._dialog === d) this._dialogEl.close();
  }

  _onDialogClosed() {
    // This event arrives late; the dialog may already be open for another breaker.
    if (this._dialogEl.open) return;
    const id = this._dialog && this._dialog.id;
    this._dialog = null;
    this._dialogEl.innerHTML = "";
    if (id) this._focusFace(id);
  }

  _focusFace(id) {
    const face = [...this._root.querySelectorAll(".face[data-breaker]")].find(
      (el) => el.dataset.breaker === id
    );
    if (face) face.focus({ preventScroll: true });
  }

  _onKeyDown(ev) {
    const face = ev.target.closest && ev.target.closest(".face[data-breaker]");
    if (face && (ev.key === "Enter" || ev.key === " ")) {
      ev.preventDefault();
      if (!ev.repeat) this._openDialog(face.dataset.breaker);
      return;
    }
    if (!ev.target.classList || !ev.target.classList.contains("tab")) return;
    const layouts = this._visibleLayouts();
    let handled = true;
    if (ev.key === "ArrowRight") this._step(1, true);
    else if (ev.key === "ArrowLeft") this._step(-1, true);
    else if (ev.key === "Home") this._select(layouts[0].hub_id, true);
    else if (ev.key === "End") this._select(layouts[layouts.length - 1].hub_id, true);
    else handled = false;
    if (handled) ev.preventDefault();
  }

  _onTouchStart(ev) {
    const inPanel = ev.target.closest && ev.target.closest(".enclosure");
    this._touchX = inPanel && ev.touches.length === 1 ? ev.touches[0].clientX : null;
    this._touchY = inPanel && ev.touches.length === 1 ? ev.touches[0].clientY : null;
  }

  _onTouchEnd(ev) {
    if (this._touchX === null || !this._showTabs()) return;
    const t = ev.changedTouches[0];
    const dx = t.clientX - this._touchX;
    const dy = t.clientY - this._touchY;
    this._touchX = null;
    // A clear horizontal swipe only, so vertical page scrolling never switches panels.
    if (Math.abs(dx) > 60 && Math.abs(dx) > 2 * Math.abs(dy)) this._step(dx < 0 ? 1 : -1, false);
  }

  /**
   * Card header. With no tabs (a single panel), it carries the same red/amber
   * dot a tab would, so a problem shows on a one-panel card too.
   */
  _headerHtml(title, layout) {
    const { dot, status } = layout ? panelStatus(layout) : { dot: "", status: [] };
    const label = [title, ...status].join(", ");
    return `<div class="header" aria-label="${esc(label)}">${esc(title)}${dot}</div>`;
  }

  _tabsHtml() {
    if (!this._showTabs()) return "";
    const tabs = this._visibleLayouts()
      .map((l) => {
        const selected = l.hub_id === this._selected;
        const { dot, status } = panelStatus(l);
        const label = [l.name, ...status].join(", ");
        return `<button class="tab" role="tab" data-hub="${esc(l.hub_id)}" aria-selected="${selected}" aria-label="${esc(label)}" tabindex="${selected ? 0 : -1}">${esc(l.name)}${dot}</button>`;
      })
      .join("");
    return `<div class="tabs" role="tablist" aria-label="Panels">${tabs}</div>`;
  }

  _render() {
    const layout = this._pickLayout();
    let body;

    if (this._error) {
      body = `<div class="note">Could not load panel layout: ${esc(this._error)}</div>`;
    } else if (!this._layouts) {
      body = `<div class="note">Loading panel…</div>`;
    } else if (!layout && this._layouts.length && this._config && this._config.area) {
      body = `<div class="note">No Leviton panel is assigned to the area "${esc(this._config.area)}". Set the hub device's area in Settings › Devices.</div>`;
    } else if (!layout) {
      body = `<div class="note">No Leviton hubs found. Check that the integration is set up.</div>`;
    } else {
      body = this._panelHtml(layout);
    }

    const title =
      (this._config && this._config.title) || (layout && layout.name) || "Breaker panel";

    // With tabs showing, the selected tab already names the panel, so the header
    // is only drawn for a custom title.
    const tabs = this._error || !layout ? "" : this._tabsHtml();
    const header = !tabs || (this._config && this._config.title);

    // Live updates re-render the card; keep keyboard focus on the tab or breaker.
    const active = this.shadowRoot.activeElement;
    const hadTabFocus = !!(active && active.classList && active.classList.contains("tab"));
    const focusedBreaker = active && active.dataset && active.dataset.breaker;

    this._popLabel = null; // the re-render below removes any open label popup
    this._root.innerHTML = `
      <style>${STYLE}</style>
      <ha-card>
        ${header ? this._headerHtml(title, tabs ? null : layout) : ""}
        ${tabs}
        <div role="tabpanel">${body}</div>
      </ha-card>`;

    if (hadTabFocus) this._focusSelectedTab();
    else if (focusedBreaker) this._cardReady().then(() => this._focusFace(focusedBreaker));
  }

  /** Resolves once <ha-card> has rendered, so what's inside it can take focus. */
  _cardReady() {
    const card = this._root.querySelector("ha-card");
    return (card && card.updateComplete) || Promise.resolve();
  }

  /**
   * Focus the selected tab. The tabs sit inside <ha-card>, which is a Lit
   * element: right after innerHTML it hasn't rendered its slot yet, so the
   * new tab isn't focusable until its first update completes.
   */
  _focusSelectedTab() {
    this._cardReady().then(() => {
      const tab = this.shadowRoot.querySelector(".tab[aria-selected='true']");
      if (tab) tab.focus();
    });
  }

  _panelHtml(layout) {
    const rows = layout.size / 2;
    const occupied = new Set();
    const cells = [];

    for (const b of layout.breakers) {
      const left = b.position % 2 === 1;
      const row = Math.ceil(b.position / 2);
      const span = Math.max(1, b.poles);
      for (let i = 0; i < span; i++) occupied.add(b.position + 2 * i);
      cells.push(this._breakerHtml(b, row, span, left));
    }

    for (let r = 1; r <= rows; r++) {
      const l = 2 * r - 1;
      const rt = 2 * r;
      cells.push(
        `<div class="spine" style="grid-row:${r};grid-column:3"><span>${l}</span><span>${rt}</span></div>`
      );
      if (!occupied.has(l))
        cells.push(`<div class="empty" style="grid-row:${r};grid-column:2"></div>`);
      if (!occupied.has(rt))
        cells.push(`<div class="empty" style="grid-row:${r};grid-column:4"></div>`);
    }

    return `
      <div class="enclosure">
        <div class="grid" style="grid-template-rows:repeat(${rows}, var(--row-h))">
          ${cells.join("")}
        </div>
      </div>`;
  }

  _breakerHtml(b, row, span, left) {
    const side = left ? "left" : "right";
    const faceCol = left ? 2 : 4;
    const labelCol = left ? 1 : 5;
    const tip = positionText(b);
    const name = b.name
      ? `<span class="nm">${esc(b.name)}</span>`
      : `<span class="nm unnamed">Position ${b.position}</span>`;

    // Fixed slots, nearest the switch first: AF, GF, OFF. A breaker without a given
    // light keeps its (hidden) slot so the lights line up down the whole panel.
    const present = b.indicators || [];
    const lit = b.lit || [];
    const leds = ["af", "gf", "off"]
      .map((k) => {
        const cls = [k, present.includes(k) ? "" : "absent", lit.includes(k) ? "on" : ""]
          .filter(Boolean)
          .join(" ");
        return `<div class="lt${present.includes(k) ? "" : " absent"}"><i class="led ${cls}"></i><b>${k.toUpperCase()}</b></div>`;
      })
      .join("");

    // Smart breakers open their dialog; basic ones have nothing to operate.
    const statusText = STATUS_TEXT[b.status];
    const button = b.smart
      ? ` data-breaker="${esc(b.id)}" role="button" tabindex="0" aria-haspopup="dialog" aria-label="${esc([breakerName(b), b.name ? tip : "", statusText].filter(Boolean).join(", "))}"`
      : "";
    const face = `
      <div class="face ${side}${span > 1 ? " double" : ""}"${button} style="grid-row:${row} / span ${span};grid-column:${faceCol}" title="${esc(b.name ? `${b.name} · ${tip}` : tip)}">
        <div class="fc">
          <div class="sw"><span class="t">OFF</span><span class="win ${esc(b.window || "off")}"></span><span class="t">ON</span></div>
          <div class="amp">${b.rating ? esc(b.rating) : ""}</div>
          <div class="ind">${leds}</div>
        </div>
      </div>`;

    // The label wraps within the rows its breaker occupies and never spills onto
    // the breakers above or below: 3 lines per space, cut with "…" past that.
    // A label cut short shows its full name in a popup on hover or tap.
    const label = `<div class="label ${side}" style="grid-row:${row} / span ${span};grid-column:${labelCol};--lines:${3 * span}" data-full="${esc(b.name || "")}">${name}</div>`;
    return face + label;
  }
}

function positionText(b) {
  const end = b.position + 2 * (Math.max(1, b.poles) - 1);
  return `Position ${b.position}${b.poles > 1 ? "–" + end : ""}`;
}

function breakerName(b) {
  return b.name || positionText(b);
}

const STATUS_TEXT = {
  on: "on",
  remote_off: "turned off remotely",
  tripped: "tripped",
  off: "switched off at the panel",
  offline: "offline",
  unknown: "state unknown",
};

const TRIP_TEXT = {
  remote: "It was tripped by a remote command, not by an electrical fault.",
  gfci: "Cause: ground fault (GFCI). Current was leaking to ground on this circuit.",
  miswire: "Cause: the breaker detected a wiring error (AFCI miswire) on this circuit.",
  arc_parallel: "Cause: arc fault (AFCI). The breaker detected a parallel arc on this circuit.",
  arc_series: "Cause: arc fault (AFCI). The breaker detected a series arc on this circuit.",
  overcurrent: "Cause: overcurrent. The circuit drew more current than the breaker allows.",
  overload: "Cause: overload. The circuit drew more than the breaker's rating for too long.",
  short_circuit: "Cause: short circuit.",
};

/**
 * What the dialog for a breaker says, and what it offers to do (if anything).
 * `control` is ready, unavailable, or none (read-only mode or entity disabled).
 */
function breakerDialog(b, status, control) {
  const name = breakerName(b);
  if (status === "tripped") {
    return {
      title: `${name} is tripped`,
      text: [
        TRIP_TEXT[b.trip_cause] || "The breaker didn't report why it tripped.",
        "It can't be reset remotely. It has to be physically reset at the panel.",
      ],
    };
  }
  if (status === "off") {
    return {
      title: `${name} is switched off`,
      text: ["It was switched off by hand at the panel, so it can only be switched back on there."],
    };
  }
  if (status === "offline") {
    return {
      title: `${name} is offline`,
      text: ["Leviton can't reach this breaker or its panel right now, so it can't be operated remotely."],
    };
  }
  if (status !== "on" && status !== "remote_off") {
    return {
      title: name,
      text: ["The breaker is reporting a state this card doesn't recognize, so it can't be operated from here. Check it at the panel."],
    };
  }
  if (control !== "ready") {
    return {
      title: `${name} is ${STATUS_TEXT[status]}`,
      text: [
        control === "none"
          ? "Remote control isn't available: the integration is in read-only mode, or this breaker's control entity is disabled."
          : "Its control entity is unavailable in Home Assistant right now, so it can't be operated.",
      ],
    };
  }
  if (status === "remote_off") {
    return {
      title: `Turn on ${name}?`,
      text: ["This breaker was turned off remotely. Turning it on restores power to the circuit."],
      action: { label: "Turn on", busy: "Turning on…", service: ["switch", "turn_on"] },
    };
  }
  if (b.gen === 2) {
    return {
      title: `Turn off ${name}?`,
      text: ["This breaker is on and operating normally. Turning it off cuts power to the circuit. You can turn it back on remotely."],
      action: { label: "Turn off", busy: "Turning off…", service: ["switch", "turn_off"], danger: true },
    };
  }
  return {
    title: `Trip ${name}?`,
    text: [
      "This breaker is on and operating normally. Tripping it cuts power to the circuit.",
      "This is a Gen 1 breaker, so it can't be turned back on remotely. You will have to physically reset it at the panel.",
    ],
    action: { label: "Trip breaker", busy: "Tripping…", service: ["button", "press"], danger: true },
  };
}

function plural(n, noun) {
  return `${n} ${noun}${n === 1 ? "" : "s"}`;
}

/**
 * Red dot while any breaker in the panel is tripped, else amber while any is
 * remotely shut off; `status` is the same in words for screen readers.
 */
function panelStatus(layout) {
  const breakers = layout.breakers || [];
  const tripped = breakers.filter((b) => b.window === "tripped").length;
  const remoteOff = breakers.filter((b) => (b.lit || []).includes("off")).length;
  // A trip outranks a remote shut-off: red until every trip is cleared, then amber.
  let dot = "";
  if (tripped) {
    dot = `<span class="dot trip" title="${plural(tripped, "tripped breaker")}"></span>`;
  } else if (remoteOff) {
    dot = `<span class="dot remote-off" title="${plural(remoteOff, "breaker")} remotely off"></span>`;
  }
  const status = [
    tripped ? `${tripped} tripped` : "",
    remoteOff ? `${remoteOff} remotely off` : "",
  ].filter(Boolean);
  return { dot, status };
}

function matchesHub(layout, key) {
  const k = String(key).trim().toLowerCase();
  return layout.hub_id.toLowerCase() === k || String(layout.name).trim().toLowerCase() === k;
}

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

const STYLE = `
  :host {
    --row-h: 56px;
    --face-w: 176px;
    --spine-w: 26px;
    --metal: var(--secondary-background-color, #e4e6e8);
    --metal-edge: var(--divider-color, #b8bcc0);
    --ink: var(--primary-text-color, #1c1c1c);
    --ink-dim: var(--secondary-text-color, #6b6f73);
  }
  .header { display: flex; align-items: center; gap: 8px;
            padding: 16px 16px 4px; font-size: 1.1rem; font-weight: 500; color: var(--ink); }
  .note { padding: 16px; color: var(--ink-dim); }

  .tabs {
    display: flex; gap: 4px; margin: 8px 16px 0; padding-top: 4px; overflow-x: auto; scrollbar-width: none;
    border-bottom: 1px solid var(--divider-color, #d0d3d6);
  }
  .tabs::-webkit-scrollbar { display: none; }
  .tab {
    flex: none; display: inline-flex; align-items: center; gap: 6px;
    padding: 8px 12px; margin-bottom: -1px; cursor: pointer;
    font: inherit; font-size: .9rem; color: var(--ink-dim);
    background: none; border: none; border-bottom: 2px solid transparent;
  }
  .tab:hover { color: var(--ink); }
  .tab[aria-selected="true"] {
    color: var(--primary-color, #03a9f4); border-bottom-color: var(--primary-color, #03a9f4); font-weight: 500;
  }
  .tab:focus-visible { outline: 2px solid var(--primary-color, #03a9f4); outline-offset: -2px; border-radius: 4px; }
  .dot { width: 8px; height: 8px; border-radius: 50%; }
  .dot.trip { background: var(--error-color, #db4437); }
  .dot.remote-off { background: #f08c00; } /* same amber as the OFF indicator */
  .enclosure {
    margin: 12px 16px 16px; padding: 12px;
    background: var(--metal); border: 2px solid var(--metal-edge); border-radius: 6px;
  }
  .grid {
    display: grid; row-gap: 4px;
    grid-template-columns: minmax(0, 1fr) var(--face-w) var(--spine-w) var(--face-w) minmax(0, 1fr);
  }
  .spine {
    display: flex; flex-direction: column; justify-content: center; align-items: center;
    font-size: .62rem; line-height: 1.1; color: var(--ink-dim); font-variant-numeric: tabular-nums;
  }
  .empty { border: 1px dashed var(--metal-edge); border-radius: 3px; opacity: .6; }

  .label { display: flex; align-items: center; min-width: 0; min-height: 0; overflow: hidden; padding: 0 8px; }
  .pop {
    position: fixed; z-index: 10; max-width: min(280px, calc(100vw - 16px));
    padding: 6px 10px; border-radius: 6px; pointer-events: none;
    background: var(--card-background-color, #fff); color: var(--ink);
    border: 1px solid var(--divider-color, #d0d3d6); box-shadow: 0 2px 8px rgba(0, 0, 0, .25);
    font-size: .85rem; line-height: 1.3; overflow-wrap: anywhere;
  }
  .label.left { justify-content: flex-end; text-align: right; }
  .label.right { justify-content: flex-start; text-align: left; }
  .nm { color: var(--ink); font-size: .85rem; font-weight: 500; line-height: 1.2;
        overflow-wrap: anywhere; overflow: hidden;
        display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: var(--lines, 3); line-clamp: var(--lines, 3); }
  .nm.unnamed { color: var(--ink-dim); font-weight: 400; }

  /* Breaker face: physical white plastic, so fixed colors regardless of theme. */
  .face {
    display: flex; flex-direction: column; justify-content: center;
    background: #f4f4f1; border: 1px solid #b9b9b3; border-radius: 3px; color: #3a3a37;
    overflow: hidden;
  }
  .face[data-breaker] { cursor: pointer; -webkit-tap-highlight-color: transparent; touch-action: manipulation; }
  .face[data-breaker]:hover { border-color: #7d7d77; }
  .face[data-breaker]:active { background: #e6e6e1; }
  .face:focus-visible { outline: 2px solid var(--primary-color, #03a9f4); outline-offset: 1px; }

  dialog {
    box-sizing: border-box; width: min(400px, calc(100vw - 32px)); padding: 0;
    border: none; border-radius: var(--ha-card-border-radius, 12px);
    background: var(--card-background-color, #fff); color: var(--ink);
    box-shadow: 0 8px 32px rgba(0, 0, 0, .4); font-size: .95rem; line-height: 1.45;
  }
  dialog::backdrop { background: rgba(0, 0, 0, .5); }
  dialog h2 { margin: 20px 24px 0; font-size: 1.2rem; font-weight: 500; line-height: 1.3; overflow-wrap: anywhere; }
  dialog p { margin: 12px 24px 0; }
  dialog .where { margin-top: 4px; font-size: .85rem; color: var(--ink-dim); }
  dialog .err { color: var(--error-color, #db4437); overflow-wrap: anywhere; }
  .actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; padding: 20px 16px 16px; }
  .actions button {
    min-height: 44px; padding: 0 18px; border: none; border-radius: 22px; cursor: pointer;
    font: inherit; font-weight: 500; background: none; color: var(--primary-color, #03a9f4);
  }
  .actions .cancel:hover { background: var(--secondary-background-color, #e4e6e8); }
  .actions .confirm { background: var(--primary-color, #03a9f4); color: var(--text-primary-color, #fff); }
  .actions .confirm.danger { background: #c62828; color: #fff; }
  .actions button:disabled { opacity: .6; cursor: default; }
  .actions button:focus-visible { outline: 2px solid var(--primary-color, #03a9f4); outline-offset: 2px; }

  .fc { display: flex; align-items: center; gap: 10px; padding: 0 10px; height: 100%; }
  /* Top of the face points to the middle of the panel. DOM order is top to bottom:
     switch, rating, indicators. */
  .face.left  .fc { flex-direction: row-reverse; }
  .face.right .fc { flex-direction: row; }

  /* 2-pole: the switch block is one pole wide and sits on the right half of the
     face as photographed. Rotated so the top faces the panel middle, that half is
     the lower row in the left column and the upper row in the right column. */
  .face.double .fc { height: var(--row-h); flex: none; }
  .face.double.left  { justify-content: flex-end; }
  .face.double.right { justify-content: flex-start; }

  .sw {
    display: flex; align-items: center; gap: 4px; align-self: stretch; margin: 7px 0;
    padding: 0 5px; background: #ebebe7; border: 1px solid #c4c4be; border-radius: 3px;
    font-size: .56rem; font-weight: 600; letter-spacing: .02em;
  }
  .face.left .sw { flex-direction: row-reverse; }
  .win { flex: none; width: 5px; height: 16px; border-radius: 1px; border: 1px solid #9a9a94; background: #fff; }
  .win.on { background: #2f9e44; border-color: #2b8a3e; }
  .win.tripped { background: #e03131; border-color: #c92a2a; }
  .win.off { background: #fff; }
  .win.none { background: #b4b4ae; border-color: #9a9a94; }

  .amp { flex: 1; text-align: center; font-size: 1rem; font-weight: 600; font-variant-numeric: tabular-nums; }
  /* Indicators run horizontally: AF nearest the switch, OFF farthest. DOM order is
     AF, GF, OFF, and the face direction mirrors it for the left column. */
  .ind { flex: none; display: flex; flex-direction: row; gap: 3px; }
  .face.left .ind { flex-direction: row-reverse; }
  .lt { width: 20px; display: flex; flex-direction: column; align-items: center; gap: 3px;
        font-size: .56rem; font-weight: 700; line-height: 1; }
  .lt.absent { visibility: hidden; }
  .led { display: block; width: 8px; height: 8px; border-radius: 1px; background: #2b2b29; }
  .led.on { background: #f08c00; } /* every lit indicator is amber */

  /* Narrower cards (tablets, phones, side-by-side columns). The breaker faces
     shrink in steps so the labels beside them keep a readable width; past the
     last step, cut-off labels still show their full name on hover or tap. */
  ha-card { container-type: inline-size; }

  /* Medium: OFF/ON beside the switch are written vertically, and the face tightens. */
  @container (max-width: 640px) {
    .grid { --face-w: 124px; }
    .sw .t { writing-mode: vertical-rl; text-orientation: upright; letter-spacing: -2px;
             font-size: .45rem; line-height: 1; }
    .sw { gap: 2px; padding: 0 3px; }
    .fc { gap: 6px; padding: 0 6px; }
    .lt { width: 15px; font-size: .5rem; }
    .ind { gap: 2px; }
  }

  /* Phone: indicators stack as a small column of light + letters, the rating
     shrinks, and the enclosure margins get thinner. */
  @container (max-width: 510px) {
    .tabs { margin: 4px 8px 0; }
    .tab { padding: 8px; }
    .enclosure { margin: 8px; padding: 6px; }
    .grid { --face-w: 80px; --spine-w: 20px; column-gap: 0; }
    .spine { font-size: .55rem; }
    .label { padding: 0 5px; }
    .nm { font-size: .75rem; }
    .fc { gap: 4px; padding: 0 4px; }
    .sw { padding: 0 2px; margin: 6px 0; }
    .amp { font-size: .8rem; }
    .ind, .face.left .ind { flex-direction: column; gap: 2px; }
    .lt { width: auto; flex-direction: row; gap: 2px; font-size: .45rem; }
    .face.left .lt { flex-direction: row-reverse; }
    .led { width: 6px; height: 6px; }
  }
`;

customElements.define("leviton-panel-card", LevitonPanelCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: "leviton-panel-card",
  name: "Leviton breaker panel",
  description:
    "Physical-style layout of your Leviton panels with breaker faces, positions and labels. Switch between panels with tabs.",
});

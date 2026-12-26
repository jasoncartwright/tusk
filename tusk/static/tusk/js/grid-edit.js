// Tusk: inline row editing in the table grid (a small island).
//
// Cells are edited in place and staged here; nothing reaches the database
// until the review dialog, which shows the exact SQL, is confirmed. The
// staged changes outlive paging and sorting (the grid region is swapped by
// htmx, this script's state is not), and are sent as JSON with any edit
// form ("changes"), so a row edited in the side form is saved together with
// the inline edits. The server rebuilds and checks everything.
//
// Keys: arrows move between cells, Enter or F2 edits (typing starts a fresh
// value), Enter commits (Ctrl/Cmd+Enter in a multi-line editor), Escape
// cancels, Tab commits and moves on. Delete sets NULL. Ctrl/Cmd+S reviews
// and saves.
(() => {
  "use strict";

  const DISPLAY_LIMIT = 300;
  const isMac = /Mac|iPhone|iPad/.test(navigator.userAgentData?.platform || navigator.platform || "");

  // key -> { set: {column: value|null}, was: {column: value|null} }
  const updates = new Map();
  const deletes = new Set();
  let columns = [];
  let editing = null; // { td, control, original, cancelled }

  const region = () => document.getElementById("grid-region");
  const editable = () => region()?.hasAttribute("data-editable");
  const bar = () => document.getElementById("edit-bar");
  const pending = () => updates.size + deletes.size;

  // Column facts ride on the region as JSON (htmx drops <script> elements
  // from swapped content, so json_script wouldn't survive paging).
  function readColumns(grid) {
    try {
      columns = JSON.parse(grid.dataset.columns || "[]");
    } catch {
      columns = [];
    }
  }

  // --- Values in cells ------------------------------------------------------

  const columnOf = (td) => columns[Number(td.dataset.c)];
  const keyOf = (td) => td.closest("tr")?.dataset.key;

  function domValue(td) {
    if (td.dataset.v !== undefined) return td.dataset.v;
    if (td.querySelector(":scope > .null")) return null;
    if (td.querySelector(":scope > .empty")) return "";
    return td.textContent;
  }

  function originalValue(td) {
    const staged = updates.get(keyOf(td));
    const name = columnOf(td).name;
    if (staged && name in staged.was) return staged.was[name];
    return domValue(td);
  }

  function currentValue(td) {
    const staged = updates.get(keyOf(td));
    const name = columnOf(td).name;
    if (staged && name in staged.set) return staged.set[name];
    return domValue(td);
  }

  function render(td, value) {
    const span = (cls, text) => {
      const el = document.createElement("span");
      el.className = cls;
      el.textContent = text;
      return el;
    };
    // A foreign key's link stays with the cell. CSS hides it while the value is
    // changed, because it still points at the original row.
    const link = td.querySelector(":scope > a.fk");
    if (value === null) td.replaceChildren(span("null", "NULL"));
    else if (value === "") td.replaceChildren(span("empty", "empty"));
    else td.replaceChildren(value.length > DISPLAY_LIMIT ? value.slice(0, DISPLAY_LIMIT - 1) + "…" : value);
    if (link) td.append(link);
    if (value !== null && value.length > DISPLAY_LIMIT) td.dataset.v = value;
    else delete td.dataset.v;
  }

  function stage(td, value) {
    const key = keyOf(td);
    const name = columnOf(td).name;
    const was = originalValue(td);
    let entry = updates.get(key);
    if (value === was) {
      if (entry) {
        delete entry.set[name];
        delete entry.was[name];
        if (!Object.keys(entry.set).length) updates.delete(key);
      }
      td.classList.remove("is-changed");
    } else {
      if (!entry) updates.set(key, (entry = { set: {}, was: {} }));
      if (!(name in entry.was)) entry.was[name] = was;
      entry.set[name] = value;
      td.classList.add("is-changed");
    }
    render(td, value);
    syncBar();
  }

  // Re-apply staged changes after the grid was swapped (paging, sorting).
  function restore(grid = region()) {
    if (!grid) return;
    const index = new Map(columns.map((c, i) => [c.name, i]));
    for (const tr of grid.querySelectorAll("tr[data-key]")) {
      const key = tr.dataset.key;
      if (deletes.has(key)) tr.classList.add("is-deleted");
      const entry = updates.get(key);
      if (!entry) continue;
      for (const [name, value] of Object.entries(entry.set)) {
        const td = tr.querySelector(`td[data-c="${index.get(name)}"]`);
        if (!td) continue;
        render(td, value);
        td.classList.add("is-changed");
      }
    }
  }

  // --- The pending-changes bar ------------------------------------------------

  function plural(n, one, many) {
    return `${n.toLocaleString()} ${n === 1 ? one : many}`;
  }

  function syncBar() {
    const form = bar();
    if (!form) return;
    const n = pending();
    form.hidden = n === 0;
    const parts = [];
    if (updates.size) parts.push(`${plural(updates.size, "row", "rows")} changed`);
    if (deletes.size) parts.push(`${plural(deletes.size, "row", "rows")} to delete`);
    form.querySelector("[data-edit-summary]").textContent = parts.join(", ");
  }

  function changesJson() {
    return JSON.stringify({
      update: [...updates].map(([key, e]) => ({ key, set: e.set, was: e.was })),
      delete: [...deletes],
    });
  }

  function clearStaged() {
    updates.clear();
    deletes.clear();
    syncBar();
  }

  // --- Focus and movement -------------------------------------------------

  // grid.js owns the active cell and the selection.
  function activate(td, focus = true) {
    window.Tusk?.grid?.activate(td, { focus });
  }
  const isActive = (td) => window.Tusk?.grid?.isActive(td) ?? false;

  // ``grid``: the new region. During an htmx swap the old one may still be
  // in the document, so look it up from the event, not by id.
  function initGrid(grid = region()) {
    editing = null;
    if (!grid?.hasAttribute("data-editable")) return;
    readColumns(grid);
    restore(grid);
  }

  function neighbour(td, dx, dy) {
    if (dx) {
      let next = dx > 0 ? td.nextElementSibling : td.previousElementSibling;
      while (next && !next.hasAttribute("data-c")) next = dx > 0 ? next.nextElementSibling : next.previousElementSibling;
      return next;
    }
    const tr = td.closest("tr");
    let row = dy > 0 ? tr.nextElementSibling : tr.previousElementSibling;
    if (!row) {
      const group = dy > 0 ? tr.parentElement.nextElementSibling : tr.parentElement.previousElementSibling;
      row = group && group.tagName === "TBODY" ? (dy > 0 ? group.firstElementChild : group.lastElementChild) : null;
    }
    return row?.querySelector(`td[data-c="${td.dataset.c}"]`) || null;
  }

  // --- The in-cell editor -----------------------------------------------------

  function canEdit(td) {
    const col = columnOf(td);
    return col && col.editable && !td.hasAttribute("data-trunc") && !td.closest("tr")?.classList.contains("is-deleted");
  }

  function makeControl(col, value) {
    const label = `New value for ${col.name}`;
    let control;
    if (col.kind === "bool" || col.kind === "enum") {
      control = document.createElement("select");
      const options = col.kind === "bool" ? ["true", "false"] : [...col.options];
      if (col.nullable || value === null) options.push(null);
      for (const opt of options) {
        const o = document.createElement("option");
        o.value = opt === null ? "\u0000null" : opt;
        o.textContent = opt === null ? "NULL" : opt;
        if (opt === value) o.selected = true;
        control.append(o);
      }
    } else if (col.kind === "json" || (value && (value.includes("\n") || value.length > 60))) {
      control = document.createElement("textarea");
      control.rows = Math.min(8, Math.max(3, (value || "").split("\n").length));
      control.value = value ?? "";
    } else {
      control = document.createElement("input");
      control.type = "text";
      control.value = value ?? "";
    }
    control.className = "cell-editor__control";
    control.setAttribute("aria-label", label);
    control.spellcheck = false;
    control.autocomplete = "off";
    return control;
  }

  function startEdit(td, typed) {
    if (editing || !canEdit(td)) return;
    const col = columnOf(td);
    const value = currentValue(td);
    const control = makeControl(col, typed !== undefined && col.kind !== "bool" && col.kind !== "enum" ? typed : value);
    const wrap = document.createElement("div");
    // Single-line values edit in place, exactly over the cell; multi-line
    // and JSON values get a larger floating editor with a Set NULL button.
    const inline = control.tagName !== "TEXTAREA";
    wrap.className = inline ? "cell-editor cell-editor--inline" : "cell-editor";
    wrap.append(control);
    if (!inline && col.nullable) {
      const nullButton = document.createElement("button");
      nullButton.type = "button";
      nullButton.className = "cell-editor__null";
      nullButton.textContent = "Set NULL";
      // Keep focus in the editor, so the click doesn't commit via blur first.
      nullButton.addEventListener("mousedown", (e) => e.preventDefault());
      nullButton.addEventListener("click", () => finishEdit(null));
      wrap.append(nullButton);
    }
    editing = { td, control, wrap, original: value };
    td.classList.add("is-editing");
    td.append(wrap);
    // Keep the editor inside the scroll area: open it leftwards near the edge.
    const scroller = td.closest(".grid-scroll");
    if (!inline && scroller && wrap.getBoundingClientRect().right > scroller.getBoundingClientRect().right) {
      wrap.classList.add("cell-editor--end");
    }
    control.focus();
    if (control.tagName !== "SELECT" && typed === undefined) control.select?.();
    control.addEventListener("blur", () => finishEdit(), { once: true });
  }

  function readControl(control) {
    if (control.tagName === "SELECT") return control.value === "\u0000null" ? null : control.value;
    return control.value;
  }

  // value: undefined reads the control; null sets NULL. cancel: keep as was.
  function finishEdit(value, { cancel = false, move = null } = {}) {
    if (!editing) return;
    const { td, control, wrap, original } = editing;
    editing = null;
    const next = cancel ? original : value === undefined ? readControl(control) : value;
    wrap.remove();
    td.classList.remove("is-editing");
    if (!cancel && next !== original) stage(td, next);
    else render(td, currentValue(td));
    const target = move ? neighbour(td, move[0], move[1]) || td : td;
    activate(target);
  }

  // --- Events ------------------------------------------------------------------

  document.addEventListener("dblclick", (event) => {
    if (!editable()) return;
    const td = event.target.closest(".grid tbody td[data-c]");
    if (td && !editing) startEdit(td);
  });

  document.addEventListener("keydown", (event) => {
    const mod = event.ctrlKey || event.metaKey;
    if (mod && (event.key === "s" || event.key === "S") && bar()) {
      event.preventDefault();
      saveShortcut();
      return;
    }
    if (!editable()) return;

    if (editing && editing.wrap.contains(event.target)) {
      const multi = editing.control.tagName === "TEXTAREA";
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        finishEdit(undefined, { cancel: true });
      } else if (event.key === "Enter" && (!multi || mod)) {
        event.preventDefault();
        finishEdit(undefined, { move: event.shiftKey ? [0, -1] : [0, 1] });
      } else if (event.key === "Tab") {
        event.preventDefault();
        finishEdit(undefined, { move: [event.shiftKey ? -1 : 1, 0] });
      }
      return;
    }

    const td = event.target.closest?.(".grid tbody td[data-c]");
    if (!td || !isActive(td)) return;
    if ((event.key === "Enter" && !mod) || event.key === "F2") {
      event.preventDefault();
      startEdit(td);
    } else if ((event.key === "Delete" || event.key === "Backspace") && !mod) {
      // Delete sets the selected nullable cells to NULL (staged).
      const cells = selection(td).filter(canSetNull);
      if (cells.length) {
        event.preventDefault();
        setNull(cells);
      }
    } else if (event.key.length === 1 && event.key !== " " && !mod && !event.altKey) {
      const kind = columnOf(td)?.kind;
      if (kind === "text" || kind === "date") {
        event.preventDefault();
        startEdit(td, event.key);
      }
    }
  });

  // --- Selection actions (paste, Set NULL, delete), used by grid.js too ------

  function selection(td) {
    const cells = window.Tusk?.grid?.selectedCells() || [];
    return cells.length ? cells.filter((c) => c.hasAttribute("data-c")) : [td];
  }

  const canSetNull = (td) => canEdit(td) && columnOf(td).nullable;

  function setNull(cells) {
    for (const td of cells) if (canSetNull(td)) stage(td, null);
  }

  function deleteRows(keys) {
    for (const key of keys) {
      deletes.add(key);
      updates.delete(key);
      const tr = region()?.querySelector(`tr[data-key="${CSS.escape(key)}"]`);
      tr?.classList.add("is-deleted");
    }
    restore();
    syncBar();
  }

  // Tab-separated text (as spreadsheets copy it) into the grid, staged.
  function parseTsv(text) {
    const rows = [];
    let row = [];
    let field = "";
    let quoted = false;
    for (let i = 0; i < text.length; i++) {
      const ch = text[i];
      if (quoted) {
        if (ch === '"' && text[i + 1] === '"') { field += '"'; i++; }
        else if (ch === '"') quoted = false;
        else field += ch;
      } else if (ch === '"' && field === "") quoted = true;
      else if (ch === "\t") { row.push(field); field = ""; }
      else if (ch === "\n" || ch === "\r") {
        if (ch === "\r" && text[i + 1] === "\n") i++;
        row.push(field); rows.push(row); row = []; field = "";
      } else field += ch;
    }
    if (field !== "" || row.length) { row.push(field); rows.push(row); }
    return rows;
  }

  function paste(td, text) {
    const grid = window.Tusk?.grid;
    const matrix = parseTsv(text);
    if (!matrix.length || !grid) return 0;
    const chosen = selection(td);
    let count = 0;
    if (matrix.length === 1 && matrix[0].length === 1 && chosen.length > 1) {
      // One value into a selection fills every selected cell.
      for (const cell of chosen) if (canEdit(cell)) { stage(cell, matrix[0][0]); count++; }
      return count;
    }
    const start = chosen[0] || td;
    matrix.forEach((values, dr) => {
      values.forEach((value, dc) => {
        const cell = grid.cellAt(start, dr, dc);
        if (cell?.hasAttribute("data-c") && canEdit(cell)) { stage(cell, value); count++; }
      });
    });
    return count;
  }

  document.addEventListener("paste", (event) => {
    if (!editable() || editing) return;
    const td = document.activeElement?.closest?.(".grid tbody td[data-c]");
    if (!td) return;
    const text = event.clipboardData?.getData("text/plain");
    if (!text) return;
    event.preventDefault();
    const count = paste(td, text.replace(/\r?\n$/, ""));
    const status = document.getElementById("edit-status");
    if (status) status.textContent = count ? `Pasted into ${count.toLocaleString()} ${count === 1 ? "cell" : "cells"}. Review before saving.` : "Nothing here can be pasted into.";
  });

  window.Tusk = window.Tusk || {};
  window.Tusk.gridEdit = {
    active: () => editable(),
    canSetNull: (td) => td.hasAttribute("data-c") && canSetNull(td),
    setNull,
    deleteRows,
  };

  function saveShortcut() {
    const dialog = document.getElementById("edit-dialog");
    if (dialog?.open) {
      dialog.querySelector("form[data-save-form]")?.requestSubmit();
      return;
    }
    const side = document.getElementById("row-detail");
    const sideForm = side?.open ? side.querySelector("form[data-edit-form]") : null;
    if (sideForm) {
      sideForm.requestSubmit();
      return;
    }
    if (editing) finishEdit();
    if (pending()) bar().requestSubmit();
  }

  // Stage deletes from the selection menu instead of posting them.
  document.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-stage-delete]");
    if (!button) return;
    event.preventDefault();
    const boxes = [...button.form.querySelectorAll('input[name="key"]:checked')]
      .concat([...document.querySelectorAll('input[name="key"][form="selection-form"]:checked')]);
    const status = button.form.querySelector("[role=status]");
    button.closest("[popover]")?.hidePopover();
    if (!boxes.length) {
      if (status) status.textContent = "Select some rows first.";
      return;
    }
    for (const box of new Set(boxes)) {
      deletes.add(box.value);
      updates.delete(box.value);
      box.checked = false;
      box.closest("tr")?.classList.add("is-deleted");
    }
    const all = document.querySelector("input[data-select-all]");
    if (all) all.checked = false;
    restore();
    syncBar();
  });

  document.addEventListener("click", (event) => {
    if (!event.target.closest("[data-edit-discard]")) return;
    clearStaged();
    htmx.trigger(document.body, "tusk:refresh");
  });

  // Send the staged changes with every edit form (the bar, the row form).
  document.addEventListener("htmx:configRequest", (event) => {
    const form = event.detail.elt.closest?.("form[data-edit-form]");
    if (!form) return;
    if (editing) finishEdit();
    event.detail.parameters.changes = changesJson();
  });

  document.body.addEventListener("tusk:saved", (event) => {
    clearStaged();
    for (const id of ["row-detail"]) document.getElementById(id)?.close();
    const status = document.getElementById("edit-status");
    if (status) status.textContent = event.detail?.message || "Saved.";
  });

  // A new grid region (paging, sorting, filters, after a save). An outerHTML
  // swap settles on the detached old element, so listen for the new one.
  document.addEventListener("htmx:load", (event) => {
    if (event.target.id === "grid-region") initGrid(event.target);
  });

  window.addEventListener("beforeunload", (event) => {
    if (pending()) event.preventDefault();
  });

  // In the row form, typing in a value switches its "Default/NULL" choice to "Value".
  document.addEventListener("input", (event) => {
    const field = event.target.closest("[data-row-field]");
    if (!field || event.target.matches("[data-mode]")) return;
    const mode = field.querySelector("select[data-mode]");
    if (mode && mode.value !== "value") mode.value = "value";
  });

  for (const kbd of document.querySelectorAll("[data-mod-key]")) kbd.textContent = isMac ? "⌘S" : "Ctrl S";
  initGrid();
  syncBar();
})();

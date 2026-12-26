// Tusk: spreadsheet-style selection, keyboard, copy and right-click menus
// for every data grid (the table browser and SQL results).
//
// One rectangular selection at a time: click selects a cell, Shift-click,
// Shift+arrows or a drag extend it, clicking a row number selects rows, and
// Cmd/Ctrl+A selects everything. Cmd/Ctrl+C copies the selection as TSV
// (Alt adds a header row), Space shows the row's details, and right-click
// opens a menu. Editing (Enter, typing, paste, Delete) lives in
// grid-edit.js, which registers itself as Tusk.gridEdit.
//
// Without this file the grid still works: checkboxes select rows and the
// row number opens the row's details.
(() => {
  "use strict";

  const Tusk = (window.Tusk ||= {});
  const isMac = /Mac|iPhone|iPad/.test(navigator.userAgentData?.platform || navigator.platform || "");
  const DATA_CELL = "td:not(.grid__ctl):not(.grid__empty)";

  let table = null; // the grid holding the selection
  let rows = []; // its rows, each an array of data cells
  let anchor = null; // { r, c }: where the selection started
  let head = null; // { r, c }: the active cell, the other corner
  let selected = []; // cells currently marked .is-selected
  let dragging = false;
  let everything = false; // Cmd+A: the whole grid, whatever the active cell

  // --- Geometry -------------------------------------------------------------

  function load(grid) {
    if (table === grid) return;
    table = grid;
    rows = [];
    for (const tr of grid.tBodies.length ? grid.querySelectorAll("tbody tr") : []) {
      const cells = [...tr.querySelectorAll(`:scope > ${DATA_CELL}`)];
      if (cells.length) rows.push(cells);
    }
    for (const [r, cells] of rows.entries()) {
      cells.forEach((td, c) => { td.dataset.r = r; td.dataset.col = c; });
      // One Tab stop for the whole grid: Cmd/Ctrl+Return follows the link.
      for (const td of cells) {
        const link = td.querySelector(":scope > a.fk");
        if (link) link.tabIndex = -1;
      }
    }
    grid.classList.add("grid--js");
    anchor = head = null;
    everything = false;
    selected = [];
  }

  const pos = (td) => ({ r: Number(td.dataset.r), c: Number(td.dataset.col) });
  const cellAt = (r, c) => rows[r]?.[c] || null;
  const lastCol = () => (rows[0]?.length || 1) - 1;
  const gridOf = (el) => el?.closest?.("table.grid");
  const isBrowse = () => table && !table.classList.contains("grid--result");

  function range() {
    if (!anchor || !head) return null;
    if (everything) return { r0: 0, r1: rows.length - 1, c0: 0, c1: lastCol() };
    return {
      r0: Math.min(anchor.r, head.r), r1: Math.max(anchor.r, head.r),
      c0: Math.min(anchor.c, head.c), c1: Math.max(anchor.c, head.c),
    };
  }

  function selectedCells() {
    const box = range();
    if (!box) return [];
    const out = [];
    for (let r = box.r0; r <= box.r1; r++) {
      for (let c = box.c0; c <= box.c1; c++) out.push(cellAt(r, c));
    }
    return out.filter(Boolean);
  }

  function selectedRows() {
    const box = range();
    if (!box) return [];
    return rows.slice(box.r0, box.r1 + 1).map((cells) => cells[0].closest("tr"));
  }

  // --- Selection --------------------------------------------------------------

  function paint() {
    for (const td of selected) td.classList.remove("is-selected");
    for (const tr of table?.querySelectorAll("tr.is-row-selected") || []) tr.classList.remove("is-row-selected");
    selected = selectedCells();
    const many = selected.length > 1;
    if (many) for (const td of selected) td.classList.add("is-selected");
    const box = range();
    const whole = box && box.c0 === 0 && box.c1 === lastCol();
    // Whole rows check their (hidden) selection boxes, so the toolbar's
    // "Selected rows" menu and the server's export see the same rows.
    for (const box2 of table?.querySelectorAll('input[name="key"]') || []) box2.checked = false;
    if (whole) {
      for (const tr of selectedRows()) {
        tr.classList.add("is-row-selected");
        const check = tr.querySelector('input[name="key"]');
        if (check) check.checked = true;
      }
    }
    const status = document.getElementById("selection-status");
    if (status) {
      const n = whole ? box.r1 - box.r0 + 1 : 0;
      status.textContent = whole ? `${n.toLocaleString()} ${n === 1 ? "row" : "rows"} selected`
        : many ? `${selected.length.toLocaleString()} cells selected` : "";
    }
  }

  function activate(td, { extend = false, focus = true } = {}) {
    const grid = gridOf(td);
    if (!grid) return;
    load(grid);
    const p = pos(td);
    const previous = head && cellAt(head.r, head.c);
    if (previous && previous !== td) {
      previous.classList.remove("is-active");
      previous.removeAttribute("tabindex");
    }
    head = p;
    everything = false;
    if (!extend || !anchor) anchor = p;
    td.classList.add("is-active");
    td.tabIndex = 0;
    if (focus) {
      td.focus({ preventScroll: true });
      td.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
    paint();
  }

  function selectBox(r0, c0, r1, c1) {
    activate(cellAt(r0, c0));
    anchor = { r: r1, c: c1 };
    paint();
  }

  function selectAll() {
    if (!rows.length) return;
    if (!head) activate(cellAt(0, 0));
    everything = true;
    paint();
  }

  // --- Values and copy ----------------------------------------------------------

  function cellValue(td) {
    if (td.dataset.v !== undefined) return td.dataset.v;
    if (td.querySelector(":scope > .null")) return null;
    if (td.querySelector(":scope > .empty")) return "";
    return td.textContent;
  }

  const isCut = (td) => td.hasAttribute("data-trunc") || td.hasAttribute("data-truncated");

  function headerNames(c0, c1) {
    const ths = [...(table?.tHead?.rows[0]?.cells || [])].filter((th) => !th.classList.contains("grid__ctl"));
    return ths.slice(c0, c1 + 1).map((th) => th.querySelector(".col-name")?.textContent.trim() || th.textContent.trim());
  }

  // Tab-separated, quoting values with tabs, newlines or quotes (as
  // spreadsheets do). NULL copies as an empty value.
  function tsvField(value) {
    if (value === null) return "";
    return /[\t\n\r"]/.test(value) ? `"${value.replaceAll('"', '""')}"` : value;
  }

  function selectionText(withHeaders) {
    const box = range();
    if (!box) return { text: "", cut: false };
    const lines = [];
    let cut = false;
    if (withHeaders) lines.push(headerNames(box.c0, box.c1).map(tsvField).join("\t"));
    for (let r = box.r0; r <= box.r1; r++) {
      const fields = [];
      for (let c = box.c0; c <= box.c1; c++) {
        const td = cellAt(r, c);
        cut ||= isCut(td);
        fields.push(tsvField(cellValue(td)));
      }
      lines.push(fields.join("\t"));
    }
    return { text: lines.join("\n"), cut };
  }

  function announce(message) {
    const status = document.getElementById("copy-status") || document.getElementById("selection-status");
    if (status) status.textContent = message;
  }

  function copied(cut) {
    const n = selected.length || 1;
    announce(cut
      ? "Copied. Some long values were cut short; use Selected rows › Copy for full values."
      : `Copied ${n.toLocaleString()} ${n === 1 ? "cell" : "cells"}.`);
  }

  function copySelection(withHeaders) {
    const { text, cut } = selectionText(withHeaders);
    if (!text && !range()) return;
    navigator.clipboard?.writeText(text).then(() => copied(cut), () => announce("Couldn't copy."));
  }

  // --- Foreign keys --------------------------------------------------------------

  // The link to the row a cell refers to. Not while the cell has a staged
  // change: the link still points at the original value.
  function followLink(td) {
    return td.classList.contains("is-changed") ? null : td.querySelector(":scope > a.fk");
  }

  // Leaving through a link notes the cell and scroll position in this history
  // entry, so going back lands where you were.
  document.addEventListener("click", (event) => {
    const link = event.target.closest?.(".grid a.fk");
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey) return;
    const scroller = link.closest(".grid-scroll");
    const place = { ...pos(link.closest("td")), top: scroller.scrollTop, left: scroller.scrollLeft };
    history.replaceState({ ...history.state, tuskGrid: place }, "");
  });

  function returnToPlace() {
    const place = history.state?.tuskGrid;
    if (!place || performance.getEntriesByType("navigation")[0]?.type !== "back_forward") return;
    const td = cellAt(place.r, place.c);
    if (!td) return;
    td.closest(".grid-scroll").scrollTo(place.left, place.top);
    activate(td);
  }

  // --- Opening a row's details (Quick Look) -------------------------------------

  function openDetails(td) {
    const button = td.closest("tr")?.querySelector(".rownum");
    if (!button) return;
    button.dataset.open = "1";
    button.click();
  }

  // --- Mouse ------------------------------------------------------------------------

  document.addEventListener("mousedown", (event) => {
    if (event.button !== 0) return;
    const td = event.target.closest?.(DATA_CELL);
    if (!td || !gridOf(td) || td.classList.contains("is-editing")) return;
    if (event.target.closest("a.fk")) return; // a link, not a selection
    load(gridOf(td));
    if (event.detail > 1) return; // a double click edits (grid-edit.js)
    event.preventDefault(); // no text selection; focus is set by activate()
    activate(td, { extend: event.shiftKey });
    dragging = true;
  });

  document.addEventListener("mouseover", (event) => {
    if (!dragging) return;
    const td = event.target.closest?.(DATA_CELL);
    if (td && gridOf(td) === table) activate(td, { extend: true, focus: false });
  });

  document.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    const td = head && cellAt(head.r, head.c);
    td?.focus({ preventScroll: true });
  });

  // Row numbers select rows; a double click (or Space) opens the details.
  document.addEventListener("click", (event) => {
    const num = event.target.closest?.(".grid .grid__rownum");
    if (!num || num.closest("thead")) return;
    const button = num.querySelector(".rownum") || (num.classList.contains("rownum") ? num : null);
    const target = event.target.closest(".rownum");
    if (target?.dataset.open) {
      delete target.dataset.open;
      return; // let htmx open the details
    }
    event.preventDefault();
    event.stopImmediatePropagation();
    const tr = num.closest("tr");
    const cells = tr.querySelectorAll(`:scope > ${DATA_CELL}`);
    if (!cells.length) return;
    load(gridOf(tr));
    const r = pos(cells[0]).r;
    // The anchor sits at the far end of the row, so the active cell can stay
    // in the first column (no sideways scroll).
    const from = event.shiftKey && anchor ? anchor.r : r;
    anchor = { r: from, c: lastCol() };
    activate(cellAt(r, 0), { extend: true });
    if (event.detail === 2 && button) openDetails(cells[0]);
  }, true);

  // The "#" header selects everything.
  document.addEventListener("click", (event) => {
    const th = event.target.closest?.(".grid thead .grid__rownum");
    if (!th) return;
    const grid = gridOf(th);
    load(grid);
    selectAll();
  });

  // --- Keyboard ----------------------------------------------------------------------

  function pageRows() {
    const scroller = table?.closest(".grid-scroll");
    const rowHeight = rows[0]?.[0]?.offsetHeight || 21;
    return Math.max(1, Math.floor((scroller?.clientHeight || 400) / rowHeight) - 2);
  }

  document.addEventListener("keydown", (event) => {
    const td = event.target.closest?.(DATA_CELL);
    if (!td || !gridOf(td) || td.classList.contains("is-editing")) return;
    load(gridOf(td));
    if (!head) activate(td, { focus: false });
    const mod = isMac ? event.metaKey : event.ctrlKey;
    const { r, c } = head;
    let to = null;
    switch (event.key) {
      case "ArrowUp": to = mod ? { r: 0, c } : { r: r - 1, c }; break;
      case "ArrowDown": to = mod ? { r: rows.length - 1, c } : { r: r + 1, c }; break;
      case "ArrowLeft": to = mod ? { r, c: 0 } : { r, c: c - 1 }; break;
      case "ArrowRight": to = mod ? { r, c: lastCol() } : { r, c: c + 1 }; break;
      case "Home": to = mod ? { r: 0, c: 0 } : { r, c: 0 }; break;
      case "End": to = mod ? { r: rows.length - 1, c: lastCol() } : { r, c: lastCol() }; break;
      case "PageUp": to = { r: r - pageRows(), c }; break;
      case "PageDown": to = { r: r + pageRows(), c }; break;
      case "Escape":
        if (range() && selected.length > 1) {
          event.preventDefault();
          anchor = { ...head };
          everything = false;
          paint();
        }
        return;
      case " ":
        if (!event.shiftKey && !mod) {
          event.preventDefault();
          // Quick Look: the row's details, or a result cell's full value.
          if (isBrowse()) openDetails(td);
          else td.dispatchEvent(new MouseEvent("dblclick", { bubbles: true }));
        }
        return;
      case "Enter":
        if (mod && !event.shiftKey && !event.altKey) {
          const link = followLink(td);
          if (link) { event.preventDefault(); link.click(); }
        }
        return;
      case "a": case "A":
        if (mod && !event.shiftKey && !event.altKey) {
          event.preventDefault();
          selectAll();
        }
        return;
      case "c": case "C": case "ç":
        if (mod && event.altKey) {
          event.preventDefault();
          copySelection(true);
        }
        return;
      default:
        return;
    }
    event.preventDefault();
    to.r = Math.max(0, Math.min(rows.length - 1, to.r));
    to.c = Math.max(0, Math.min(lastCol(), to.c));
    activate(cellAt(to.r, to.c), { extend: event.shiftKey });
  });

  // Cmd/Ctrl+C anywhere in a grid copies its selection (not page text).
  document.addEventListener("copy", (event) => {
    const td = document.activeElement?.closest?.(DATA_CELL);
    if (!td || gridOf(td) !== table || td.classList.contains("is-editing")) return;
    const { text, cut } = selectionText(false);
    event.clipboardData.setData("text/plain", text);
    event.preventDefault();
    copied(cut);
  });

  // --- Right-click menus ----------------------------------------------------------

  const quoteValue = (v) => (v.length > 24 ? `${v.slice(0, 23)}…` : v);

  function filterUrl(c, op, value) {
    const form = table?.closest("#grid-region")?.querySelector("form.filter-bar");
    if (!form) return "";
    const url = new URL(form.action, location.href);
    for (const name of ["db", "schema", "table", "size"]) {
      const field = form.elements[name];
      if (field?.value) url.searchParams.set(name, field.value);
    }
    url.searchParams.set("col", headerNames(c, c)[0]);
    url.searchParams.set("op", op);
    if (value !== undefined) url.searchParams.set("val", value);
    return url.pathname + url.search;
  }

  function sortUrl(c, descending) {
    const link = [...(table?.tHead?.rows[0]?.cells || [])]
      .filter((th) => !th.classList.contains("grid__ctl"))[c]?.querySelector("a.sort-link");
    if (!link) return "";
    const url = new URL(link.href);
    for (const name of ["after", "before", "offset"]) url.searchParams.delete(name);
    url.searchParams.set("sort", headerNames(c, c)[0]);
    if (descending) url.searchParams.set("desc", "1");
    else url.searchParams.delete("desc");
    return url.pathname + url.search;
  }

  // Follow a link inside the grid region, so htmx swaps it like any other.
  function goTo(href) {
    const region = document.getElementById("grid-region");
    if (!href) return;
    if (!region || !window.htmx) {
      location.href = href;
      return;
    }
    const a = document.createElement("a");
    a.href = href;
    a.hidden = true;
    region.append(a);
    htmx.process(a);
    a.click();
    a.remove();
  }

  function cellMenu(td) {
    const edit = Tusk.gridEdit?.active() ? Tusk.gridEdit : null;
    const cells = selectedCells();
    const box = range();
    const single = cells.length === 1;
    const value = cellValue(td);
    const c = pos(td).c;
    const name = headerNames(c, c)[0];
    const items = [
      { label: "Copy", shortcut: isMac ? "⌘C" : "Ctrl+C", action: () => copySelection(false) },
      { label: "Copy with column names", shortcut: isMac ? "⌥⌘C" : "Ctrl+Alt+C", action: () => copySelection(true) },
    ];
    const follow = single && followLink(td);
    if (follow) {
      items.unshift({
        label: follow.getAttribute("aria-label"),
        shortcut: isMac ? "⌘↩" : "Ctrl+Return",
        action: () => follow.click(),
      }, "-");
    }
    const rowsInBox = selectedRows();
    const keyed = rowsInBox.filter((tr) => tr.querySelector('input[name="key"]'));
    if (isBrowse() && keyed.length && document.querySelector("button[data-copy-format=sql]")) {
      items.push({
        label: keyed.length === 1 ? "Copy row as INSERT" : `Copy ${keyed.length} rows as INSERT`,
        action: () => {
          for (const box2 of table.querySelectorAll('input[name="key"]')) box2.checked = false;
          for (const tr of keyed) tr.querySelector('input[name="key"]').checked = true;
          document.querySelector("button[data-copy-format=sql]").click();
          paint();
        },
      });
    }
    if (edit) {
      const nullable = cells.filter((cell) => edit.canSetNull(cell));
      items.push("-");
      items.push({
        label: single ? "Set to NULL" : `Set ${nullable.length.toLocaleString()} cells to NULL`,
        shortcut: "⌫",
        disabled: !nullable.length,
        action: () => edit.setNull(nullable),
      });
      const keys = rowsInBox.map((tr) => tr.dataset.key).filter(Boolean);
      items.push({
        label: keys.length === 1 ? "Delete row…" : `Delete ${keys.length.toLocaleString()} rows…`,
        danger: true,
        disabled: !keys.length,
        action: () => edit.deleteRows(keys),
      });
    }
    if (isBrowse() && single && name) {
      items.push("-");
      if (value === null) {
        items.push({ label: `Show rows where ${name} is NULL`, action: () => goTo(filterUrl(c, "null")) });
        items.push({ label: `Hide rows where ${name} is NULL`, action: () => goTo(filterUrl(c, "not_null")) });
      } else if (!isCut(td) && value.length <= 300) {
        items.push({ label: `Show rows where ${name} = “${quoteValue(value)}”`, action: () => goTo(filterUrl(c, "eq", value)) });
        items.push({ label: `Hide rows where ${name} = “${quoteValue(value)}”`, action: () => goTo(filterUrl(c, "ne", value)) });
      }
      items.push("-");
      items.push({ label: `Sort by ${name}, ascending`, action: () => goTo(sortUrl(c, false)) });
      items.push({ label: `Sort by ${name}, descending`, action: () => goTo(sortUrl(c, true)) });
    }
    if (isBrowse() && box && box.r0 === box.r1 && td.closest("tr").querySelector(".rownum")) {
      items.push("-");
      items.push({ label: "Show row details", shortcut: "Space", action: () => openDetails(td) });
    }
    return items;
  }

  function headerMenu(th) {
    const grid = gridOf(th);
    load(grid);
    const ths = [...grid.tHead.rows[0].cells].filter((cell) => !cell.classList.contains("grid__ctl"));
    const c = ths.indexOf(th);
    const name = headerNames(c, c)[0];
    const items = [
      { label: "Copy column name", action: () => navigator.clipboard?.writeText(name) },
      {
        label: "Select column",
        disabled: !rows.length,
        action: () => selectBox(0, c, rows.length - 1, c),
      },
    ];
    if (isBrowse()) {
      items.push("-");
      items.push({ label: "Sort ascending", action: () => goTo(sortUrl(c, false)) });
      items.push({ label: "Sort descending", action: () => goTo(sortUrl(c, true)) });
      items.push({
        label: `Filter by ${name}…`,
        action: () => {
          const form = grid.closest("#grid-region")?.querySelector("form.filter-bar");
          const select = form?.querySelector('select[name="col"]');
          if (!select) return;
          select.value = name;
          form.querySelector('input[name="val"]')?.focus();
        },
      });
    }
    return items;
  }

  document.addEventListener("contextmenu", (event) => {
    if (event.shiftKey || !Tusk.menu) return; // Shift keeps the browser's menu
    const td = event.target.closest?.(DATA_CELL);
    const th = event.target.closest?.(".grid thead th:not(.grid__ctl)");
    if (td && gridOf(td) && !td.classList.contains("is-editing")) {
      event.preventDefault();
      load(gridOf(td));
      const inside = selectedCells().includes(td);
      if (!inside) activate(td);
      Tusk.menu.open(cellMenu(td), { x: event.clientX, y: event.clientY, returnTo: td });
    } else if (th) {
      event.preventDefault();
      Tusk.menu.open(headerMenu(th), { x: event.clientX, y: event.clientY, returnTo: th.querySelector("a") || th });
    }
  });

  // The keyboard's menu key, or Shift+F10, opens the menu for the active cell.
  document.addEventListener("keydown", (event) => {
    if (!(event.key === "ContextMenu" || (event.key === "F10" && event.shiftKey))) return;
    const td = event.target.closest?.(DATA_CELL);
    if (!td || !gridOf(td) || !Tusk.menu) return;
    event.preventDefault();
    const rect = td.getBoundingClientRect();
    Tusk.menu.open(cellMenu(td), { x: rect.left + 8, y: rect.bottom, returnTo: td });
  });

  // --- New grids (page load, paging, sorting, a new query result) ------------------

  function init(root) {
    const grids = root.matches?.("table.grid") ? [root] : [...(root.querySelectorAll?.("table.grid") || [])];
    if (!grids.length) return;
    const hadFocus = table && table.contains(document.activeElement);
    const grid = grids[0];
    table = null;
    load(grid);
    const first = cellAt(0, 0);
    if (first) activate(first, { focus: hadFocus });
  }

  document.addEventListener("htmx:load", (event) => init(event.target));
  init(document);
  returnToPlace();

  Tusk.grid = {
    activate: (td, options) => activate(td, options),
    isActive: (td) => !!head && cellAt(head.r, head.c) === td,
    selectedCells,
    selectedRows,
    cellAt: (td, dr, dc) => {
      const p = pos(td);
      return cellAt(p.r + dr, p.c + dc);
    },
    repaint: () => paint(),
  };
})();

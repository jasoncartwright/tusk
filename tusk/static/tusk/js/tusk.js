// Tusk: small progressive enhancements on top of server-rendered pages.
// Without this file everything still works, except that the row detail
// opens only after a full reload and "copy" buttons download a file instead.
(() => {
  "use strict";

  // Invoker commands (command / commandfor) for browsers that lack them.
  if (!("command" in HTMLButtonElement.prototype)) {
    document.addEventListener("click", (event) => {
      const button = event.target.closest("button[commandfor]");
      if (!button) return;
      const target = document.getElementById(button.getAttribute("commandfor"));
      if (!(target instanceof HTMLDialogElement)) return;
      const command = button.getAttribute("command");
      if (command === "show-modal" && !target.open) target.showModal();
      else if (command === "close") target.close();
    });
  }

  // Open a dialog once htmx has loaded content into it (the row detail).
  // Dialogs marked data-autoshow arrive already open (so they show without
  // JavaScript); reopen them as modals.
  const autoshow = (root) => {
    for (const dialog of root.querySelectorAll("dialog[data-autoshow]")) {
      if (!dialog.isConnected) continue;
      dialog.close();
      dialog.showModal();
    }
  };
  autoshow(document);
  document.addEventListener("htmx:afterSwap", (event) => {
    const target = event.detail.target;
    if (target instanceof HTMLDialogElement && !target.open) target.showModal();
    autoshow(target);
  });

  // Busy feedback: after 150 ms, show the progress line and progress cursor
  // (CSS keys off :root.is-busy). Covers htmx requests and full page loads;
  // background requests (the row count) are marked data-background.
  const root = document.documentElement;
  let inFlight = 0;
  let busyTimer = 0;
  const busy = (on) => {
    if (on) {
      if (!busyTimer && !root.classList.contains("is-busy")) {
        busyTimer = setTimeout(() => { busyTimer = 0; root.classList.add("is-busy"); }, 150);
      }
    } else {
      clearTimeout(busyTimer);
      busyTimer = 0;
      root.classList.remove("is-busy");
    }
  };
  const quiet = (event) => event.detail?.elt?.closest?.("[data-background]");
  document.addEventListener("htmx:beforeRequest", (event) => {
    if (quiet(event)) return;
    inFlight += 1;
    busy(true);
  });
  document.addEventListener("htmx:afterRequest", (event) => {
    if (quiet(event)) return;
    inFlight = Math.max(0, inFlight - 1);
    if (!inFlight) busy(false);
  });
  document.addEventListener("click", (event) => {
    const link = event.target.closest?.("a[href]");
    if (!link || event.defaultPrevented || event.button !== 0) return;
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (link.target || link.hasAttribute("download") || link.origin !== location.origin) return;
    if (link.closest("[hx-boost]")?.getAttribute("hx-boost") === "true" || link.hasAttribute("hx-get")) return;
    if (link.hash && link.pathname === location.pathname && link.search === location.search) return;
    busy(true);
  });
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!event.defaultPrevented && !form.hasAttribute("hx-post") && !form.hasAttribute("hx-get")
        && !form.closest("[hx-boost=true]") && form.method !== "dialog") busy(true);
  });
  window.addEventListener("pageshow", () => { inFlight = 0; busy(false); });

  // "Back to <table>", after following a foreign key. If the page before this
  // one is that table, really go back, to the same cell and scroll position
  // (grid.js). Otherwise (a new tab, or after paging here) the link opens it.
  let moved = false;
  document.addEventListener("htmx:pushedIntoHistory", () => { moved = true; });
  document.addEventListener("click", (event) => {
    const link = event.target.closest?.("a[data-back]");
    if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (moved || history.length < 2 || !document.referrer) return;
    const from = new URL(document.referrer);
    const to = new URL(link.href);
    const same = (name) => from.searchParams.get(name) === to.searchParams.get(name);
    if (from.origin !== to.origin || from.pathname !== to.pathname || !same("schema") || !same("table")) return;
    event.preventDefault();
    history.back();
  });

  // Shift-click in a grid would otherwise select page text across rows.
  document.addEventListener("mousedown", (event) => {
    if (event.shiftKey && event.target.closest?.(".grid tbody td")) event.preventDefault();
  });

  // "Select all rows on this page".
  const syncSelectAll = (root) => {
    for (const box of root.querySelectorAll("input[data-select-all]")) box.hidden = false;
  };
  syncSelectAll(document);
  document.addEventListener("htmx:afterSettle", (event) => syncSelectAll(event.detail.elt));
  document.addEventListener("change", (event) => {
    const all = event.target.closest("input[data-select-all]");
    if (!all) return;
    const table = all.closest("table");
    for (const box of table.querySelectorAll('input[name="key"]')) box.checked = all.checked;
  });

  // Copy buttons for a block of text (the DDL pages).
  for (const button of document.querySelectorAll("button[data-copy-text]")) {
    if (!navigator.clipboard) break;
    button.hidden = false;
    button.addEventListener("click", () => {
      const status = button.nextElementSibling;
      navigator.clipboard.writeText(document.getElementById(button.dataset.copyText).textContent).then(
        () => { status.textContent = "Copied."; },
        () => { status.textContent = "Couldn't copy."; },
      );
    });
  }

  // Copy selected rows to the clipboard. The buttons are ordinary submit
  // buttons, so without JavaScript they download the same text instead.
  document.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-copy-format]");
    if (!button || !navigator.clipboard) return;
    event.preventDefault();
    const form = button.form;
    const status = form.querySelector("[role=status]");
    const data = new FormData(form);
    const count = data.getAll("key").length;
    if (!count) {
      status.textContent = "Select some rows first.";
      return;
    }
    data.set("format", button.dataset.copyFormat);
    button.closest("[popover]")?.hidePopover();
    const text = fetch(form.action, { method: "POST", body: data, credentials: "same-origin" })
      .then((response) => {
        if (!response.ok) throw new Error(String(response.status));
        return response.text();
      });
    // Safari needs the clipboard write to start inside the click, with a
    // promise for its contents; other browsers accept either form.
    const write = typeof ClipboardItem === "function"
      ? navigator.clipboard.write([
          new ClipboardItem({ "text/plain": text.then((t) => new Blob([t], { type: "text/plain" })) }),
        ])
      : text.then((t) => navigator.clipboard.writeText(t));
    write.then(
      () => { status.textContent = `Copied ${count} ${count === 1 ? "row" : "rows"}.`; },
      () => { status.textContent = "Couldn't copy. Try the download instead."; },
    );
  });

  // --- Right-click menus (Tusk.menu) ------------------------------------------
  // One popover, filled on demand: items are {label, shortcut, action,
  // disabled, danger} or "-" for a separator. Arrow keys move, Return
  // chooses, Escape or a click outside closes and focus goes back.
  const Tusk = (window.Tusk ||= {});
  let menu = null;
  let returnTo = null;

  function menuElement() {
    if (menu) return menu;
    menu = document.createElement("div");
    menu.id = "context-menu";
    menu.className = "menu menu--context";
    menu.setAttribute("popover", "auto");
    menu.setAttribute("role", "menu");
    menu.addEventListener("toggle", (event) => {
      if (event.newState === "closed" && returnTo?.isConnected) returnTo.focus({ preventScroll: true });
    });
    menu.addEventListener("keydown", (event) => {
      const items = [...menu.querySelectorAll("[role=menuitem]:not(:disabled)")];
      const at = items.indexOf(document.activeElement);
      let next = null;
      if (event.key === "ArrowDown") next = items[(at + 1) % items.length];
      else if (event.key === "ArrowUp") next = items[(at - 1 + items.length) % items.length];
      else if (event.key === "Home") next = items[0];
      else if (event.key === "End") next = items[items.length - 1];
      else if (event.key === "Tab") { event.preventDefault(); menu.hidePopover(); return; }
      else if (event.key.length === 1 && /\S/.test(event.key)) {
        const key = event.key.toLowerCase();
        const after = [...items.slice(at + 1), ...items.slice(0, at + 1)];
        next = after.find((item) => item.dataset.label.toLowerCase().startsWith(key));
      }
      if (next) { event.preventDefault(); next.focus(); }
    });
    document.body.append(menu);
    return menu;
  }

  Tusk.menu = {
    open(items, { x, y, returnTo: back } = {}) {
      const el = menuElement();
      if (el.matches(":popover-open")) el.hidePopover();
      returnTo = back || document.activeElement;
      el.replaceChildren();
      let lastWasSeparator = true;
      for (const item of items) {
        if (item === "-") {
          if (!lastWasSeparator) {
            const hr = document.createElement("div");
            hr.className = "menu__separator";
            hr.setAttribute("role", "separator");
            el.append(hr);
          }
          lastWasSeparator = true;
          continue;
        }
        const button = document.createElement("button");
        button.type = "button";
        button.className = "menu__item" + (item.danger ? " menu__item--danger" : "");
        button.setAttribute("role", "menuitem");
        button.tabIndex = -1;
        button.disabled = !!item.disabled;
        button.dataset.label = item.label;
        const label = document.createElement("span");
        label.textContent = item.label;
        button.append(label);
        if (item.shortcut) {
          const kbd = document.createElement("kbd");
          kbd.className = "menu__shortcut";
          kbd.textContent = item.shortcut;
          button.append(kbd);
        }
        button.addEventListener("click", () => {
          returnTo = null; // the action decides where focus goes
          const back2 = back;
          el.hidePopover();
          if (back2?.isConnected && document.activeElement === document.body) back2.focus({ preventScroll: true });
          item.action?.();
        });
        el.append(button);
        lastWasSeparator = false;
      }
      el.lastElementChild?.getAttribute("role") === "separator" && el.lastElementChild.remove();
      el.showPopover();
      // Place it at the pointer, kept inside the window (CSSOM, not a style
      // attribute, so the CSP allows it).
      const rect = el.getBoundingClientRect();
      const left = Math.max(4, Math.min(x ?? 0, innerWidth - rect.width - 4));
      const top = (y ?? 0) + rect.height > innerHeight - 4 ? Math.max(4, (y ?? 0) - rect.height) : (y ?? 0);
      el.style.left = `${left}px`;
      el.style.top = `${top}px`;
      el.querySelector("[role=menuitem]:not(:disabled)")?.focus({ preventScroll: true });
    },
    close() { menu?.matches(":popover-open") && menu.hidePopover(); },
  };

  // --- Sidebar: one Tab stop, arrow keys, type-ahead -----------------------------
  // The object tree behaves like a native source list: Tab enters it once,
  // Up/Down move, Right/Left open and close schemas and groups, Home/End
  // jump, and typing a name's first letters moves to it. Down from the
  // search box goes into the results.
  const ITEM = "summary.tree__summary, a.nav-list__item, .nav-list__item--static";
  const sidebar = () => document.querySelector("nav.sidebar");
  const visible = (el) => el.offsetParent !== null;
  const treeItems = () => [...(sidebar()?.querySelectorAll(ITEM) || [])].filter(visible);

  function rove(target) {
    const all = sidebar()?.querySelectorAll(ITEM) || [];
    for (const el of all) el.tabIndex = el === target ? 0 : -1;
  }

  function initSidebar() {
    const items = treeItems();
    if (!items.length) return;
    const current = sidebar().querySelector(".nav-list__item[aria-current]");
    const keep = items.find((el) => el.tabIndex === 0);
    rove(keep || current || items[0]);
  }

  let typed = "";
  let typedAt = 0;
  document.addEventListener("keydown", (event) => {
    const nav = sidebar();
    if (!nav) return;
    if (event.target.id === "sidebar-q" && event.key === "ArrowDown") {
      const first = treeItems()[0];
      if (first) { event.preventDefault(); rove(first); first.focus(); }
      return;
    }
    const item = event.target.closest?.(ITEM);
    if (!item || !nav.contains(item) || event.metaKey || event.ctrlKey || event.altKey) return;
    const items = treeItems();
    const at = items.indexOf(item);
    const details = item.matches("summary") ? item.parentElement : null;
    let next = null;
    switch (event.key) {
      case "ArrowDown": next = items[at + 1]; break;
      case "ArrowUp": next = items[at - 1]; break;
      case "Home": next = items[0]; break;
      case "End": next = items[items.length - 1]; break;
      case "ArrowRight":
        if (details && !details.open) { details.open = true; event.preventDefault(); return; }
        if (details) next = items[at + 1];
        break;
      case "ArrowLeft":
        if (details && details.open) { details.open = false; event.preventDefault(); return; }
        next = (details ? details.parentElement : item).closest("details")?.querySelector(":scope > summary");
        if (next === item) next = details?.parentElement?.closest("details")?.querySelector(":scope > summary");
        break;
      default:
        if (event.key.length === 1 && event.key !== " ") {
          const now = performance.now();
          typed = now - typedAt > 700 ? event.key : typed + event.key;
          typedAt = now;
          const needle = typed.toLowerCase();
          const order = [...items.slice(at + (typed.length > 1 ? 0 : 1)), ...items.slice(0, at)];
          next = order.find((el) => el.textContent.trim().toLowerCase().replace(/^.*\./, "").startsWith(needle)
            || el.textContent.trim().toLowerCase().startsWith(needle));
        }
    }
    if (next) {
      event.preventDefault();
      rove(next);
      next.focus();
      next.scrollIntoView({ block: "nearest" });
    }
  });
  document.addEventListener("focusin", (event) => {
    const item = event.target.closest?.(ITEM);
    if (item && sidebar()?.contains(item)) rove(item);
  });
  document.addEventListener("htmx:load", (event) => {
    if (sidebar()?.contains(event.target)) initSidebar();
  });
  initSidebar();

  // Right-click on a sidebar object.
  const quoteIdent = (name) => (/^[a-z_][a-z0-9_$]*$/.test(name) ? name : `"${name.replaceAll('"', '""')}"`);
  document.addEventListener("contextmenu", (event) => {
    const item = event.target.closest?.(".sidebar .nav-list__item");
    if (!item || event.shiftKey) return;
    let schema = "";
    let name = "";
    if (item.matches("a[href]")) {
      const url = new URL(item.href);
      schema = url.searchParams.get("schema") || "";
      name = url.searchParams.get("table") || "";
    }
    const label = item.querySelector(".nav-list__label")?.cloneNode(true);
    label?.querySelectorAll(".muted").forEach((m) => { if (!m.textContent.endsWith(".")) m.remove(); });
    const shown = label?.textContent.trim() || "";
    if (!name) name = shown.includes(".") ? shown.slice(shown.indexOf(".") + 1) : shown;
    event.preventDefault();
    const items = [];
    if (item.matches("a[href]")) {
      items.push({ label: "Open", action: () => { location.href = item.href; } });
      const open = new URL(item.href);
      if (open.pathname.endsWith("/table/")) {
        const page = (name) => open.pathname.replace(/\/table\/$/, `/${name}/`) + open.search;
        items.push({ label: "Open structure", action: () => { location.href = page("structure"); } });
        items.push({ label: "Open in SQL editor", action: () => { location.href = page("sql"); } });
      }
      items.push("-");
    }
    items.push({ label: "Copy name", action: () => navigator.clipboard?.writeText(name) });
    if (schema) {
      items.push({ label: "Copy qualified name", action: () => navigator.clipboard?.writeText(`${quoteIdent(schema)}.${quoteIdent(name)}`) });
    }
    Tusk.menu.open(items, { x: event.clientX, y: event.clientY, returnTo: item });
  });

  // --- Sidebar width: drag the edge, or focus it and use the arrow keys ----------
  const WIDTH_KEY = "tusk:sidebar-width";
  const shell = document.querySelector(".shell");
  const resizer = document.querySelector(".sidebar-resizer");
  const clampWidth = (px) => Math.round(Math.max(160, Math.min(px, Math.min(560, innerWidth * 0.5))));
  function setWidth(px, save = true) {
    const width = clampWidth(px);
    shell.style.setProperty("--sidebar-width", `${width}px`);
    resizer.setAttribute("aria-valuenow", String(width));
    if (save) { try { localStorage.setItem(WIDTH_KEY, String(width)); } catch { /* private mode */ } }
  }
  if (shell && resizer) {
    let saved = 0;
    try { saved = Number(localStorage.getItem(WIDTH_KEY)) || 0; } catch { /* private mode */ }
    if (saved) setWidth(saved, false);
    resizer.setAttribute("aria-valuenow", String(Math.round(document.querySelector(".sidebar")?.getBoundingClientRect().width || 240)));
    resizer.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      resizer.setPointerCapture(event.pointerId);
      const left = shell.getBoundingClientRect().left;
      const move = (e) => setWidth(e.clientX - left);
      const up = () => {
        resizer.removeEventListener("pointermove", move);
        resizer.removeEventListener("pointerup", up);
        root.classList.remove("is-resizing");
      };
      root.classList.add("is-resizing");
      resizer.addEventListener("pointermove", move);
      resizer.addEventListener("pointerup", up);
    });
    resizer.addEventListener("dblclick", () => {
      shell.style.removeProperty("--sidebar-width");
      try { localStorage.removeItem(WIDTH_KEY); } catch { /* private mode */ }
    });
    resizer.addEventListener("keydown", (event) => {
      const now = Number(resizer.getAttribute("aria-valuenow")) || 240;
      const step = event.shiftKey ? 48 : 16;
      if (event.key === "ArrowLeft") setWidth(now - step);
      else if (event.key === "ArrowRight") setWidth(now + step);
      else return;
      event.preventDefault();
    });
  }

  // --- Open tabs ------------------------------------------------------------------
  const tabLinks = () => [...document.querySelectorAll("#open-tabs .open-tab__link")];
  const showCurrentTab = () => {
    const strip = document.querySelector(".open-tabs__list");
    const tab = strip?.querySelector(".open-tab--current");
    if (!tab) return;
    const [outer, inner] = [strip.getBoundingClientRect(), tab.getBoundingClientRect()];
    if (inner.right > outer.right) strip.scrollLeft += inner.right - outer.right;
    else if (inner.left < outer.left) strip.scrollLeft -= outer.left - inner.left;
  };
  showCurrentTab();
  document.addEventListener("htmx:load", (event) => { if (event.target.id === "open-tabs") showCurrentTab(); });

  // Ctrl+Shift+[ and ] on every system: browsers keep the usual tab keys.
  document.addEventListener("keydown", (event) => {
    if (!event.ctrlKey || !event.shiftKey || event.metaKey || event.altKey) return;
    const step = { BracketLeft: -1, BracketRight: 1 }[event.code];
    if (!step || document.querySelector("dialog:modal")) return;
    const links = tabLinks();
    if (!links.length) return;
    event.preventDefault();
    const at = links.findIndex((link) => link.hasAttribute("aria-current"));
    const next = at < 0 ? links[step > 0 ? 0 : links.length - 1] : links[(at + step + links.length) % links.length];
    if (at >= 0 && next === links[at]) return;
    busy(true);
    location.href = next.href;
  });

  // Middle-click closes a tab, as in a browser.
  document.addEventListener("auxclick", (event) => {
    const link = event.button === 1 && event.target.closest?.(".open-tab__link");
    if (!link) return;
    event.preventDefault();
    link.closest(".open-tab").querySelector("form").requestSubmit();
  });

  // Ask before closing a tab with unsaved text or an open transaction. Runs in
  // the capture phase, before htmx sees the submit.
  const closeDialog = document.getElementById("close-tab");
  let closeForm = null;
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!closeDialog || !form.matches("[data-close-tab]")) return;
    const draftKey = form.dataset.draftKey;
    if (form !== closeForm) {
      document.dispatchEvent(new CustomEvent("tusk:before-close-tab"));
      let draft = null;
      try { draft = draftKey ? localStorage.getItem(draftKey) : null; } catch { /* private mode */ }
      const transaction = form.hasAttribute("data-transaction");
      if (draft?.trim() || transaction) {
        event.preventDefault();
        event.stopImmediatePropagation();
        closeForm = form;
        closeDialog.returnValue = "";
        closeDialog.querySelector("#close-tab-title").textContent = `Close “${form.dataset.closeTab}”?`;
        closeDialog.querySelector("[data-close-draft]").hidden = !draft?.trim();
        closeDialog.querySelector("[data-close-transaction]").hidden = !transaction;
        closeDialog.showModal();
        return;
      }
    }
    closeForm = null;
    document.dispatchEvent(new CustomEvent("tusk:close-tab", { detail: { draftKey } }));
    try { if (draftKey) localStorage.removeItem(draftKey); } catch { /* private mode */ }
  }, true);
  closeDialog?.addEventListener("close", () => {
    if (closeDialog.returnValue === "close" && closeForm?.isConnected) closeForm.requestSubmit();
    else closeForm = null;
  });

  // --- Command palette (Cmd/Ctrl+K) and the shortcut sheet (?) ----------------------
  const palette = document.getElementById("palette");
  const shortcuts = document.getElementById("shortcuts");
  const mac = /Mac|iPhone|iPad/.test(navigator.userAgentData?.platform || navigator.platform || "");
  for (const kbd of document.querySelectorAll("kbd[data-mod]")) kbd.textContent = mac ? "⌘" : "Ctrl";
  for (const kbd of document.querySelectorAll("kbd[data-alt]")) kbd.textContent = mac ? "⌥" : "Alt";

  const typing = (el) => el?.closest?.("input, textarea, select, [contenteditable], .cm-editor");

  if (palette) {
    const input = palette.querySelector("#palette-q");
    const list = palette.querySelector("#palette-list");
    const empty = palette.querySelector(".palette__empty");
    const resultsUrl = palette.dataset.resultsUrl;
    let activeOption = null;
    let fetchTimer = 0;
    let fetchSeq = 0;
    let optionId = 0;

    const options = () => [...list.querySelectorAll("[role=option]")].filter((o) => !o.hidden);

    function setActive(option) {
      activeOption?.removeAttribute("aria-selected");
      activeOption = option || null;
      if (option) {
        if (!option.id) option.id = `palette-option-${++optionId}`;
        option.setAttribute("aria-selected", "true");
        input.setAttribute("aria-activedescendant", option.id);
        option.scrollIntoView({ block: "nearest" });
      } else {
        input.removeAttribute("aria-activedescendant");
      }
    }

    function filterStatic() {
      const words = input.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
      for (const option of list.querySelectorAll("[role=option]:not([data-dynamic])")) {
        const text = option.textContent.toLowerCase();
        option.hidden = !words.every((w) => text.includes(w));
      }
      const visibleNow = options();
      empty.hidden = visibleNow.length > 0;
      setActive(visibleNow[0]);
    }

    function fetchResults() {
      clearTimeout(fetchTimer);
      for (const old of list.querySelectorAll("[data-dynamic]")) old.remove();
      filterStatic();
      const q = input.value.trim();
      if (!resultsUrl || !q) return;
      const seq = ++fetchSeq;
      fetchTimer = setTimeout(() => {
        fetch(`${resultsUrl}&q=${encodeURIComponent(q)}`, { credentials: "same-origin", headers: { "HX-Request": "true" } })
          .then((r) => (r.ok ? r.text() : ""))
          .then((html) => {
            if (seq !== fetchSeq || !html.trim()) return;
            const fragment = document.createRange().createContextualFragment(html);
            for (const li of fragment.querySelectorAll("[role=option]")) li.dataset.dynamic = "";
            list.prepend(fragment);
            const visibleNow = options();
            empty.hidden = visibleNow.length > 0;
            setActive(visibleNow[0]);
          })
          .catch(() => {});
      }, 120);
    }

    function choose(option) {
      if (!option) return;
      palette.close();
      if (option.dataset.action === "shortcuts") shortcuts?.showModal();
      else if (option.dataset.href) { busy(true); location.href = option.dataset.href; }
    }

    Tusk.palette = {
      open() {
        if (palette.open) return;
        input.value = "";
        fetchResults();
        palette.showModal();
        input.focus();
      },
    };

    input.addEventListener("input", fetchResults);
    input.addEventListener("keydown", (event) => {
      const all = options();
      const at = all.indexOf(activeOption);
      if (event.key === "ArrowDown") { event.preventDefault(); setActive(all[Math.min(all.length - 1, at + 1)]); }
      else if (event.key === "ArrowUp") { event.preventDefault(); setActive(all[Math.max(0, at - 1)]); }
      else if (event.key === "Enter") { event.preventDefault(); choose(activeOption); }
      // A search field would only clear itself on Escape; close instead.
      else if (event.key === "Escape") { event.preventDefault(); palette.close(); }
    });
    list.addEventListener("click", (event) => choose(event.target.closest("[role=option]")));
    list.addEventListener("mousemove", (event) => {
      const option = event.target.closest("[role=option]");
      if (option && option !== activeOption) setActive(option);
    });
  }

  document.addEventListener("keydown", (event) => {
    const mod = mac ? event.metaKey : event.ctrlKey;
    if (mod && !event.shiftKey && !event.altKey && (event.key === "k" || event.key === "K")) {
      if (!Tusk.palette) return;
      event.preventDefault();
      if (palette.open) palette.close();
      else Tusk.palette.open();
    } else if (event.key === "?" && !mod && !typing(event.target) && shortcuts && !shortcuts.open) {
      event.preventDefault();
      shortcuts.showModal();
    }
  });
})();


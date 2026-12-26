// Tusk query editor island.
//
// The page works without this file: the <textarea> posts the whole script and
// the server renders the results. With it, CodeMirror (vendor/codemirror.js,
// global TuskCM) takes over the textarea, Run sends only the selection or the
// statement under the cursor, and results load in place through htmx.
// If CodeMirror fails to load, the same keys and region logic work on the
// plain textarea.
(() => {
  "use strict";

  const page = document.getElementById("editor-page");
  if (!page) return;
  const form = document.getElementById("editor-form");
  const textarea = document.getElementById("sql");
  const nonce = document.currentScript ? document.currentScript.nonce : "";
  const CM = window.TuskCM;

  for (const el of page.querySelectorAll("[data-js-hint]")) el.hidden = false;
  for (const el of page.querySelectorAll("[data-nojs-hint]")) el.hidden = true;
  for (const el of page.querySelectorAll("[data-js-only]")) el.hidden = false;

  // --- Statement ranges ------------------------------------------------------
  // A small mirror of tusk/core/pg/sqltext.py. It only chooses which text to
  // send; the server splits that text again and is the one that runs it.

  const WORD_START = /[A-Za-z_\u0080-￿]/;
  const WORD_CHAR = /[A-Za-z0-9_$\u0080-￿]/;
  const DOLLAR_TAG = /\$(?:[A-Za-z_\u0080-￿][A-Za-z0-9_\u0080-￿]*)?\$/y;
  const SPACE = /\s/;

  function quotedEnd(text, pos, quote, backslash) {
    let i = pos + 1;
    while (i < text.length) {
      const ch = text[i];
      if (backslash && ch === "\\") { i += 2; continue; }
      if (ch === quote) {
        if (text[i + 1] === quote) { i += 2; continue; }
        return i + 1;
      }
      i += 1;
    }
    return text.length;
  }

  function blockCommentEnd(text, pos) {
    let depth = 0;
    let i = pos;
    while (i < text.length) {
      if (text.startsWith("/*", i)) { depth += 1; i += 2; }
      else if (text.startsWith("*/", i)) {
        depth -= 1; i += 2;
        if (depth === 0) return i;
      } else i += 1;
    }
    return text.length;
  }

  function isRoutine(words) {
    if (words[0] !== "CREATE") return false;
    if (words[1] === "FUNCTION" || words[1] === "PROCEDURE") return true;
    return words[1] === "OR" && words[2] === "REPLACE" &&
      (words[3] === "FUNCTION" || words[3] === "PROCEDURE");
  }

  function statementRanges(text) {
    const ranges = [];
    const n = text.length;
    let i = 0;
    let paren = 0;
    let begin = 0;
    let words = [];
    let first = -1;
    let last = -1;
    const flush = () => {
      if (last >= 0) ranges.push({ from: first, to: last });
      paren = 0; begin = 0; words = []; first = -1; last = -1;
    };
    while (i < n) {
      const ch = text[i];
      if (SPACE.test(ch)) { i += 1; continue; }
      const start = i;
      let comment = false;
      if (ch === "-" && text[i + 1] === "-") {
        const end = text.indexOf("\n", i);
        i = end === -1 ? n : end;
        comment = true;
      } else if (ch === "/" && text[i + 1] === "*") {
        i = blockCommentEnd(text, i);
        comment = true;
      } else if (ch === "'" || ch === '"') {
        i = quotedEnd(text, i, ch, false);
      } else if (ch === "$") {
        DOLLAR_TAG.lastIndex = i;
        const m = DOLLAR_TAG.exec(text);
        if (m) {
          const close = text.indexOf(m[0], i + m[0].length);
          i = close === -1 ? n : close + m[0].length;
        } else i += 1;
      } else if (WORD_START.test(ch)) {
        const lower = ch.toLowerCase();
        const next = text[i + 1];
        if ("ebxn".includes(lower) && next === "'") {
          i = quotedEnd(text, i + 1, "'", lower === "e");
        } else if (lower === "u" && next === "&" && (text[i + 2] === "'" || text[i + 2] === '"')) {
          i = quotedEnd(text, i + 2, text[i + 2], false);
        } else {
          let j = i + 1;
          while (j < n && WORD_CHAR.test(text[j])) j += 1;
          const word = text.slice(i, j).toUpperCase();
          i = j;
          if (words.length < 4) words.push(word);
          if (paren === 0 && isRoutine(words)) {
            if (word === "BEGIN") begin += 1;
            else if (word === "CASE" && begin >= 1) begin += 1;
            else if (word === "END" && begin > 0) begin -= 1;
          }
        }
      } else if (ch === ";" && paren === 0 && begin === 0) {
        flush();
        i += 1;
        continue;
      } else {
        if (ch === "(" || ch === "[") paren += 1;
        else if (ch === ")" || ch === "]") paren = Math.max(paren - 1, 0);
        i += 1;
      }
      if (first < 0) first = start;
      if (!comment) last = i;
    }
    flush();
    return ranges;
  }

  function rangeAt(ranges, pos) {
    let best = null;
    for (const r of ranges) {
      if (r.from <= pos && pos <= r.to) return r;
      if (r.from <= pos) best = r;
    }
    return best || ranges[0] || null;
  }

  // --- The editor (CodeMirror, or the textarea as a fallback) ----------------

  const draftKey = page.dataset.draftKey;
  // The tab's text as the server has it. A draft is kept only while the editor
  // differs from it, so a draft means there's something to lose.
  let original = textarea.value;
  const drafts = {
    get() {
      try {
        const draft = localStorage.getItem(draftKey);
        if (draft !== null || original) return draft;
        // From before there were tabs: the first empty tab takes it over.
        const old = localStorage.getItem(page.dataset.oldDraftKey);
        if (old !== null) {
          localStorage.setItem(draftKey, old);
          localStorage.removeItem(page.dataset.oldDraftKey);
        }
        return old;
      } catch { return null; }
    },
    set(value) {
      try {
        if (value !== original) localStorage.setItem(draftKey, value);
        else localStorage.removeItem(draftKey);
      } catch { /* storage unavailable: drafts are a convenience */ }
    },
  };
  if (!page.hasAttribute("data-from-server")) {
    const draft = drafts.get();
    if (draft !== null) textarea.value = draft;
  } else {
    original = "";
  }

  let draftTimer = 0;
  let closing = false;
  const saveDraft = () => {
    clearTimeout(draftTimer);
    if (!closing) drafts.set(editor.text());
  };
  const formatNote = document.getElementById("format-note");
  const saveDraftSoon = () => {
    formatNote.textContent = "";
    clearTimeout(draftTimer);
    draftTimer = setTimeout(saveDraft, 400);
  };
  // Before leaving the page, and before tusk.js looks for a draft.
  window.addEventListener("pagehide", saveDraft);
  document.addEventListener("tusk:before-close-tab", saveDraft);
  document.addEventListener("tusk:close-tab", (event) => {
    if (event.detail.draftKey === draftKey) closing = true;
  });
  document.body.addEventListener("tusk:query-saved", () => {
    original = editor.text();
    saveDraft();
  });

  const editor = CM ? makeCodeMirror() : makeTextarea();

  function makeTextarea() {
    textarea.addEventListener("input", saveDraftSoon);
    textarea.addEventListener("keydown", (event) => {
      if (handleKey(event)) event.preventDefault();
    });
    return {
      text: () => textarea.value,
      selection: () => ({ from: textarea.selectionStart, to: textarea.selectionEnd }),
      setText(value) {
        textarea.focus();
        textarea.select();
        // execCommand keeps the browser's undo history; fall back if it's gone.
        if (!document.execCommand || !document.execCommand("insertText", false, value)) {
          textarea.value = value;
        }
        saveDraftSoon();
      },
      replace(from, to, value) {
        textarea.focus();
        textarea.setSelectionRange(from, to);
        if (!document.execCommand || !document.execCommand("insertText", false, value)) {
          textarea.setRangeText(value, from, to, "end");
        }
        saveDraftSoon();
      },
      select(pos) { textarea.setSelectionRange(pos, pos); },
      focus: () => textarea.focus(),
      setSchema() {},
    };
  }

  function makeCodeMirror() {
    const {
      EditorView, EditorState, Compartment, Decoration, ViewPlugin, keymap,
      lineNumbers, highlightActiveLine, highlightActiveLineGutter, drawSelection,
      history, historyKeymap, defaultKeymap, indentWithTab, syntaxHighlighting,
      bracketMatching, indentOnInput, autocompletion, closeBrackets,
      closeBracketsKeymap, completionKeymap, highlightSelectionMatches, searchKeymap,
      sql, PostgreSQL, classHighlighter,
    } = CM;

    const language = new Compartment();
    const darkness = new Compartment();
    const dark = window.matchMedia("(prefers-color-scheme: dark)");
    const sqlLanguage = (data) => sql({
      dialect: PostgreSQL,
      schema: data ? data.schemas : undefined,
      defaultSchema: data ? data.defaultSchema : undefined,
    });

    // Shade the lines of the statement Run would execute.
    const currentLine = Decoration.line({ class: "cm-statement-line" });
    const statementShade = ViewPlugin.fromClass(class {
      constructor(view) {
        this.ranges = statementRanges(view.state.doc.toString());
        this.decorations = this.build(view);
      }
      update(update) {
        if (update.docChanged) this.ranges = statementRanges(update.state.doc.toString());
        if (update.docChanged || update.selectionSet) this.decorations = this.build(update.view);
      }
      build(view) {
        const { state } = view;
        const sel = state.selection.main;
        if (!sel.empty || this.ranges.length < 2) return Decoration.none;
        const range = rangeAt(this.ranges, sel.head);
        if (!range) return Decoration.none;
        const marks = [];
        const firstLine = state.doc.lineAt(range.from).number;
        const lastLine = state.doc.lineAt(range.to).number;
        for (let n = firstLine; n <= lastLine && n - firstLine < 2000; n += 1) {
          marks.push(currentLine.range(state.doc.line(n).from));
        }
        return Decoration.set(marks);
      }
    }, { decorations: (plugin) => plugin.decorations });

    const host = document.createElement("div");
    host.className = "editor-host";
    textarea.after(host);
    textarea.hidden = true;

    const view = new EditorView({
      parent: host,
      state: EditorState.create({
        doc: textarea.value,
        extensions: [
          lineNumbers(),
          highlightActiveLineGutter(),
          history(),
          drawSelection(),
          indentOnInput(),
          syntaxHighlighting(classHighlighter),
          bracketMatching(),
          closeBrackets(),
          autocompletion({ icons: false }),
          highlightActiveLine(),
          highlightSelectionMatches(),
          statementShade,
          keymap.of([
            { key: "Mod-Enter", run: () => { submitRun(false); return true; } },
            { key: "Shift-Mod-Enter", run: () => { submitRun(true); return true; } },
            { key: "Mod-s", run: () => { saveShortcut(); return true; } },
            ...closeBracketsKeymap,
            ...defaultKeymap,
            ...searchKeymap,
            ...historyKeymap,
            ...completionKeymap,
            indentWithTab,
          ]),
          language.of(sqlLanguage(null)),
          darkness.of(EditorView.darkTheme.of(dark.matches)),
          EditorView.cspNonce.of(nonce || ""),
          EditorView.lineWrapping,
          EditorView.contentAttributes.of({
            "aria-labelledby": "sql-label",
            "aria-describedby": "sql-hint",
            "aria-multiline": "true",
          }),
          EditorView.updateListener.of((update) => {
            if (update.docChanged) saveDraftSoon();
          }),
        ],
      }),
    });
    dark.addEventListener("change", () => {
      view.dispatch({ effects: darkness.reconfigure(EditorView.darkTheme.of(dark.matches)) });
    });
    // Clicking the label focuses the editor, as it did the textarea.
    document.getElementById("sql-label")?.addEventListener("click", () => view.focus());

    return {
      text: () => view.state.doc.toString(),
      selection: () => {
        const sel = view.state.selection.main;
        return { from: sel.from, to: sel.to };
      },
      setText(value) {
        view.dispatch({
          changes: { from: 0, to: view.state.doc.length, insert: value },
          selection: { anchor: 0 },
          scrollIntoView: true,
        });
        view.focus();
      },
      replace(from, to, value) {
        view.dispatch({
          changes: { from, to, insert: value },
          selection: { anchor: from },
          scrollIntoView: true,
          userEvent: "input.format",
        });
        view.focus();
      },
      select(pos) {
        const at = Math.min(Math.max(pos, 0), view.state.doc.length);
        view.dispatch({ selection: { anchor: at }, scrollIntoView: true });
      },
      focus: () => view.focus(),
      setSchema(data) {
        view.dispatch({ effects: language.reconfigure(sqlLanguage(data)) });
      },
    };
  }

  // --- Running ---------------------------------------------------------------

  let runEverything = false;

  function region() {
    const text = editor.text();
    const { from, to } = editor.selection();
    if (to > from) return { text: text.slice(from, to), offset: from };
    const range = rangeAt(statementRanges(text), from);
    if (!range) return { text, offset: 0 };
    return { text: text.slice(range.from, range.to), offset: range.from };
  }

  function submitRun(all) {
    const button = form.querySelector('button[name="mode"][value="run"]');
    if (!button || button.disabled) return;
    runEverything = all;
    form.requestSubmit(button);
  }

  function saveShortcut() {
    const details = document.getElementById("save-query");
    const name = document.getElementById("save-name");
    const savedId = document.getElementById("saved-id");
    if (savedId && savedId.value && name && name.value) {
      form.querySelector("#save-form button[formaction]")?.click();
      return;
    }
    details.open = true;
    name?.focus();
  }

  function handleKey(event) {
    const mod = event.ctrlKey || event.metaKey;
    if (mod && event.key === "Enter") { submitRun(event.shiftKey); return true; }
    if (mod && (event.key === "s" || event.key === "S")) { saveShortcut(); return true; }
    return false;
  }

  document.body.addEventListener("htmx:configRequest", (event) => {
    const elt = event.detail.elt;
    if (elt !== form && !form.contains(elt)) return;
    const params = event.detail.parameters;
    if (elt === form) {
      const submitter = event.detail.triggeringEvent && event.detail.triggeringEvent.submitter;
      const all = runEverything || (submitter && submitter.hasAttribute("data-all"));
      runEverything = false;
      const chosen = all ? { text: editor.text(), offset: 0 } : region();
      params.sql = chosen.text;
      params.offset = String(chosen.offset);
    } else {
      params.sql = editor.text();
    }
  });

  // If htmx isn't there, the form posts normally: send the whole script.
  form.addEventListener("submit", () => {
    textarea.value = editor.text();
    form.elements.offset.value = "0";
  }, true);

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && form.classList.contains("htmx-request")) {
      document.getElementById("cancel-form").requestSubmit();
    }
  });

  // A live elapsed time beside "Running…", so a long query visibly ticks.
  const running = form.parentElement.querySelector(".editor-running") || document.querySelector(".editor-running");
  let runTimer = 0;
  document.body.addEventListener("htmx:beforeRequest", (event) => {
    if (event.detail.elt !== form || !running) return;
    const started = performance.now();
    clearInterval(runTimer);
    running.textContent = "Running…";
    runTimer = setInterval(() => {
      const seconds = (performance.now() - started) / 1000;
      running.textContent = seconds < 1 ? "Running…" : `Running… ${seconds.toFixed(1)} s`;
    }, 100);
  });
  document.body.addEventListener("htmx:afterRequest", (event) => {
    if (event.detail.elt !== form) return;
    clearInterval(runTimer);
    runTimer = 0;
  });

  // Point at the error Postgres reported.
  document.body.addEventListener("htmx:afterSwap", (event) => {
    if (event.detail.target.id !== "results") return;
    const error = event.detail.target.querySelector("[data-error-offset]");
    if (!error) return;
    const pos = Number(error.dataset.errorOffset);
    const before = editor.text().slice(0, pos);
    const line = before.split("\n").length;
    const column = pos - before.lastIndexOf("\n");
    const where = error.querySelector("[data-error-where]");
    if (where) where.textContent = ` · line ${line}, column ${column}`;
    editor.select(pos);
  });

  // Keep the save panel's heading in step with the query that's open.
  document.body.addEventListener("htmx:afterSettle", () => {
    const savedId = document.getElementById("saved-id");
    const name = document.getElementById("save-name");
    const summary = document.querySelector("#save-query > summary");
    if (summary && savedId && savedId.value && name && name.value) {
      summary.textContent = `Save changes to “${name.value}”`;
    }
  });

  // --- Formatting --------------------------------------------------------------
  // vendor/sql-formatter.js lays out the selection, or everything. It loads the
  // first time it's needed. It doesn't know every corner of Postgres, so its
  // answer is used only if nothing but the space between tokens has changed.

  function tokens(text) {
    const found = [];
    let i = 0;
    while (i < text.length) {
      const ch = text[i];
      if (SPACE.test(ch)) { i += 1; continue; }
      const start = i;
      let token = null;
      if (text.startsWith("--", i)) {
        const end = text.indexOf("\n", i);
        i = end === -1 ? text.length : end;
        token = text.slice(start, i).trimEnd();
      } else if (text.startsWith("/*", i)) {
        i = blockCommentEnd(text, i);
        token = text.slice(start, i).replace(/\s+/g, " ");
      } else if (ch === "'" || ch === '"') {
        i = quotedEnd(text, i, ch, false);
      } else if (ch === "$") {
        DOLLAR_TAG.lastIndex = i;
        const tag = DOLLAR_TAG.exec(text);
        const close = tag ? text.indexOf(tag[0], i + tag[0].length) : -1;
        i = tag ? (close === -1 ? text.length : close + tag[0].length) : i + 1;
      } else if (WORD_CHAR.test(ch)) {
        while (i < text.length && WORD_CHAR.test(text[i])) i += 1;
        // The prefix of e'…', b'…', x'…', n'…' and u&'…' belongs to the string.
        const word = text.slice(start, i).toLowerCase();
        if (/^[ebxn]$/.test(word) && text[i] === "'") i = quotedEnd(text, i, "'", word === "e");
        else if (word === "u" && /^&['"]/.test(text.slice(i, i + 2))) i = quotedEnd(text, i + 1, text[i + 1], false);
      } else {
        i += 1;
      }
      found.push(token ?? text.slice(start, i));
    }
    return found;
  }

  const formatButton = form.querySelector("[data-format]");
  let formatter = null;

  function loadFormatter() {
    formatter ??= new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = page.dataset.formatterUrl;
      script.nonce = nonce;
      script.onload = () => resolve(window.TuskFormat);
      script.onerror = () => { formatter = null; script.remove(); reject(new Error("not loaded")); };
      document.head.append(script);
    });
    return formatter;
  }

  async function formatQuery() {
    formatNote.textContent = "";
    let lib;
    try {
      lib = await loadFormatter();
    } catch {
      formatNote.textContent = "Couldn’t load the formatter. Try again.";
      return;
    }
    const all = editor.text();
    const sel = editor.selection();
    const [from, to] = sel.to > sel.from ? [sel.from, sel.to] : [0, all.length];
    const before = all.slice(from, to);
    if (!before.trim()) return;
    let after = null;
    try {
      after = lib.formatDialect(before, { dialect: lib.postgresql, keywordCase: "preserve", tabWidth: 2, linesBetweenQueries: 1 });
      if (tokens(before).join("\0") !== tokens(after).join("\0")) after = null;
    } catch { /* the formatter couldn't read it */ }
    if (after === null) {
      formatNote.textContent = "Couldn’t format this SQL, so it’s unchanged.";
      return;
    }
    if (/\n\s*$/.test(before)) after += "\n";
    if (after === before) formatNote.textContent = "Already formatted.";
    else editor.replace(from, to, after);
  }

  formatButton.addEventListener("click", formatQuery);
  form.addEventListener("keydown", (event) => {
    // By position, because Alt types another character on a Mac.
    if (event.code !== "KeyF" || !event.altKey || !event.shiftKey || event.ctrlKey || event.metaKey) return;
    event.preventDefault();
    event.stopPropagation();
    formatQuery();
  }, true);

  // --- History ---------------------------------------------------------------
  // An empty editor takes the query; otherwise the link opens it in a new tab.

  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-load-url]");
    if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey) return;
    if (editor.text().trim()) return;
    event.preventDefault();
    fetch(link.dataset.loadUrl, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then((response) => {
        if (!response.ok || !response.headers.get("content-type")?.includes("json")) throw new Error();
        return response.json();
      })
      .then((data) => editor.setText(data.sql))
      .catch(() => { window.location.href = link.href; });
  });

  // --- Cell values ------------------------------------------------------------

  const cellDialog = document.getElementById("cell-detail");
  document.addEventListener("dblclick", (event) => {
    const cell = event.target.closest(".grid--result td");
    if (!cell || !cellDialog) return;
    const table = cell.closest("table");
    const index = cell.cellIndex;
    const head = table.tHead.rows[0].cells[index];
    const name = head ? head.querySelector(".col-name")?.textContent : "";
    let value = cell.textContent;
    if (cell.querySelector(".null")) value = "NULL";
    const trimmed = value.trim();
    if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
      try { value = JSON.stringify(JSON.parse(trimmed), null, 2); } catch { /* not JSON */ }
    }
    document.getElementById("cell-detail-title").textContent = name || "Value";
    document.getElementById("cell-detail-value").textContent = value;
    document.getElementById("cell-detail-note").textContent = cell.hasAttribute("data-truncated")
      ? "Cut at 2,048 characters. Download the result to see the whole value."
      : "";
    cellDialog.showModal();
  });

  // --- Autocomplete names ---------------------------------------------------------

  if (CM && page.dataset.completionsUrl) {
    fetch(page.dataset.completionsUrl, { credentials: "same-origin" })
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => { if (data) editor.setSchema(data); })
      .catch(() => { /* keywords still complete */ });
  }
})();

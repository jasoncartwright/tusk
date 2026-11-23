// Entry point for the vendored CodeMirror bundle. Build with `npm ci && npm
// run build`; the output is committed, so Tusk needs no Node at runtime.
// The editor glue lives in tusk/static/tusk/js/editor.js and reads these
// exports from the global `TuskCM`.
export {
  Decoration,
  EditorView,
  ViewPlugin,
  drawSelection,
  highlightActiveLine,
  highlightActiveLineGutter,
  keymap,
  lineNumbers,
  placeholder,
} from "@codemirror/view";
export { Compartment, EditorSelection, EditorState, StateEffect, StateField } from "@codemirror/state";
export { defaultKeymap, history, historyKeymap, indentWithTab } from "@codemirror/commands";
export { bracketMatching, indentOnInput, syntaxHighlighting } from "@codemirror/language";
export {
  autocompletion,
  closeBrackets,
  closeBracketsKeymap,
  completionKeymap,
} from "@codemirror/autocomplete";
export { highlightSelectionMatches, searchKeymap } from "@codemirror/search";
export { PostgreSQL, keywordCompletionSource, schemaCompletionSource, sql } from "@codemirror/lang-sql";
export { classHighlighter } from "@lezer/highlight";

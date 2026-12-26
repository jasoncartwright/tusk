// Tusk: the structure page. The server does the work (every button posts the
// staged changes and gets the page back); this closes the dialog once its
// change is staged, and warns before leaving with changes not applied.
(() => {
  "use strict";

  const dialog = document.getElementById("structure-dialog");
  let applied = false;

  document.body.addEventListener("tusk:staged", () => dialog?.close());
  document.body.addEventListener("tusk:applied", () => { applied = true; });

  // The button that was pressed is gone after the swap. Put the keyboard on the
  // list of changes rather than back at the top of the page.
  document.addEventListener("htmx:load", (event) => {
    if (event.target.id !== "structure" || document.activeElement !== document.body) return;
    event.target.querySelector("[autofocus], #preview-title")?.focus({ preventScroll: true });
  });

  window.addEventListener("beforeunload", (event) => {
    const staged = document.querySelector('#structure input[name="changes"]');
    if (!applied && staged?.value) event.preventDefault();
  });
})();

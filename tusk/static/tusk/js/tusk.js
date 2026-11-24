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
})();

/**
 * The block editor of a newsletter campaign (newsletter/editor.py).
 *
 * The page holds one card for each block, in the order they are sent: adding
 * copies the type's <template>, moving moves the card, removing takes it out.
 * Nothing is saved here: the form posts the cards as they stand.
 */
(function () {
  "use strict";

  const NEW_ID = /__new__/g;
  const PREVIEW_AFTER_MS = 800;

  /** A rich-text editor is a frame, and a frame that moves in the page loads
   * empty: it is taken down before a move and started again after it. */
  function stopEditors(card) {
    card.querySelectorAll("textarea.tinymce").forEach((area) => {
      const editor = window.tinymce && window.tinymce.get(area.id);
      if (editor) {
        editor.save();
        editor.remove();
      }
    });
  }

  /** What Django's inlines say of a new row: the rich-text editor, the product
   * search and the lists start on it. */
  function startWidgets(card) {
    card.dispatchEvent(
      new CustomEvent("formset:added", {
        bubbles: true,
        detail: { formsetName: "content" },
      }),
    );
  }

  function startEditors(card) {
    // Only the rich text: a list that has started keeps working.
    card.querySelectorAll("textarea.tinymce").forEach((area) => {
      startWidgets(area.parentElement);
    });
  }

  function init(root) {
    const list = root.querySelector("[data-blocks]");
    const status = root.querySelector("[data-blocks-status]");
    const form = root.closest("form");
    let timer = 0;
    let asked = 0;

    const cards = () => [...list.querySelectorAll(":scope > [data-block]")];

    /** Adding, moving and removing are changes no field tells of: one of the
     * form's says it, for the preview and for the admin's warning about
     * leaving unsaved changes. */
    function touched() {
      root
        .querySelector("[data-blocks-present]")
        .dispatchEvent(new Event("input", { bubbles: true }));
    }

    function changed() {
      root.querySelector("[data-blocks-empty]").hidden = cards().length > 0;
      window.clearTimeout(timer);
      timer = window.setTimeout(preview, PREVIEW_AFTER_MS);
    }

    function add(name) {
      const source = root.querySelector(`[data-block-template="${name}"]`);
      const id = crypto.randomUUID().slice(0, 8);
      const holder = document.createElement("template");
      holder.innerHTML = source.innerHTML.replace(NEW_ID, id);
      const card = holder.content.querySelector("[data-block]");
      list.append(card);
      startWidgets(card);
      const first = card.querySelector(
        "input:not([type=hidden]), select, textarea",
      );
      (first || card.querySelector("button")).focus();
      status.textContent = status.dataset.added;
      touched();
    }

    function move(card, direction, button) {
      const all = cards();
      const to = all.indexOf(card) + (direction === "up" ? -1 : 1);
      if (to < 0 || to >= all.length) return;
      stopEditors(card);
      if (direction === "up") all[to].before(card);
      else all[to].after(card);
      startEditors(card);
      button.focus();
      status.textContent = `${status.dataset.moved} ${to + 1}`;
      touched();
    }

    function remove(card) {
      const all = cards();
      const next = all[all.indexOf(card) + 1] || all[all.indexOf(card) - 1];
      stopEditors(card);
      card.remove();
      const focus = next
        ? next.querySelector("[data-remove]")
        : root.querySelector("[data-add]");
      focus.focus();
      status.textContent = status.dataset.removed;
      touched();
    }

    async function upload(input) {
      const holder = input.closest("[data-picture]");
      const error = holder.querySelector("[data-picture-error]");
      const shown = holder.querySelector("[data-picture-shown]");
      if (!input.files.length) return;
      error.textContent = "";
      const body = new FormData();
      body.append("file", input.files[0]);
      let answer = {};
      try {
        const response = await fetch("/upload_image", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "X-CSRFToken": form.querySelector("[name=csrfmiddlewaretoken]")
              .value,
            "X-Requested-With": "XMLHttpRequest",
          },
          body,
        });
        answer = await response.json();
      } catch {
        answer = {};
      }
      // The file is sent once, here, never again with the form.
      input.value = "";
      if (!answer.location) {
        error.textContent = answer["Error Message"] || holder.dataset.failed;
        return;
      }
      input
        .closest("[data-block]")
        .querySelector('input[type=hidden][name$="-image"]').value =
        answer.location;
      shown.src = answer.location;
      shown.hidden = false;
      touched();
    }

    async function preview() {
      const frame = root.querySelector("[data-preview]");
      if (!frame) return;
      const mine = ++asked;
      const response = await fetch(root.dataset.previewUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: { "X-Requested-With": "XMLHttpRequest" },
        body: new FormData(form),
      }).catch(() => null);
      // A later question has an answer of its own.
      if (mine !== asked) return;
      // An old picture of the mail must not pass for the one asked for.
      const answer =
        response && response.ok
          ? await response.json()
          : { html: "", note: root.dataset.previewFailed };
      root.querySelector("[data-preview-note]").textContent = answer.note;
      frame.hidden = !answer.html;
      frame.srcdoc = answer.html;
    }

    root.addEventListener("click", (event) => {
      const button = event.target.closest("button");
      if (!button) return;
      const card = button.closest("[data-block]");
      if (button.dataset.add) add(button.dataset.add);
      else if (button.dataset.move) move(card, button.dataset.move, button);
      else if ("remove" in button.dataset) remove(card);
      else if ("previewRefresh" in button.dataset) preview();
    });
    root.addEventListener("change", (event) => {
      if (event.target.matches("[data-picture-file]")) upload(event.target);
    });
    form.addEventListener("input", changed);
    // Select2 says it through jQuery only.
    window.django.jQuery(form).on("change", changed);
    // The admin's own script keeps each rich text saved into its field.
    if (window.tinymce) {
      window.tinymce.on("AddEditor", (event) => {
        event.editor.on("input change ExecCommand", changed);
      });
    }
    list.addEventListener("blocks:moved", touched);
    preview();
  }

  window.newsletterBlocks = {
    sorting: {
      handle: "[x-sort\\:handle]",
      animation: 150,
      onStart: (event) => stopEditors(event.item),
      onEnd: (event) => {
        startEditors(event.item);
        event.item.dispatchEvent(new Event("blocks:moved", { bubbles: true }));
      },
    },
  };

  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("[data-blocks-editor]").forEach(init);
  });
})();

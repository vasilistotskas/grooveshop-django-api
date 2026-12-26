/**
 * Names for the admin's buttons that show only an icon.
 *
 * Unfold draws an icon as a word in an icon font, and gives most of these
 * buttons no other text: a screen reader read out "more_horiz", or nothing.
 * Many are also a `<span>` or a `<div>` that only a pointer can press. Their
 * markup comes from about ten of Unfold's templates and widgets, so they are
 * named here, by the icon they show, as they enter the page.
 *
 * The words are the server's, in the reader's language: the
 * `admin-button-names` element of `admin/base_site.html`. Its `data-icon-*`
 * attributes are the icons, its `data-picture` the link that is only a
 * picture.
 */
(() => {
  const ICON = ".material-symbols-outlined";
  const PRESSABLE = "a, button, [x-on\\:click]";

  let names = {};

  function iconOf(element) {
    if (element.matches(ICON)) return element.textContent.trim();
    const icons = [...element.querySelectorAll(ICON)];
    if (icons.length === 0) return "";
    const words = element.cloneNode(true);
    for (const icon of words.querySelectorAll(ICON)) icon.remove();
    return words.textContent.trim() ? "" : icons[0].textContent.trim();
  }

  function nameOf(element) {
    const icon = iconOf(element);
    if (icon) return names[`icon-${icon.replaceAll("_", "-")}`];
    if (element.matches("a.bg-cover") && !element.textContent.trim()) {
      return names.picture;
    }
    return undefined;
  }

  function press(event) {
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    event.currentTarget.click();
  }

  function name(element) {
    if (element.matches("[aria-label], [aria-labelledby], [title]")) return;
    const words = nameOf(element);
    if (!words) return;
    element.setAttribute("aria-label", words);
    if (element.matches("button, a[href]")) return;
    element.setAttribute("role", "button");
    element.tabIndex = 0;
    element.addEventListener("keydown", press);
  }

  function nameAll(root) {
    if (root.matches(PRESSABLE)) name(root);
    for (const element of root.querySelectorAll(PRESSABLE)) name(element);
  }

  document.addEventListener("DOMContentLoaded", () => {
    const words = document.getElementById("admin-button-names");
    if (!words) return;
    names = Object.fromEntries(
      [...words.attributes]
        .filter(({ name }) => name.startsWith("data-"))
        .map(({ name, value }) => [name.slice("data-".length), value]),
    );
    nameAll(document.body);
    new MutationObserver((changes) => {
      for (const { addedNodes } of changes) {
        for (const node of addedNodes) {
          if (node.nodeType === Node.ELEMENT_NODE) nameAll(node);
        }
      }
    }).observe(document.body, { childList: true, subtree: true });
  });
})();

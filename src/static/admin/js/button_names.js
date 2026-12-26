/**
 * Names for the admin's buttons that show only an icon, and the keyboard for
 * those that only a pointer could press.
 *
 * Unfold draws an icon as a word in an icon font, and gives most of these
 * buttons no other text: a screen reader read out "more_horiz", or nothing.
 * Their markup comes from about ten of Unfold's templates and widgets, so they
 * are named here, by the icon they show, as they enter the page.
 *
 * Many of its buttons, with words or without, are a `<span>`, a `<div>` or a
 * link with no address (the theme's choices, "Filters", the tabs of a form),
 * which the Tab key passes by. They become buttons here.
 *
 * The words are the server's, in the reader's language: the
 * `admin-button-names` element of `admin/base_site.html`. Its `data-icon-*`
 * attributes are the icons, its `data-picture` the link that is only a
 * picture.
 */
(() => {
  const ICON = ".material-symbols-outlined";
  const PRESSABLE = "a, button, [x-on\\:click]";
  const CONTROL = "a[href], button, input, select, textarea, summary, label";
  const NAMED = "[aria-label], [aria-labelledby], [title]";

  let names = {};

  function wordsOf(element) {
    if (element.matches(ICON)) return "";
    const words = element.cloneNode(true);
    for (const icon of words.querySelectorAll(ICON)) icon.remove();
    return words.textContent.trim();
  }

  function iconOf(element) {
    const icon = element.matches(ICON) ? element : element.querySelector(ICON);
    return icon && !wordsOf(element) ? icon.textContent.trim() : "";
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
    if (event.target !== event.currentTarget) return;
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    event.currentTarget.click();
  }

  function name(element) {
    if (element.matches(NAMED)) return;
    const words = nameOf(element);
    if (words) element.setAttribute("aria-label", words);
  }

  function openToKeyboard(element) {
    if (element.matches(`:not([x-on\\:click]), ${CONTROL}, [tabindex]`)) return;
    // What only holds controls (a list that closes when one is pressed), and
    // what has nothing to say (the shade behind a sheet), is no button.
    if (element.querySelector(CONTROL)) return;
    if (!element.matches(NAMED) && !wordsOf(element)) return;
    element.setAttribute("role", "button");
    element.tabIndex = 0;
    element.addEventListener("keydown", press);
  }

  function prepare(element) {
    name(element);
    openToKeyboard(element);
  }

  function prepareAll(root) {
    if (root.matches(PRESSABLE)) prepare(root);
    for (const element of root.querySelectorAll(PRESSABLE)) prepare(element);
  }

  document.addEventListener("DOMContentLoaded", () => {
    const words = document.getElementById("admin-button-names");
    if (!words) return;
    names = Object.fromEntries(
      [...words.attributes]
        .filter(({ name }) => name.startsWith("data-"))
        .map(({ name, value }) => [name.slice("data-".length), value]),
    );
    prepareAll(document.body);
    new MutationObserver((changes) => {
      for (const { addedNodes } of changes) {
        for (const node of addedNodes) {
          if (node.nodeType === Node.ELEMENT_NODE) prepareAll(node);
        }
      }
    }).observe(document.body, { childList: true, subtree: true });
  });
})();

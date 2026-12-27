/* What a person cannot read on the page as it is now, and what of a chart has
   the colours of the other theme, one line of text for each fault
   (tests/utils/contrast.py runs it). axe leaves a text undecided where
   something lies over it, where it is one letter long, and where it is
   hidden; this reads every one of them, the menus and dialogs that are closed
   included, against the backgrounds it lies on.

   The least contrast is WCAG 2.2's: 4.5 to 1 for text, 3 for large text
   (1.4.3) and for a picture that says something (1.4.11), which here is an
   icon. What is switched off has none (1.4.3). */
() => {
  const OFF = ':disabled, [aria-disabled=true], .cursor-not-allowed'
  // What is not text on the page. The editor of rich text comes with a look of
  // its own, white in both themes.
  const SILENT =
    'script, style, noscript, template, textarea, title, svg, option, .tox'
  const ICON = '.material-symbols-outlined'
  // Shown in the other theme alone, like the second copy of a coloured JSON.
  const OF_ONE_THEME = /(^|\s)dark:(hidden|block|flex|inline)(\s|$)/

  // A canvas turns every way of writing a colour into its four numbers.
  const pixel = new OffscreenCanvas(1, 1).getContext('2d', {
    willReadFrequently: true,
  })
  const known = new Map()
  const numbers = colour => {
    if (!known.has(colour)) {
      pixel.clearRect(0, 0, 1, 1)
      pixel.fillStyle = colour
      pixel.fillRect(0, 0, 1, 1)
      const [red, green, blue, alpha] = pixel.getImageData(0, 0, 1, 1).data
      known.set(colour, [red, green, blue, alpha / 255])
    }
    return known.get(colour)
  }
  const over = (top, under) => [
    ...[0, 1, 2].map(i => top[i] * top[3] + under[i] * (1 - top[3])),
    1,
  ]
  const luminance = colour => {
    const [red, green, blue] = colour.slice(0, 3).map(each => {
      const part = each / 255
      return part <= 0.04045 ? part / 12.92 : ((part + 0.055) / 1.055) ** 2.4
    })
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue
  }
  const contrast = (one, other) => {
    const [high, low] = [luminance(one), luminance(other)].sort((a, b) => b - a)
    return (high + 0.05) / (low + 0.05)
  }
  const hex = colour =>
    '#' +
    colour
      .slice(0, 3)
      .map(each => Math.round(each).toString(16).padStart(2, '0'))
      .join('')

  const line = function* (element) {
    for (let each = element; each; each = each.parentElement) yield each
  }
  // What is under an element; null when a picture is, which has no one colour.
  const backdrop = element => {
    const layers = []
    for (const each of line(element)) {
      const { backgroundColor, backgroundImage } = getComputedStyle(each)
      if (backgroundImage !== 'none') return null
      const layer = numbers(backgroundColor)
      layers.unshift(layer)
      if (layer[3] === 1) break
    }
    return layers.reduce((under, top) => over(top, under), [255, 255, 255, 1])
  }
  const unread = element =>
    element.closest(OFF) !== null ||
    [...line(element)].some(
      each =>
        getComputedStyle(each).display === 'none' &&
        OF_ONE_THEME.test(String(each.className)),
    )

  const faults = new Set()
  const read = (element, colour, text, least) => {
    const opacity = [...line(element)].reduce(
      (all, each) => all * getComputedStyle(each).opacity,
      1,
    )
    const [red, green, blue, alpha] = numbers(colour)
    if (alpha * opacity === 0 || unread(element)) return
    const under = backdrop(element)
    const place = `${element.localName}.${String(element.className)}`
      .trim()
      .replace(/\s+/g, '.')
      .slice(0, 160)
    const words = `"${text.trim().replace(/\s+/g, ' ').slice(0, 40)}" in ${place}`
    if (under === null) {
      faults.add(`over a picture, which this cannot judge: ${words}`)
      return
    }
    const seen = over([red, green, blue, alpha * opacity], under)
    const measured = contrast(seen, under).toFixed(2)
    if (measured < least) {
      faults.add(
        `${measured} of ${least}: ${hex(seen)} on ${hex(under)}, ${words}`,
      )
    }
  }
  const least = (element, style) => {
    if (element.closest(ICON)) return 3
    const size = parseFloat(style.fontSize)
    // 18pt, or 14pt when it is bold.
    return size >= 24 || (size >= 18.66 && style.fontWeight >= 700) ? 3 : 4.5
  }

  const texts = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)
  while (texts.nextNode()) {
    const element = texts.currentNode.parentElement
    const text = texts.currentNode.data
    if (!text.trim() || element.closest(SILENT)) continue
    const style = getComputedStyle(element)
    read(element, style.color, text, least(element, style))
  }

  for (const element of document.querySelectorAll('body *')) {
    if (element.closest(SILENT)) continue
    for (const pseudo of ['::before', '::after']) {
      const style = getComputedStyle(element, pseudo)
      if (!/^"\s*[^"\s]/.test(style.content)) continue
      // The tick of a box that is not ticked has the colour of the box.
      if (element.matches('[type=checkbox], [type=radio]') && !element.checked) {
        continue
      }
      const icon = style.fontFamily.includes('Material Symbols')
      read(element, style.color, style.content, icon ? 3 : least(element, style))
    }
  }

  for (const field of document.querySelectorAll('input, textarea, select')) {
    if (field.matches('[type=hidden], [type=checkbox], [type=radio], .tox *')) {
      continue
    }
    if (field.value) read(field, getComputedStyle(field).color, 'a value', 4.5)
    if (field.placeholder) {
      const { color } = getComputedStyle(field, '::placeholder')
      read(field, color, field.placeholder, 4.5)
    }
  }

  // A chart's script draws its texts and its bars, so no element has them.
  for (const chart of Object.values(window.Chart?.instances ?? {})) {
    const theme = getComputedStyle(document.documentElement)
    const named = JSON.parse(chart.canvas.dataset.value).datasets
    for (const [index, dataset] of chart.data.datasets.entries()) {
      for (const property of ['backgroundColor', 'borderColor']) {
        const token = /^var\((.+)\)$/.exec(named[index][property])?.[1]
        if (!token) continue
        const wanted = hex(numbers(theme.getPropertyValue(token)))
        const drawn = hex(numbers(dataset[property]))
        if (drawn !== wanted) {
          faults.add(
            `${drawn} is not this theme's ${token}, ${wanted}:` +
              ` the ${property} of "${dataset.label}" in a chart`,
          )
        }
      }
    }
    for (const [name, scale] of Object.entries(chart.scales)) {
      if (!scale.options.display || !scale.options.ticks.display) continue
      const { ticks } = scale.options.setContext(scale.getContext(0))
      read(chart.canvas, ticks.color, `the ${name} axis of a chart`, 4.5)
    }
    if (chart.legend?.options.display) {
      const { color } = chart.legend.options.labels
      read(chart.canvas, color, 'the legend of a chart', 4.5)
    }
  }
  return [...faults]
}

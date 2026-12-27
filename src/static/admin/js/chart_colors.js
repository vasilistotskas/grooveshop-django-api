/* A chart in the colours of the page's theme, the one it opened in and the one
   it is switched to: Unfold draws its charts again then.

   Texts (axes, legend) have the page's own small text's, which the stylesheet
   gives the canvas (admin.css, `canvas.chart`); Unfold's own grey is one colour
   for both themes, 2.5 to 1 on a white page. Bars and lines have the
   `var(--color-…)` that the page names in `data-value`
   (admin.dashboard.base.color): Unfold puts its value in once, as the page
   loads, so it is read again each time the chart is drawn. */
(() => {
  if (typeof Chart === 'undefined') {
    return
  }

  Chart.defaults.color = ({ chart }) => getComputedStyle(chart.canvas).color

  const PAINTED = ['backgroundColor', 'borderColor']
  const NAMED = /^var\((--[\w-]+)\)$/

  Chart.register({
    id: 'themeColors',
    beforeUpdate({ canvas, data }) {
      const theme = getComputedStyle(document.documentElement)
      const { datasets } = JSON.parse(canvas.dataset.value)
      datasets.forEach((named, index) => {
        for (const property of PAINTED) {
          const [, token] = NAMED.exec(named[property]) ?? []
          if (token) {
            data.datasets[index][property] = theme.getPropertyValue(token)
          }
        }
      })
    },
  })
})()

/* The texts of a chart (axes, legend) in the colour of the page's own small
   text, which the stylesheet gives the canvas for each theme (admin.css,
   `canvas.chart`). Read whenever the chart draws, so it follows the theme
   switch: Unfold redraws its charts then. Unfold's own grey is one colour for
   both themes, 2.5 to 1 on a white page. */
(() => {
  if (typeof Chart === 'undefined') {
    return
  }

  Chart.defaults.color = ({ chart }) => getComputedStyle(chart.canvas).color
})()

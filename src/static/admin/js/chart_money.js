/* The amounts on a chart's axis and in its tooltip, written as the rest of the
   admin writes them (admin.displays.money): the currency's symbol first, then
   the number in the page's language. A chart asks for it with
   `ticks.money = {symbol, language}` on its y axis
   (admin.dashboard.base.bar_chart_options). */
(() => {
  if (typeof Chart === 'undefined') {
    return
  }

  const writer = ({ symbol, language }, digits) => {
    const number = new Intl.NumberFormat(language, {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    })
    return value => symbol + number.format(value)
  }

  Chart.register({
    id: 'storeMoney',
    beforeInit(chart) {
      const options = chart.config.options
      const ticks = options.scales?.y?.ticks
      if (!ticks?.money) {
        return
      }
      const onAxis = writer(ticks.money, 0)
      const exact = writer(ticks.money, 2)
      ticks.callback = value => onAxis(value)
      options.plugins.tooltip.callbacks = {
        label: ({ dataset, parsed }) => `${dataset.label}: ${exact(parsed.y)}`,
      }
    },
  })
})()

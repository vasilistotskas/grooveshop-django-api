/* The customer's price beside the price box (admin/product/customer_price.html).
   It is asked for once as the page opens, since a refused form, or one the
   browser filled in again on the way back, holds other values than the
   product. The category is a select2 box, which announces a choice through
   jQuery alone, and htmx listens to the browser's own events. */
window.addEventListener('DOMContentLoaded', () => {
  if (!document.querySelector('#customer-price') || !document.querySelector('#id_price_0')) {
    return
  }
  const refresh = () => htmx.trigger('#customer-price', 'refresh')
  django.jQuery('#id_category').on('change', refresh)
  refresh()
})

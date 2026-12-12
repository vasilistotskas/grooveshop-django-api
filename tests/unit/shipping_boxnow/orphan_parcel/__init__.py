"""A parcel BoxNow holds while the shipment has no parcel number (#606).

The creation call can reach BoxNow and lose its answer (a read timeout, a
5xx from a proxy). The row then has no ``parcel_id``, while BoxNow holds a
delivery request under the order's ``orderNumber``:

- the retry sends the same ``orderNumber`` and BoxNow answers P410 ("Order
  number conflict", API Manual v7.2, §5, p. 21). The parcel is looked up by
  ``orderNumber`` (``GET /api/v1/parcels?orderNumber=``, §6.5.3, p. 45) and
  taken over, instead of reported as a refusal;
- a cancel of that shipment asks BoxNow the same question and cancels the
  parcel it finds by id (``POST /api/v1/parcels/{id}:cancel``, §3.7, p.
  15). A lookup that fails refuses the cancel; it never counts as "nothing
  there".

A shipment whose creation was never sent (an unpaid order) still cancels
locally with no call. Only the ``requests`` session is faked: the real
``BoxNowClient`` builds every request.
"""

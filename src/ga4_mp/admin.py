from django.contrib import admin

from admin.event_log import OrderEventLogAdmin
from ga4_mp.models import Ga4MpEventLog


@admin.register(Ga4MpEventLog)
class Ga4MpEventLogAdmin(OrderEventLogAdmin):
    pass

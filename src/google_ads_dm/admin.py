from django.contrib import admin

from admin.event_log import OrderEventLogAdmin
from google_ads_dm.models import GoogleAdsDmEventLog


@admin.register(GoogleAdsDmEventLog)
class GoogleAdsDmEventLogAdmin(OrderEventLogAdmin):
    search_fields = (*OrderEventLogAdmin.search_fields, "request_id")
    readonly_fields = (*OrderEventLogAdmin.readonly_fields, "request_id")

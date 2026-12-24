from django.dispatch import Signal

#: Sent once for a write of many redirects, with ``paths``: the old addresses
#: whose answer changed. Such a write sends no ``post_save``.
redirects_changed = Signal()

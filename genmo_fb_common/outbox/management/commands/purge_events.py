"""
G-131: delete sent outbox events and handled event ids past their time (see
outbox.service.purge_old). The outbox worker does this once a day; this is for doing it by hand.

    python manage.py purge_events
"""

from django.core.management.base import BaseCommand

from genmo_fb_common.outbox.service import purge_old


class Command(BaseCommand):
    help = (
        "Delete sent outbox events and handled event ids past their retention (G-131)."
    )

    def handle(self, *args, **options):
        self.stdout.write(str(purge_old()))

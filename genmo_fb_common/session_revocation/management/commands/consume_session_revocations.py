"""
COM-045: listen for `user.session.ended` and keep ended sessions in the cache, so the token
middleware refuses their tokens at once.

    python manage.py consume_session_revocations --queue account-service.session-revocations

Runs until stopped, as its own process next to `publish_outbox`.
"""

from django.core.management.base import BaseCommand

from genmo_fb_common.session_revocation import consumer


class Command(BaseCommand):
    help = "Refuse the tokens of sessions that ended at identity-service (COM-045)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--queue",
            required=True,
            help="this service's queue, e.g. account-service.session-revocations",
        )

    def handle(self, *args, queue, **options):
        self.stdout.write(f"listening on {queue}")
        consumer.run(queue)

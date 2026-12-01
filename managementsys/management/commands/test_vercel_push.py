from datetime import datetime, timezone

from django.core.management.base import BaseCommand

from managementsys.vercel_push import ingest_secret, ingest_url, send


class Command(BaseCommand):
    help = (
        'Check the link to the Vercel dashboard: reports the URL and whether a '
        'secret is configured, then (with --send) posts one test check-in.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--send', action='store_true',
            help='Actually post a test event. It is a check-in, so it adds 1 to '
                 "today's check-in count on the dashboard and touches no revenue.",
        )

    def handle(self, *args, **options):
        url = ingest_url()
        self.stdout.write(f'Ingest URL: {url or "(not set — CPMS_VERCEL_URL)"}')
        if not ingest_secret():
            self.stdout.write('FAILED: CPMS_INGEST_SECRET is not set — check your .env file.')
            return
        self.stdout.write('Secret:     set')

        if not options['send']:
            self.stdout.write('Config looks complete. Re-run with --send to post a test event.')
            return

        ok, detail = send({
            'event_type':   'checkin',
            'timestamp':    datetime.now(timezone.utc).isoformat(),
            'patient_name': 'Test push (test_vercel_push)',
            'patient_no':   None,
            'payload':      {'test': True},
        }, timeout=10)
        self.stdout.write('SUCCESS' if ok else f'FAILED: {detail}')

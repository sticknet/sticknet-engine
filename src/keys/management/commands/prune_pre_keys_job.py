"""
The scheduled form of the library's `prune_pre_keys`: runs it under a PostgreSQL advisory lock so that the cron job
installed on every instance of the environment prunes once a day, whichever instance fires first. Arguments are
passed through to `prune_pre_keys`.
"""
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import connection

# Any fixed 64-bit value; it only has to be the same on every instance and unused by anything else.
LOCK_KEY = 0x5354_4943_4b50_5245  # "STICKPRE"


class Command(BaseCommand):
    help = "Runs prune_pre_keys if no other instance is running it right now (advisory lock); use it from cron."

    def add_arguments(self, parser):
        parser.add_argument('--days', default=None)
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_try_advisory_lock(%s)', [LOCK_KEY])
            if not cursor.fetchone()[0]:
                self.stdout.write('prune_pre_keys_job: another instance holds the lock, nothing to do here')
                return
            try:
                passthrough = []
                if options['days'] is not None:
                    passthrough += ['--days', str(options['days'])]
                if options['apply']:
                    passthrough.append('--apply')
                call_command('prune_pre_keys', *passthrough, stdout=self.stdout, stderr=self.stderr)
            finally:
                cursor.execute('SELECT pg_advisory_unlock(%s)', [LOCK_KEY])

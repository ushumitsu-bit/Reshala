import concurrent.futures
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from diagnostics.probe_jobs import ProbeError, ProbeLedger


class CountLimitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = ProbeLedger(Path(self.tmp.name) / 'ledger.sqlite')
        self.now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc).timestamp()

    def reserve(self, fingerprint, ticket, *, now=None, **limits):
        return self.ledger.reserve(account='shared', fingerprint=fingerprint, request='{}',
            target_id='target', operator='MTS', region='pfo', amount=20, monthly_limit=50000,
            now=self.now if now is None else now, cache_ttl=1800, ticket_hash=ticket,
            **limits)

    def test_daily_count_counts_existing_and_unknown_jobs_but_reuse_is_free(self):
        for n in range(5):
            self.reserve(str(n), format(n, '064x'), daily_jobs=5, monthly_jobs=100, ticket_cooldown=21600)
        with self.assertRaises(ProbeError):
            self.reserve('new', 'a' * 64, daily_jobs=5, monthly_jobs=100, ticket_cooldown=21600)
        _, reused = self.reserve('0', 'b' * 64, daily_jobs=5, monthly_jobs=100, ticket_cooldown=21600)
        self.assertTrue(reused)

    def test_ticket_cooldown_is_staff_independent_and_survives_restart(self):
        self.reserve('one', 'a' * 64, daily_jobs=5, monthly_jobs=100, ticket_cooldown=21600)
        self.ledger = ProbeLedger(self.ledger.path)
        with self.assertRaises(ProbeError):
            self.reserve('two', 'a' * 64, now=self.now + 21599, daily_jobs=5, monthly_jobs=100,
                         ticket_cooldown=21600)
        _, reused = self.reserve('two', 'a' * 64, now=self.now + 21600, daily_jobs=5,
                                 monthly_jobs=100, ticket_cooldown=21600)
        self.assertFalse(reused)

    def test_day_rollover_uses_moscow_midnight(self):
        before = datetime(2026, 12, 10, 20, 59, 59, tzinfo=timezone.utc).timestamp()
        self.reserve('old', 'a' * 64, now=before, daily_jobs=1, monthly_jobs=100, ticket_cooldown=21600)
        self.reserve('new', 'b' * 64, now=before + 1, daily_jobs=1, monthly_jobs=100, ticket_cooldown=21600)
        usage = self.ledger.usage('shared', before + 1)
        self.assertEqual((usage['daily_count'], usage['monthly_count'], usage['spent_kopeks']), (1, 2, 40))

    def test_month_count_applies_even_when_day_changes(self):
        for n in range(100):
            self.reserve(str(n), format(n, '064x'), monthly_jobs=100)
        with self.assertRaises(ProbeError): self.reserve('new', 'a' * 64, monthly_jobs=100)

    def test_parallel_reservations_cannot_exceed_shared_daily_cap(self):
        def reserve(n):
            try:
                self.reserve(str(n), format(n, '064x'), daily_jobs=5, monthly_jobs=100, ticket_cooldown=21600)
                return True
            except ProbeError:
                return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            accepted = list(pool.map(reserve, range(20)))
        self.assertEqual(sum(accepted), 5)


if __name__ == '__main__': unittest.main()

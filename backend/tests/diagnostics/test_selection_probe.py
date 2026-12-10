import types
import unittest
from unittest.mock import AsyncMock, Mock

from diagnostics.bscheker_preview import Target, Unit
from diagnostics.probe_jobs import ProbeError, ProbeOutcome
from diagnostics.probe_selection import HostOption, host_alias, selection_id
from diagnostics.selection_probe import SelectionProbe
from diagnostics.shared_probe_broker import BrokerQuote


class SelectionProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ids = {'staff_id': 5, 'client_id': 123, 'chat_id': -99, 'ticket_id': 7}
        self.target = Target('edge.example.com', 443)
        self.alias = host_alias('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', self.target)
        self.unit = Unit('mts|пфо|on', 'МТС', 'pfo')
        self.selection = selection_id(self.alias, self.unit)
        self.host = HostOption(self.alias, 'Germany LTE', self.target)
        self.row = {'history': [], 'probe_session': {'target_id': self.selection, 'quote_id': 'quote'}}
        self.db = types.SimpleNamespace(tickets=types.SimpleNamespace(find_one=Mock(return_value=self.row)))
        self.broker = types.SimpleNamespace(catalog=AsyncMock(return_value=({self.alias: self.target}, [(self.unit, True)])),
            quote=AsyncMock(return_value=BrokerQuote('quote', self.alias, 'pfo', 20)),
            start_quoted=AsyncMock(return_value=ProbeOutcome('job', 'unknown')),
            receipt=AsyncMock(return_value=ProbeOutcome('job', 'unknown')))
        self.source = types.SimpleNamespace(get=AsyncMock(return_value=[self.host]))
        self.adapter = SelectionProbe(project='saccess', db=self.db, is_staff=lambda staff: staff == 5,
            broker=self.broker, targets={}, catalog=[], allowed_chat_ids={-99}, host_source=self.source)

    async def test_exact_choice_is_quoted_and_rechecked_before_payment(self):
        quote = await self.adapter.quote(**self.ids, selected_target_id=self.selection)
        self.assertEqual(quote.state, 'ready')
        await self.adapter.start_quoted(**self.ids, quote_id='quote')
        self.assertEqual(self.source.get.await_count, 2)
        self.broker.start_quoted.assert_awaited_once()

    async def test_changed_host_or_unavailable_point_never_spends(self):
        self.source.get.return_value = []
        with self.assertRaises(ProbeError): await self.adapter.start_quoted(**self.ids, quote_id='quote')
        self.source.get.return_value = [self.host]
        self.broker.catalog.return_value = ({self.alias: self.target}, [(self.unit, False)])
        with self.assertRaises(ProbeError): await self.adapter.start_quoted(**self.ids, quote_id='quote')
        self.broker.start_quoted.assert_not_awaited()

    async def test_receipt_remains_available_when_point_goes_offline(self):
        self.broker.catalog.return_value = ({self.alias: self.target}, [(self.unit, False)])
        await self.adapter.receipt(**self.ids, selected_target_id=self.selection, quote_id='quote')
        self.broker.receipt.assert_awaited_once()
        self.source.get.assert_not_awaited()

    async def test_staff_and_ticket_are_rechecked(self):
        self.db.tickets.find_one.return_value = None
        with self.assertRaises(ProbeError): await self.adapter.choices(**self.ids)
        self.broker.catalog.assert_not_awaited()


if __name__ == '__main__': unittest.main()

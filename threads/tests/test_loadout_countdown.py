import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from state import SharedState
from threads.utilities import loadout_ticker
from threads.utilities.loadout_ticker import LoadoutTicker

TICKER_ID = 4
CASSIOPEIA_BASE = 69000
SPIRIT_BLOSSOM = 69009


class LoadoutCountdownTests(unittest.TestCase):
    """The injection takes the selection at the threshold of the loadout countdown"""

    def setUp(self):
        self.state = SharedState()
        self.state.phase = 'FINALIZATION'
        self.state.current_ticker = TICKER_ID
        self.state.loadout_countdown_active = True
        self.state.loadout_t0 = time.monotonic()
        self.state.loadout_left0_ms = 300
        self.manager = MagicMock()
        lcu = SimpleNamespace(session={})
        self.ticker = LoadoutTicker(
            lcu, self.state, hz=100, fallback_ms=0, ticker_id=TICKER_ID, injection_manager=self.manager,
        )
        self.ticker.skin_name_resolver = MagicMock()
        self.ticker.skin_name_resolver.resolve_injection_name.return_value = 'skin_1001'
        self.ticker.injection_trigger = MagicMock()
        log = patch.object(loadout_ticker, 'log')
        log.start()
        self.addCleanup(log.stop)

    def _inject(self, *_):
        self.state.last_hover_written = True

    def test_a_skin_changed_after_the_threshold_is_ignored(self):
        self.state.loadout_left0_ms = 400
        self.state.skin_write_ms = 300
        self.state.last_hovered_skin_id = SPIRIT_BLOSSOM

        def inject_then_change(*_):
            self.state.last_hover_written = True
            self.state.last_hovered_skin_id = CASSIOPEIA_BASE + 20  # picked right after

        self.ticker.injection_trigger.trigger_injection.side_effect = inject_then_change
        self.ticker.run()

        self.ticker.injection_trigger.trigger_injection.assert_called_once()
        self.assertEqual(self.ticker.injection_trigger.trigger_injection.call_args[0][0], 'skin_1001')
        ignored = [
            call for call in loadout_ticker.log.info.call_args_list
            if 'changed after the injection threshold' in call[0][0]
        ]
        self.assertEqual(len(ignored), 1)
        self.assertIn('skin_1001 is applied', ignored[0][0][0])


if __name__ == '__main__':
    unittest.main()

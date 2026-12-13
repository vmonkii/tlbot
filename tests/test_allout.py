import unittest
from bot.models import UserConfig, ALWAYS_IN_MODES, SUPPORTED_STRATEGY_MODES
from bot.allout import AllOutScanner
from bot.brain import Brain

class TestAllOutSetups(unittest.TestCase):
    def test_allout_gets_all_setups(self):
        config = UserConfig(broker="crypto_paper")
        brain = Brain()
        scanner = AllOutScanner(user_id=1, config=config, brain=brain, settings={"style": "all"})
        for m in SUPPORTED_STRATEGY_MODES:
            self.assertIn(m, scanner.modes)
        self.assertEqual(len(scanner.modes), len(SUPPORTED_STRATEGY_MODES))

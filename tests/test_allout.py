import dataclasses
from bot.models import StrategySettings
import re

def test_inspect():
    f_names = [f.name for f in dataclasses.fields(StrategySettings) if 'trail' in f.name]
    with open('bot/allout.py') as f:
        allout_content = f.read()
    allout_matches = [m.start() for m in re.finditer(r'trail', allout_content, re.IGNORECASE)]
    assert not f_names, f"StrategySettings has trail fields: {f_names}"
    assert not allout_matches, f"allout.py has trail references: {allout_matches}"

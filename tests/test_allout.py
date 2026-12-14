import dataclasses
from bot.models import StrategySettings
import re

def test_inspect():
    f_names = [f.name for f in dataclasses.fields(StrategySettings) if 'trail' in f.name]
    with open('bot/allout.py') as f:
        allout_content = f.read()
    allout_matches = [m.start() for m in re.finditer(r'trail', allout_content, re.IGNORECASE)]
    allout_snippets = [allout_content[max(0, i-40):min(len(allout_content), i+60)].replace('\n', ' ') for i in allout_matches[:10]]
    with open('bot/telegram_app.py') as f:
        tg_content = f.read()
    tg_matches = [m.start() for m in re.finditer(r'settrailing', tg_content, re.IGNORECASE)]
    tg_snippets = [tg_content[max(0, i-40):min(len(tg_content), i+100)].replace('\n', ' ') for i in tg_matches[:5]]
    tg_allout_trail = [m.start() for m in re.finditer(r'allout.*trail|trail.*allout', tg_content, re.IGNORECASE)]
    tg_allout_snippets = [tg_content[max(0, i-40):min(len(tg_content), i+100)].replace('\n', ' ') for i in tg_allout_trail[:5]]
    assert False, f"FIELDS: {f_names} | ALLOUT: {allout_snippets[:5]} | TG_SETTRAIL: {tg_snippets[:3]} | TG_ALLOUT: {tg_allout_snippets}"

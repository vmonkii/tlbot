import random

MUSASHI_NICKNAMES = [
    "Musashi",
    "Mini Moto",
    "Sashi",
    "Miyamoto",
    "Twin-Blade",
    "Kensei",
    "Niten",
    "The Sword Saint",
    "Mushi",
    "Sashi-san",
    "Shinmen",
]

RONIN_NICKNAMES = [
    "Ronin",
    "The Wandering Blade",
    "Shadow Ronin",
    "Lone Wolf",
    "Steel Vagabond",
    "The Drifter",
    "Masterless Blade",
    "Ghost of the Tape",
    "Stray Katana",
    "Wandering Wolf",
]

SCHOLARLY_THINKING_PHRASES = [
    "Musashi sharpens his katana and studies the ancient military scrolls...",
    "Mini Moto grinds ink and contemplates the classical treatises...",
    "Sashi meditates in absolute silence, brewing green tea...",
    "Miyamoto reads the ancient scrolls of strategy with steady breath...",
    "Musashi gazes at the rising sun, pondering the path of mastery...",
    "Mini Moto traces the brushstrokes of ancient calligraphy...",
    "Sashi breathes deeply, clearing the mind of distraction...",
    "Miyamoto weighs tactical advantage and discipline in absolute silence...",
    "Musashi prepares the brush with absolute focus...",
    "Mini Moto observes the quiet flow of the garden stream...",
    "Kensei aligns the five rings of spirit, focus, and discipline...",
    "Niten studies the philosophical balance of the twin ways...",
    "The Sword Saint sits in stillness, polishing the edge of his blade...",
    "Sashi-san hones his craft with patient, scholarly precision...",
    "Shinmen walks the path of the ronin with mindful steps...",
    "The Wandering Blade contemplates the wisdom of the masters...",
    "Shadow Ronin studies the subtle arts of patience and resolve...",
    "Lone Wolf sharpens his blade under the autumn moon...",
    "Steel Vagabond reviews the classical scrolls of strategy...",
    "Ghost of the Sword reflects upon the timeless teachings...",
    "Masterless Blade honors the code of honor, duty, and study...",
]

TRADING_THINKING_PHRASES = [
    "Musashi sharpens his katana and analyzes the market blade...",
    "Mini Moto studies the ancient chart scrolls with intense focus...",
    "Sashi meditates on the bamboo bridge of trend lines...",
    "Miyamoto reads the wind and marks the support levels...",
    "Musashi gazes at the charts, awaiting the perfect market entry...",
    "Mini Moto traces the brushstrokes of the live price action...",
    "Sashi breathes deeply, clearing the mind of market doubt...",
    "Miyamoto weighs risk and reward across the session...",
    "Musashi prepares the market strike with absolute discipline...",
    "Mini Moto observes the silent dance of the candles...",
    "Twin-Blade balances both sides of the order book before striking...",
    "Kensei aligns the five rings of risk, timing, and momentum...",
    "Niten draws dual blades to slice through market noise...",
    "The Sword Saint waits in stillness for liquidity to reveal itself...",
    "Sashi-san trims weak setups with effortless precision...",
    "Shinmen stalks the breakout along the edge of resistance...",
    "The Wandering Blade patrols the charts without fear or bias...",
    "Shadow Ronin tracks institutional footprints through the tape...",
    "Lone Wolf hunts clean asymmetric setups across the session...",
    "Steel Vagabond tests every level before committing a single lot...",
    "Ghost of the Tape slips into the trend before the crowd wakes...",
    "Masterless Blade answers only to price, volume, and discipline...",
]

def get_musashi_nickname() -> str:
    return random.choice(MUSASHI_NICKNAMES)

def get_ronin_nickname() -> str:
    return random.choice(RONIN_NICKNAMES)

def get_ronin_thinking_status(context: str = "general") -> str:
    ctx = (context or "general").lower()
    if any(k in ctx for k in ["trade", "trading", "chart", "market", "price", "order", "level", "setup", "candle", "trend", "liquidity", "tape"]):
        return random.choice(TRADING_THINKING_PHRASES)
    return random.choice(SCHOLARLY_THINKING_PHRASES)

def get_thinking_status(context: str = "general") -> str:
    return get_ronin_thinking_status(context)

def get_random_thinking_status(context: str = "general") -> str:
    return get_ronin_thinking_status(context)

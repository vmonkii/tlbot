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

RONIN_THINKING_PHRASES = [
    "Musashi sharpens his katana and analyzes the market blade...",
    "Mini Moto studies the ancient chart scrolls with intense focus...",
    "Sashi meditates on the bamboo bridge of trend lines...",
    "Miyamoto reads the wind and marks the support levels...",
    "Musashi gazes at the rising sun, awaiting the perfect entry...",
    "Mini Moto traces the brushstrokes of the price action...",
    "Sashi breathes deeply, clearing the mind of market doubt...",
    "Miyamoto weighs tactical advantage in absolute silence...",
    "Musashi prepares the strike with absolute discipline...",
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

def get_ronin_thinking_status() -> str:
    return random.choice(RONIN_THINKING_PHRASES)

def get_thinking_status() -> str:
    return get_ronin_thinking_status()

def get_random_thinking_status() -> str:
    return get_ronin_thinking_status()

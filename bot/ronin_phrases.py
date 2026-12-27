import random

# Legacy names are kept so existing imports keep working; the visible text is Nova themed.
MUSASHI_NICKNAMES = [
    "Nova",
    "Nova Prime",
    "Nova Core",
    "Nova Mind",
    "Nova Spark",
    "Nova Star",
    "Nova Wave",
    "Nova Echo",
    "Nova Flux",
    "Nova Pilot",
    "Nova Sentinel",
]

RONIN_NICKNAMES = [
    "Nova",
    "Nova Prime",
    "Nova Scout",
    "Nova Watcher",
    "Nova Pulse",
    "Nova Vector",
    "Nova Beacon",
    "Nova Drift",
    "Nova Helix",
    "Nova Orbit",
]

SCHOLARLY_THINKING_PHRASES = [
    "Nova Prime aligns her neural pathways and reviews the mission plan...",
    "Nova scans the knowledge graph for the strongest signals...",
    "Nova Core quiets the noise and focuses on the main objective...",
    "Nova Prime weighs every specialist's view with steady calm...",
    "Nova checks the facts, dates and sources before she answers...",
    "Nova Mind links the pieces into one clear plan...",
    "Nova Core runs a quick sanity check on the request...",
    "Nova Prime tunes her agents for a sharper answer...",
    "Nova gathers context from the bot state and past lessons...",
    "Nova Sentinel checks the guardrails before moving...",
    "Nova Spark tests a few angles and keeps the useful ones...",
    "Nova Star looks for the simplest path to the answer...",
    "Nova Wave sorts signal from noise across the team...",
    "Nova Echo recalls the last decision and checks it still fits...",
    "Nova Flux balances speed with care...",
    "Nova Pilot lays out the next steps in order...",
    "Nova Prime takes a breath and thinks it through...",
    "Nova Mind merges the specialist notes into one voice...",
    "Nova Core verifies the numbers before speaking...",
    "Nova Prime prepares a short, direct answer...",
    "Nova Sentinel clears the checklist and readies the reply...",
]

TRADING_THINKING_PHRASES = [
    "Nova Prime scans the market structure and risk rails...",
    "Nova checks the setup quality, invalidation and position size...",
    "Nova Core reviews the daily loss limit and trade cap...",
    "Nova weighs the trend, volatility and session timing...",
    "Nova studies the levels and waits for clean confirmation...",
    "Nova reviews the fees, costs and expectancy before the call...",
    "Nova Prime checks the live book and today's closed trades...",
    "Nova Sentinel verifies the risk before any idea...",
    "Nova Spark looks for the highest-quality setup on the board...",
    "Nova Star weighs the bull case against the bear case...",
    "Nova Wave reads momentum and volume together...",
    "Nova Echo checks whether this setup already worked today...",
    "Nova Flux keeps the plan flexible and the risk fixed...",
    "Nova Pilot maps entry, exit and the next review point...",
    "Nova Prime checks the news backdrop before answering...",
    "Nova Mind merges market, news and risk into one view...",
    "Nova Core keeps discipline first and hype out...",
    "Nova Sentinel marks what would make the idea wrong...",
    "Nova Prime compares the setup with the best historical edge...",
    "Nova checks the spread and execution before a trade plan...",
    "Nova Prime keeps one eye on capital protection...",
    "Nova Core turns the review into one clear next step...",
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

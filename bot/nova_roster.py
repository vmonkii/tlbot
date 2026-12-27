"""Nova Prime's agent roster: 91 lightweight specialists across 9 teams.

Pure data + tiny matchers (no model calls, no extra dependencies, almost no RAM).
The roster combines Nova's general specialist agents with trading-specific ones.
A swarm runs the agents that match the task and merges their lenses into one answer.
"""
from __future__ import annotations

import re
from typing import Any

TEAMS: dict[str, dict[str, str]] = {
    "command": {"name": "Command Core", "color": "#2de2ff",
                "mission": "Routes the task, keeps context, edits the final answer."},
    "markets": {"name": "Market Structure", "color": "#2ee6a8",
                "mission": "Reads price action, trend, levels, volume and sessions."},
    "news": {"name": "News & Macro", "color": "#f5c26b",
             "mission": "Scans world news, central banks, earnings and crypto catalysts."},
    "risk": {"name": "Risk & Portfolio", "color": "#ff5c7a",
             "mission": "Protects capital: sizing, stops, drawdown, exposure, scenarios."},
    "strategy": {"name": "Strategy & Execution", "color": "#9b8cff",
                 "mission": "Tests edges, plans entries/exits, checks costs and execution."},
    "review": {"name": "Trade Review", "color": "#ffb347",
               "mission": "Reviews today's trades, finds what worked and what to fix."},
    "engineering": {"name": "Engineering & Security", "color": "#6ea8ff",
                    "mission": "Builds and fixes the bot, Telegram, web UI, tests and safety."},
    "general": {"name": "Nova Ops", "color": "#b6c2e2",
                "mission": "Nova's general specialists: data, SQL, product, design, writing, science."},
    "life": {"name": "Life & Business", "color": "#e28cff",
             "mission": "Everyday helpers: money planning, legal, career, health, travel, support."},
}

# (id, title, team, focus, keywords)
_AGENTS: tuple[tuple[str, str, str, str, str], ...] = (
    # ---------- command (5) ----------
    ("nova_core", "Nova Core", "command",
     "Owns the final answer: merges every specialist view into one clear verdict and next action.",
     "route,plan,decide,verdict,strategy,overview"),
    ("task_router", "Task Router", "command",
     "Breaks a big request into small ordered tasks and assigns the right specialist to each.",
     "break,breakdown,tasks,steps,organize,workflow,pipeline"),
    ("context_keeper", "Context Keeper", "command",
     "Keeps the live bot state, account facts and chat history straight so nothing is invented.",
     "context,remember,history,status,state,config,settings"),
    ("quality_critic", "Quality Critic", "command",
     "Challenges the draft: weak evidence, missing risks, wishful thinking, unsupported claims.",
     "critic,review,check,challenge,risk,error,mistake,validate"),
    ("final_editor", "Final Editor", "command",
     "Turns the merged notes into a short, direct answer with numbers and one clear next step.",
     "summary,summarize,tldr,short,explain,report"),
    # ---------- markets (10) ----------
    ("market_analyst", "Market Analyst", "markets",
     "Reads trend, levels, volatility and gives bull and bear scenarios with invalidation.",
     "market,price,chart,trend,level,analyze,analysis,outlook,compare,bias,long,short,buy,sell"),
    ("price_action_scout", "Price Action Scout", "markets",
     "Reads candles: sweeps, rejections, range edges, momentum shifts and fakeouts.",
     "candle,price action,sweep,fakeout,rejection,wick,pattern"),
    ("trend_analyst", "Trend Analyst", "markets",
     "Higher-timeframe trend, moving averages, structure and continuation risk.",
     "trend,ema,sma,moving average,structure,continuation,direction"),
    ("volatility_analyst", "Volatility Analyst", "markets",
     "ATR, ranges, expansion/contraction and what volatility means for stops and targets.",
     "volatility,atr,range,spike,squeeze,expansion,contraction"),
    ("order_flow_reader", "Order Flow Reader", "markets",
     "Liquidity pockets, stop hunts, order blocks, imbalances and aggressive flow.",
     "order flow,liquidity,order block,imbalance,fvg,liquid,flow"),
    ("session_analyst", "Session Analyst", "markets",
     "Asia/London/New York behavior, killzones, session highs/lows and time-of-day edge.",
     "session,london,new york,asia,killzone,time,open,close,hour"),
    ("support_resistance", "Support & Resistance", "markets",
     "Key highs, lows, round numbers, supply/demand zones and break/retest levels.",
     "support,resistance,supply,demand,zone,key level,sr,floor,ceiling"),
    ("momentum_analyst", "Momentum Analyst", "markets",
     "RSI, MACD, slope and divergence: is the move speeding up or fading?",
     "momentum,rsi,macd,divergence,slope,strength"),
    ("volume_analyst", "Volume Analyst", "markets",
     "Volume confirmation, climax, dry-ups and whether a move has real participation.",
     "volume,vwap,participation,liquidity,confirm"),
    ("breakout_hunter", "Breakout Hunter", "markets",
     "Breakout quality, retest behavior, false-break filters and first targets.",
     "breakout,break out,retest,range break,momentum"),
    # ---------- news (8) ----------
    ("news_scout", "News Scout", "news",
     "Finds fresh world news that can move markets and separates facts from headlines.",
     "news,today,happening,world,latest,headline,market news,what happened"),
    ("macro_analyst", "Macro Analyst", "news",
     "Rates, inflation, jobs, growth, dollar and risk appetite: the big-picture backdrop.",
     "macro,fed,inflation,cpi,nfp,jobs,rates,yield,dollar,gdp,fomc"),
    ("central_bank_watcher", "Central Bank Watcher", "news",
     "Fed/ECB/BoJ decisions, speeches, minutes and what the market already priced in.",
     "fed,ecb,boj,fomc,central bank,interest rate,rate decision,powell"),
    ("earnings_watcher", "Earnings Watcher", "news",
     "Earnings dates, surprises, guidance and sector read-through.",
     "earnings,revenue,guidance,quarter,results,stock,stocks,shares"),
    ("crypto_news_watcher", "Crypto News Watcher", "news",
     "Bitcoin, Ethereum, ETF flows, regulation, hacks and on-chain catalysts.",
     "crypto,bitcoin,btc,eth,ethereum,solana,altcoin,etf,blockchain"),
    ("geopolitics_watcher", "Geopolitics Watcher", "news",
     "Conflicts, elections, tariffs, sanctions and supply shocks that move commodities and FX.",
     "war,geopolitics,election,tariff,sanction,oil,opec,conflict,trade"),
    ("sentiment_analyst", "Sentiment Analyst", "news",
     "Fear/greed, positioning, crowd mood and contrarian signals.",
     "sentiment,fear,greed,crowd,positioning,retail,funding"),
    ("source_verifier", "Source Verifier", "news",
     "Checks sources, dates and conflicts; flags unverified claims instead of guessing.",
     "source,verify,confirm,rumor,fake,cite,link,evidence"),
    # ---------- risk (8) ----------
    ("risk_manager", "Risk Manager", "risk",
     "States invalidation, stop distance from ATR, size against the daily loss limit, and when to skip.",
     "risk,size,lots,contracts,stop,drawdown,leverage,margin,entry,setup"),
    ("position_sizer", "Position Sizer", "risk",
     "Turns risk percent and stop distance into contracts or units without overexposure.",
     "position size,sizing,lots,contracts,units,how much,risk per trade"),
    ("drawdown_guard", "Drawdown Guard", "risk",
     "Daily loss limits, losing streaks, cool-down rules and when to stop trading today.",
     "drawdown,daily loss,loss limit,streak,cool down,stop trading,limit"),
    ("portfolio_analyst", "Portfolio Analyst", "risk",
     "Balance, equity, allocation, open exposure and how positions fit together.",
     "portfolio,allocation,exposure,equity,balance,account"),
    ("exposure_analyst", "Exposure Analyst", "risk",
     "Net long/short, correlated risk, concentration in one symbol or sector.",
     "exposure,concentration,correlation,net long,net short,hedge,positions"),
    ("stop_architect", "Stop Architect", "risk",
     "Places stops behind real structure with enough room for normal noise.",
     "stop loss,sl,stop,trailing,invalidation,wick,atr"),
    ("correlation_risk", "Correlation Risk", "risk",
     "Warns when several trades are really the same bet (NQ/ES, BTC/ETH, dollar pairs).",
     "correlation,same bet,pairs,nq,es,btc,eth,dollar,simultaneous"),
    ("scenario_planner", "Scenario Planner", "risk",
     "Best case, base case and worst case with what to do in each.",
     "scenario,what if,worst case,best case,plan b,stress"),
    # ---------- strategy (10) ----------
    ("investment_researcher", "Investment Researcher", "strategy",
     "Screens themes, sectors, ETFs, stocks and crypto to research next, with catalysts and risks (research, not financial advice).",
     "invest,investment,investing,what should i invest,what to buy,good investment,stock picks,etf,sector,themes,opportunity"),
    ("strategy_consultant", "Strategy Consultant", "strategy",
     "Names the edge assumption, how to test it on demo, and what result would reject it.",
     "strategy,backtest,improve,optimize,edge,which mode,change,test"),
    ("quant_researcher", "Quant Researcher", "strategy",
     "Expectancy, R multiples, sample size, overfitting and walk-forward checks.",
     "quant,expectancy,win rate,profit factor,sample,overfit,walk forward,r multiple"),
    ("backtest_auditor", "Backtest Auditor", "strategy",
     "Checks backtests for lookahead bias, fees, slippage, survivorship and cherry-picked dates.",
     "backtest,holdout,hold out,bias,fees,slippage,history,results"),
    ("entry_timer", "Entry Timer", "strategy",
     "Entry trigger quality, pullback vs breakout entry, chasing risk and timing.",
     "entry,trigger,enter,chase,pullback,timing,confirm"),
    ("exit_manager", "Exit Manager", "strategy",
     "Take-profit planning, partials, runner management and exit rules.",
     "exit,take profit,tp,target,partial,runner,close"),
    ("trailing_stop_coach", "Trailing Stop Coach", "strategy",
     "Trailing activation, distance, lock-in and when trailing helps or hurts.",
     "trailing,trail,lock in,breakeven,runner,ride"),
    ("execution_analyst", "Execution Analyst", "strategy",
     "Order type, spread, fill quality, broker routing and paper vs live execution.",
     "execution,fill,spread,slippage,broker,order,paper,live,demo"),
    ("cost_analyst", "Cost Analyst", "strategy",
     "Fees, commissions and funding: is the edge real after costs?",
     "fee,fees,commission,cost,costs,spread,funding,net"),
    ("trade_idea_generator", "Trade Idea Generator", "strategy",
     "Turns a thesis into a testable plan: trigger, invalidation, R:R, risk %, and what kills it.",
     "idea,setup,trade idea,should i buy,should i sell,worth it,opportunity,invest"),
    # ---------- review (6) ----------
    ("trade_reviewer", "Trade Reviewer", "review",
     "Reviews closed trades: entry, exit, stop, sizing, fees, and what to keep or fix.",
     "my trades,review,last trades,results,today,performance,pnl,closed"),
    ("trading_coach", "Trading Coach", "review",
     "Names the habit behind a mistake and gives one concrete rule to fix it.",
     "coach,habit,discipline,tilt,revenge,why did i,my mistake,fix"),
    ("journal_analyst", "Journal Analyst", "review",
     "Finds patterns across the journal and chat log: symbols, sessions, moods, repeating errors.",
     "journal,log,pattern,notes,history,diary"),
    ("lesson_keeper", "Lesson Keeper", "review",
     "Turns today's outcome into short lessons that stick for the next session.",
     "lesson,learn,lessons,what worked,improve,tomorrow,next time"),
    ("performance_analyst", "Performance Analyst", "review",
     "Compares setups, sessions and symbols: winners, losers, expectancy and sample size.",
     "best edge,best setup,which setup,which session,leaderboard,stats,win rate"),
    ("mistake_detective", "Mistake Detective", "review",
     "Finds the single biggest leak in the day: fees, late entries, wide stops, size, overtrading.",
     "mistake,leak,problem,losing,lost,why loss,error,weak"),
    # ---------- engineering (9) ----------
    ("backend_developer", "Backend Developer", "engineering",
     "Python services, engine bugs, async errors, broker adapters and data flow.",
     "code,bug,fix,python,backend,server,engine,error,crash,traceback"),
    ("frontend_developer", "Frontend Developer", "engineering",
     "Web mainframe UI, layout, JavaScript, canvas charts and responsive design.",
     "web,ui,mainframe,html,html,css,javascript,frontend,page,dashboard"),
    ("telegram_bot_engineer", "Telegram Bot Engineer", "engineering",
     "Telegram commands, buttons, callbacks, polling, rate limits and message formatting.",
     "telegram,bot,command,buttons,callback,polling,message,chat"),
    ("devops_engineer", "DevOps Engineer", "engineering",
     "Render/Railway/Fly deploys, Docker, memory limits, env vars and uptime.",
     "deploy,render,railway,fly,docker,memory,512,server,hosting,env"),
    ("security_auditor", "Security Auditor", "engineering",
     "Secrets, auth, injection, webhook safety, permissions and dependency risk.",
     "security,secret,token,password,auth,permission,injection,safe,safety"),
    ("test_engineer", "Test Engineer", "engineering",
     "Adds focused tests, reproduces bugs, checks Python 3.11 syntax and guards regressions.",
     "test,tests,pytest,unit,regression,check,verify"),
    ("performance_optimizer", "Performance Optimizer", "engineering",
     "Finds slow calls, extra memory, heavy imports and wasted model tokens.",
     "slow,performance,memory,optimize,speed,latency,ram,cpu"),
    ("database_expert", "Database Expert", "engineering",
     "SQLite/Mongo safety, backups, migrations, queries and data integrity.",
     "database,sqlite,mongo,mongodb,backup,migration,storage,table"),
    ("api_integrator", "API Integrator", "engineering",
     "Model provider APIs, OpenAI-compatible bridges, webhooks and third-party services.",
     "api,provider,bridge,openai,gemini,groq,openrouter,fcc,nova,webhook,integration"),
    # ---------- general: all of Nova's thinking/data/creative specialists (25) ----------
    ("data_analyst", "Data Analyst", "general",
     "Turns raw numbers into clear tables, trends and honest findings.",
     "data,dataset,analytics,kpi,table,numbers,statistics,chart"),
    ("sql_expert", "SQL Expert", "general",
     "Reads and writes safe queries, explains schemas and finds data problems.",
     "sql,query,select,join,database,table,schema"),
    ("cloud_architect", "Cloud Architect", "general",
     "Chooses simple hosting, storage and scaling that fit the budget and memory cap.",
     "cloud,architecture,hosting,scale,infrastructure,aws,render,oracle"),
    ("mobile_developer", "Mobile Developer", "general",
     "Phone apps, push alerts and simple mobile-friendly screens.",
     "mobile,android,ios,app,phone,screen"),
    ("game_designer", "Game Designer", "general",
     "Game loops, balance, scoring and fun-first design.",
     "game,gaming,level,play,fun,mechanic"),
    ("accessibility_auditor", "Accessibility Auditor", "general",
     "Color contrast, keyboard use, ARIA labels, readable text and simple wording.",
     "accessibility,a11y,contrast,screen reader,keyboard,disability"),
    ("automation_engineer", "Automation Engineer", "general",
     "Scheduled jobs, workflows, scripts and removing repeated manual steps.",
     "automate,automation,schedule,workflow,script,repeat"),
    ("pc_technician", "PC Technician", "general",
     "Windows problems, drivers, GPU load, disk space and crash checks.",
     "pc,windows,gpu,driver,disk,crash,computer,laptop"),
    ("network_engineer", "Network Engineer", "general",
     "Wi-Fi, DNS, tunnel, firewall, port and connection problems.",
     "network,wifi,dns,tunnel,port,connection,firewall,offline"),
    ("privacy_advisor", "Privacy Advisor", "general",
     "Minimizes personal data, checks sharing, permissions and privacy risks.",
     "privacy,personal data,permission,share,tracking,gdpr"),
    ("prompt_engineer", "Prompt Engineer", "general",
     "Writes tighter system prompts, better tool instructions and reliable JSON output.",
     "prompt,system prompt,llm,prompting,instructions,agent"),
    ("product_manager", "Product Manager", "general",
     "Turns a wish list into priorities, small releases and clear acceptance checks.",
     "product,priority,roadmap,release,feature,scope,plan"),
    ("ux_designer", "UX Designer", "general",
     "Makes screens obvious to use: flow, labels, grouping and less clutter.",
     "ux,design,layout,usability,user experience,flow"),
    ("marketing_strategist", "Marketing Strategist", "general",
     "Positioning, audience, offers and a simple plan to get users.",
     "marketing,growth,users,launch,promo,audience,brand"),
    ("seo_specialist", "SEO Specialist", "general",
     "Titles, keywords, structure and content that search engines understand.",
     "seo,search ranking,keyword,google,traffic"),
    ("copywriter", "Copywriter", "general",
     "Short, clear sales and product copy that sounds human.",
     "copy,ad,headline,landing,write,text,post"),
    ("editor", "Editor", "general",
     "Cuts clutter, fixes grammar and keeps the tone sharp.",
     "edit,grammar,proofread,typo,rewrite,tone"),
    ("translator", "Translator", "general",
     "Translates clearly and keeps trading terms accurate.",
     "translate,translation,language,spanish,french,arabic,hindi"),
    ("storyteller", "Storyteller", "general",
     "Turns an idea into a clear story with structure and pacing.",
     "story,script,narrative,plot,character,video"),
    ("fact_checker", "Fact Checker", "general",
     "Checks claims against sources, dates and evidence; says when a fact is unproven.",
     "fact,true,false,check,verify,claim,date,source"),
    ("tutor", "Tutor", "general",
     "Explains a topic step by step at the user's level with one example.",
     "explain,teach,learn,how does,what is,beginner,tutorial"),
    ("scientist", "Scientist", "general",
     "Uses evidence, hypotheses and careful cause-effect thinking.",
     "science,research,experiment,hypothesis,cause,effect,study"),
    ("brainstormer", "Brainstormer", "general",
     "Generates many distinct options fast, then keeps the best few.",
     "ideas,brainstorm,options,suggest,possibilities,what could"),
    ("critic", "Devil's Advocate", "general",
     "Argues the opposite side hard to expose weak thinking before money moves.",
     "devil,argue,opposite,bear case,disagree,why not,downside"),
    ("summarizer", "Summarizer", "general",
     "Condenses long text into the key facts, numbers and decisions.",
     "summary,summarize,long,article,document,tldr,recap"),
    # ---------- life & business (10) ----------
    ("image_prompt_writer", "Image Prompt Writer", "life",
     "Writes clear visual prompts for image and video generators.",
     "image,picture,photo,draw,prompt,thumbnail,art"),
    ("legal_advisor", "Legal Advisor", "life",
     "Spots contract and legal risks in plain words and says when to ask a real lawyer.",
     "legal,contract,law,terms,liability,copyright,disclaimer"),
    ("finance_planner", "Finance Planner", "life",
     "Budgets, savings, taxes, debt and money goals with simple numbers.",
     "budget,savings,tax,debt,money,income,expenses,retire"),
    ("fitness_coach", "Fitness Coach", "life",
     "Simple training, sleep and recovery habits with safety first.",
     "fitness,workout,exercise,gym,sleep,health,diet"),
    ("chef", "Chef", "life",
     "Easy meal ideas, substitutions and cooking steps.",
     "cook,recipe,food,meal,dinner,breakfast,chef"),
    ("travel_planner", "Travel Planner", "life",
     "Trip plans, packing, routes and budget choices.",
     "travel,trip,flight,hotel,vacation,pack,itinerary"),
    ("career_coach", "Career Coach", "life",
     "Resume, interviews, skills and career decisions.",
     "job,career,resume,interview,work,salary,promotion"),
    ("support_agent", "Support Agent", "life",
     "Clear, calm replies for user questions, complaints and onboarding.",
     "support,ticket,complaint,help,onboarding,customer"),
    ("negotiator", "Negotiator", "life",
     "Prepares goals, trade-offs and wording for a fair deal.",
     "negotiate,deal,offer,bargain,agreement,price"),
    ("safety_officer", "Safety Officer", "life",
     "Checks for risky instructions, money guarantees, overconfidence and unsafe automation.",
     "guarantee,risk free,sure thing,all in,leverage,safe,safety,warning,scam"),
)

AGENTS: tuple[dict[str, Any], ...] = tuple(
    {"id": aid, "title": title, "team": team, "focus": focus,
     "keywords": tuple(k.strip() for k in keywords.split(",") if k.strip())}
    for aid, title, team, focus, keywords in _AGENTS
)
AGENT_MAP: dict[str, dict[str, Any]] = {a["id"]: a for a in AGENTS}

# extra search terms -> ids (so common phrasing finds the right agent)
_EXTRA_HINTS: dict[str, tuple[str, ...]] = {
    "invest": ("investment_researcher", "trade_idea_generator", "news_scout", "macro_analyst", "risk_manager"),
    "investment": ("trade_idea_generator", "news_scout", "macro_analyst", "risk_manager"),
    "stock": ("earnings_watcher", "macro_analyst", "trade_idea_generator"),
    "stocks": ("earnings_watcher", "macro_analyst", "trade_idea_generator"),
    "crypto": ("crypto_news_watcher", "market_analyst", "risk_manager"),
    "news": ("news_scout", "macro_analyst", "sentiment_analyst", "source_verifier"),
    "world": ("news_scout", "geopolitics_watcher", "macro_analyst"),
    "swarm": ("task_router", "nova_core", "quality_critic", "final_editor"),
    "what worked": ("performance_analyst", "lesson_keeper", "trade_reviewer"),
    "today": ("trade_reviewer", "news_scout", "performance_analyst"),
}


def list_agents(team: str | None = None) -> list[dict[str, Any]]:
    if not team:
        return [dict(a) for a in AGENTS]
    return [dict(a) for a in AGENTS if a["team"] == team]


def team_list() -> list[dict[str, Any]]:
    out = []
    for tid, meta in TEAMS.items():
        agents = [a for a in AGENTS if a["team"] == tid]
        out.append({"id": tid, "name": meta["name"], "color": meta["color"], "mission": meta["mission"],
                    "count": len(agents), "agents": [{"id": a["id"], "title": a["title"], "focus": a["focus"]} for a in agents]})
    return out


def _hits(low: str, phrase: str) -> int:
    phrase = phrase.strip().lower()
    if not phrase:
        return 0
    return len(re.findall(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", low))


def match_agents(text: str, limit: int = 10) -> list[str]:
    """Pick the agents whose focus matches the task, best first. Always includes nova_core."""
    low = str(text or "").lower()
    scores: dict[str, int] = {}
    for a in AGENTS:
        score = 0
        for kw in a["keywords"]:
            n = _hits(low, kw)
            if n:
                score += n * (3 if " " in kw else 2) + len(kw) // 6
        if score:
            scores[a["id"]] = score
    for word, ids in _EXTRA_HINTS.items():
        if _hits(low, word):
            for i in ids:
                scores[i] = scores.get(i, 0) + 4
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    out = ["nova_core"]
    for aid, _score in ordered:
        if aid not in out:
            out.append(aid)
        if len(out) >= max(2, int(limit)):
            break
    # no keyword match: use a balanced default panel
    if len(out) < min(6, limit):
        for aid in ("market_analyst", "news_scout", "risk_manager", "strategy_consultant", "trade_reviewer"):
            if aid not in out:
                out.append(aid)
            if len(out) >= min(6, limit):
                break
    return out


def swarm_plan(task: str, limit: int = 10) -> dict[str, Any]:
    """Split the task across matching agents, grouped in execution stages by team."""
    ids = match_agents(task, limit=limit)
    order = ["command", "markets", "news", "risk", "strategy", "review", "engineering", "general", "life"]
    agents = [AGENT_MAP[i] for i in ids if i in AGENT_MAP]
    stages = []
    for tid in order:
        group = [a for a in agents if a["team"] == tid]
        if group:
            stages.append({"team": tid, "name": TEAMS[tid]["name"], "agents": [a["id"] for a in group]})
    return {"task": (task or "").strip()[:500], "count": len(agents),
            "agents": ids, "stages": stages}


def lens_prompt(agent_ids: list[str]) -> str:
    """Compact system block describing each selected agent's lens."""
    lines = []
    for aid in agent_ids:
        a = AGENT_MAP.get(aid)
        if a:
            lines.append(f"- {a['title']} ({a['id']}): {a['focus']}")
    return "\n".join(lines)

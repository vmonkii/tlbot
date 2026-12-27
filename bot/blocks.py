"""Block parser: turns a pasted wall of settings into an ordered list of bot commands.

No LLM involved. Explicit /commands are parsed with a per-command grammar (so trailing chatter
isn't swallowed into arguments), and the AllOut status format ("Timeframes (seconds): [..]",
"Slots: 5", "Free options feed: off", ...) plus a few plain phrases ("change timezone to mst")
are converted too. Anything it can't parse is returned as `rest` for the AI.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

TZ_ALIASES = {
    "mst": "America/Phoenix", "mdt": "America/Denver", "mt": "America/Denver",
    "est": "America/New_York", "edt": "America/New_York", "et": "America/New_York",
    "cst": "America/Chicago", "cdt": "America/Chicago", "ct": "America/Chicago",
    "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles", "pt": "America/Los_Angeles",
    "utc": "UTC", "gmt": "UTC", "auto": "auto",
}

# commands that start or endanger something: never auto-run from a block, always get a tap
NEEDS_TAP = {"run", "sh", "shell", "code", "clearcreds", "fix", "diagnose"}

_N = r"\$?\d+(?:\.\d+)?%?"
_SYM = r"(?:[A-Z0-9][A-Z0-9._:\-]{1,27})"

# command -> list of regexes for what its arguments can look like (longest match wins)
GRAMMAR: dict[str, list[str]] = {
    "risk": [r"trades\s+\d+", r"cooldown\s+\d+", rf"daily\s+(?:usd|pct)\s+{_N}", r"daily\s+(?:auto|off)",
             rf"(?:usd|pct)\s+{_N}", r"auto\b|smart\b", _N],
    "settrailing": [r"\d+(?:\.\d+)?(?:\s+\d+(?:\.\d+)?){0,2}"],
    "settargets": [r"\d+(?:\.\d+)?\s+\d+(?:\.\d+)?"],
    "settrailpreset": [r"(?:cut_fast|balanced|runner|off)\b"],
    "allout": [
        r"rr\s+\d+(?:\.\d+)?",
        r"slots\s+\d+",
        r"(?:tf|timeframes)(?:[\s,]+\d+[smhd]?)+",
        rf"symbols(?:[\s,]+(?:all\b|{_SYM}))+",
        r"setups\s+(?:all|list)\b",
        r"style\s+(?:all|rapid|classic)\b",
        r"(?:trail|trailing)\s+(?:on|off)\b",
        r"exec\s+(?:account|paper)\b",
        r"levels\s+(?:on|off)\b",
        r"(?:all|off|on|strategies|markets|market)\b",
    ],
    "alloutsymbols": [rf"(?:[\s,]*(?:all\b|{_SYM}))+"],
    "timezone": [r"[A-Za-z_]+/[A-Za-z_]+|[+-]?\d+(?:\.\d+)?|[A-Za-z]{2,4}\b"],
    "tz": [r"[A-Za-z_]+/[A-Za-z_]+|[+-]?\d+(?:\.\d+)?|[A-Za-z]{2,4}\b"],
    "setcreds": [r"tradelocker\s+\S+@\S+\s+\S+\s+\S+(?:\s+(?:live|demo|both)\b)?"],
    "setmode": [r"\S+"],
    "setstrategy": [r"\S+"],
    "setsymbol": [r"\S+"],
    "setaccount": [r"\S+"],
    "brain": [r"(?:on|off)\b|"],
    "plan": [r"(?:run|revert|reset|on|off)\b"],
    "run": [r""], "stop": [r""], "status": [r""], "dashboard": [r""], "fees": [r""],
    "showconfig": [r""], "today": [r""],
}

_NAMES = "|".join(sorted(GRAMMAR, key=len, reverse=True))
_FIX_SPACE = re.compile(rf"(?<![\w/:.])/\s+(?=(?:{_NAMES})\b)", re.I)
_CMD = re.compile(rf"(?<![\w/:.@])/({_NAMES})\b", re.I)


@dataclass
class Block:
    cmds: list[str] = field(default_factory=list)       # in execution order
    rest: str = ""                                       # text left after removing what was parsed
    skipped: list[str] = field(default_factory=list)     # recognised but couldn't parse args


def _match_args(name: str, tail: str) -> str | None:
    best = None
    for pat in GRAMMAR[name]:
        m = re.match(r"\s*(" + pat + ")", tail, re.I) if pat else re.match(r"()", tail)
        if m and (best is None or len(m.group(1)) > len(best)):
            best = m.group(1)
    return best


def _norm_args(name: str, args: str) -> str:
    args = args.strip()
    if name in ("timezone", "tz") and args.lower() in TZ_ALIASES:
        args = TZ_ALIASES[args.lower()]
    if name == "allout" and re.match(r"(?:tf|timeframes)\b", args, re.I):
        nums = re.findall(r"\d+[smhd]?", args.split(None, 1)[1] if " " in args else "")
        args = "tf " + " ".join(nums)
    if name == "allout" and re.match(r"symbols\b", args, re.I):
        syms = re.findall(rf"all\b|{_SYM}", args.split(None, 1)[1] if " " in args else "", re.I)
        args = "symbols " + ",".join(s.upper() for s in syms)
    return re.sub(r"\s+", " ", args)


# AllOut status-format and plain-phrase extractors: (regex, builder)
def _tf_cmd(m: re.Match) -> str:
    return "/allout tf " + " ".join(re.findall(r"\d+", m.group(1)))


def _sym_cmd(m: re.Match) -> str | None:
    syms = [s for s in re.split(r"[\s,]+", m.group(1).strip()) if s]
    if not syms or not all(re.fullmatch(_SYM, s, re.I) for s in syms):
        return None
    return "/allout symbols " + ",".join(s.upper() for s in syms)


_PHRASES = [
    (re.compile(r"timeframes?\s*\(seconds\)\s*:\s*\[([\d,\s]+)\]", re.I), _tf_cmd),
    (re.compile(r"^\s*symbols\s*:\s*([A-Za-z0-9._:/\-, ]+)$", re.I | re.M), _sym_cmd),
    (re.compile(r"\bslots\s*:\s*(\d{1,2})\b", re.I), lambda m: f"/allout slots {m.group(1)}"),
    (re.compile(r"\bsetups\s*:\s*every setup(?:\s*\(style\s*(all|rapid|classic)\))?", re.I),
     lambda m: f"/allout style {(m.group(1) or 'all').lower()}"),
    (re.compile(r"free options feed\s*:\s*(on|off)\b", re.I), lambda m: f"/allout levels {m.group(1).lower()}"),
    (re.compile(r"\b(?:change|set|switch)\s+(?:the\s+)?(?:time ?zone|tz)\s+(?:to\s+)?([A-Za-z_]+/[A-Za-z_]+|[A-Za-z]{2,4}\b|[+-]?\d+)", re.I),
     lambda m: "/timezone " + TZ_ALIASES.get(m.group(1).lower(), m.group(1))),
]


def parse(text: str, available: set[str] | None = None) -> Block:
    """Extract every command from `text`. `available` = command names the bot actually has."""
    text = _FIX_SPACE.sub("/", text or "")
    spans: list[tuple[int, int, str]] = []          # (start, end, command)
    skipped: list[str] = []

    for m in _CMD.finditer(text):
        name = m.group(1).lower()
        if available is not None and name not in available:
            continue
        tail = text[m.end():]
        if GRAMMAR[name] == [r""] and not re.match(r"[ \t]*(?:$|\n|/|\.|;)", tail):
            continue                      # "what does /run do" is a question, not a command
        args = _match_args(name, tail)
        if args is None:
            skipped.append(f"/{name}")
            continue
        # empty-arg commands must not eat the following word
        end = m.end() + (len(tail) - len(tail.lstrip()) + len(args.strip()) if args.strip() else 0)
        cmd = f"/{name}" + (f" {_norm_args(name, args)}" if args.strip() else "")
        spans.append((m.start(), end, cmd))

    for rx, build in _PHRASES:
        for m in rx.finditer(text):
            if any(s <= m.start() < e for s, e, _ in spans):
                continue
            cmd = build(m)
            if cmd and (available is None or cmd.split()[0].lstrip("/") in available):
                spans.append((m.start(), m.end(), cmd))

    spans.sort(key=lambda s: s[0])
    cmds: list[str] = []
    for _, _, c in spans:
        if c not in cmds:
            cmds.append(c)
    # settings first, anything that starts trading last
    cmds.sort(key=lambda c: c.split()[0].lstrip("/").lower() in NEEDS_TAP)

    rest, last = [], 0
    for s, e, _ in spans:
        rest.append(text[last:s]); last = max(last, e)
    rest.append(text[last:])
    return Block(cmds=cmds, rest=re.sub(r"[ \t]+", " ", " ".join(rest)).strip(), skipped=skipped)


def redact(cmd: str) -> str:
    """Never echo secrets back into chat or logs."""
    parts = cmd.split()
    if parts and parts[0].lower() == "/setcreds":
        return " ".join(parts[:2] + ["•••"]) if len(parts) > 1 else cmd
    if parts and parts[0].lower() == "/tvlogin":
        return " ".join(parts[:2] + ["•••"]) if len(parts) > 2 else cmd
    if parts and parts[0].lower() == "/tvcookie":
        return "/tvcookie •••"
    return cmd


def wants_ai(rest: str) -> bool:
    """After a block ran: only call the AI if what's left is actually a question/request."""
    return "?" in (rest or "")

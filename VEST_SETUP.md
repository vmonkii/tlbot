# Vest Markets broker (all from your phone)

    /setbroker vest
    /setcreds vest <email> <password>        (mode defaults to auto)
    /vestscan                                (one time)

**auto** (default): the bot logs in itself. If the account shows a balance above zero it places
real orders; if not (or anything fails) it does nothing: no real orders and no simulated ones.
**dry**: always simulated (only if you pick it). **live**: always real, and refuses if it can't verify the page.

## One-time capture (no computer needed)

The bot can't know Vest's page layout until it has seen it. Send `/vestscan`: the bot logs in on
the server and replies with 2 screenshots plus `vest_scan.txt`. Forward all three to Claude, who
writes `data/vest_selectors.json` for you. After that, auto mode works on its own.

Needs email + password login. Wallet login and 2FA can't be automated.

## Deploy

The Dockerfile installs Playwright + Chromium (adds ~400 MB to the image; build with
`--build-arg INSTALL_VEST=0` to skip). Browser profile and selectors live in `data/`.

## Real-order limits (override with env vars)

| Env var | Default |
|---|---|
| VEST_MAX_ORDERS_PER_MIN | 4 |
| VEST_MIN_ORDER_GAP_SEC | 5 |
| VEST_MAX_ORDER_QTY | 0.05 |

AllOut still asks for its normal live confirmation once before real orders. `/stop` halts the bot.
Vest treats bots as unsupported Third-Party Tools at your own risk, and Vest account results are
simulated under its terms.

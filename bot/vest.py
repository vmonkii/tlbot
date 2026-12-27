"""Vest Markets broker.

Vest has no public trading API yet (docs.vestmarkets.com lists it as "coming soon"),
so live mode drives the web platform with Playwright. Set it up exactly like any
other broker:

    /setbroker vest
    /setcreds vest <email> <password> [auto|dry|live]

``auto`` (default): the bot logs in itself and trades for real only when the account
shows a balance above zero and the page selectors are captured; otherwise it does nothing (no real
and no simulated orders). ``dry`` always simulates (Binance prices). ``live`` always
clicks the real platform (refuses if it can't). Hard caps below apply to real orders.

Vest's terms treat bots as unsupported Third-Party Tools used at your own risk,
and Account results on Vest are simulated. Live mode is therefore opt-in.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import RLock
from typing import Any

from bot import memory
from bot.brokers import BrokerApiError, CryptoPaperBrokerClient

_log = logging.getLogger(__name__)

PLATFORM_URL = "https://next.vestmarkets.com/"
REQUIRED_SELECTORS = (
    "email_input", "password_input", "login_submit", "logged_in_marker",
    "symbol_search", "symbol_result", "qty_input", "buy_button", "sell_button",
    "confirm_button", "close_position_button", "position_row",
)

OPTIONAL_SELECTORS = ("balance_value",)
FUNDS_CACHE_SECONDS = 60.0

# Hard caps for live mode (override with env vars).
MAX_ORDERS_PER_MIN = int(os.getenv("VEST_MAX_ORDERS_PER_MIN", "4"))
MIN_SECONDS_BETWEEN_ORDERS = float(os.getenv("VEST_MIN_ORDER_GAP_SEC", "5"))
MAX_ORDER_QTY = float(os.getenv("VEST_MAX_ORDER_QTY", "0.05"))


def vest_symbol(symbol: str) -> str:
    """BTCUSDT / BTC-USD / BTC -> BTC-PERP (Vest's perp naming)."""
    s = symbol.upper().replace("-PERP", "").replace("/", "").replace("-", "")
    for quote in ("USDT", "USDC", "USD"):
        if s.endswith(quote) and len(s) > len(quote):
            s = s[: -len(quote)]
            break
    return f"{s}-PERP"


def load_selectors() -> dict[str, str]:
    """Selectors captured from the real site (``playwright codegen``)."""
    raw = os.getenv("VEST_SELECTORS_JSON", "").strip()
    path = Path(os.getenv("VEST_SELECTORS_FILE", "data/vest_selectors.json"))
    if not raw and path.is_file():
        raw = path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise BrokerApiError(f"Vest selectors file is not valid JSON: {exc.msg}") from exc
    return {k: str(v) for k, v in data.items() if isinstance(v, str)}


class _VestBrowser:
    """One persistent, logged-in browser. All Playwright calls run on one thread."""

    def __init__(self, email: str, password: str, selectors: dict[str, str]) -> None:
        self._email, self._password, self._sel = email, password, selectors
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vest-browser")
        self._pw = self._ctx = self._page = None
        self._profile = Path(os.getenv("VEST_PROFILE_DIR", "data/vest_profile"))

    def _run(self, fn, *args):
        return self._pool.submit(fn, *args).result(timeout=90)

    def _ensure_ctx(self) -> None:
        if self._ctx is not None:
            return
        reason = memory.browser_block_reason()
        if reason:
            raise BrokerApiError(
                f"Vest needs a browser, but this server has low memory ({reason}). "
                "Use dry mode or a larger instance."
            )
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise BrokerApiError(
                "Playwright is not installed. pip install playwright && playwright install chromium"
            ) from exc
        self._profile.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        self._ctx = self._pw.chromium.launch_persistent_context(
            str(self._profile), headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-extensions",
                  "--disable-background-networking", "--renderer-process-limit=2"],
        )

    def _start(self) -> None:
        if self._page is not None:
            return
        self._ensure_ctx()
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        self._page.set_default_timeout(15000)
        self._page.goto(PLATFORM_URL)
        if not self._page.locator(self._sel["logged_in_marker"]).count():
            self._page.fill(self._sel["email_input"], self._email)
            self._page.fill(self._sel["password_input"], self._password)
            self._page.click(self._sel["login_submit"])
            try:
                self._page.wait_for_selector(self._sel["logged_in_marker"], timeout=30000)
            except Exception as exc:  # noqa: BLE001
                raise BrokerApiError(
                    "Vest login did not complete (2FA, wallet login or wrong details)."
                ) from exc

    def _balance(self) -> float | None:
        selector = self._sel.get("balance_value")
        if not selector:
            return None
        self._start()
        text = self._page.locator(selector).first.inner_text(timeout=10000)
        found = re.search(r"-?\d[\d,]*\.?\d*", text or "")
        return float(found.group(0).replace(",", "")) if found else None

    _DUMP_JS = """() => [...document.querySelectorAll(
        'button,a,input,select,textarea,[role=button],[role=tab],[data-testid]')]
      .filter(e => e.offsetParent !== null).slice(0, 150).map(e => ({
        tag: e.tagName.toLowerCase(), type: e.type || '', role: e.getAttribute('role') || '',
        text: e.tagName === 'INPUT' ? '' : (e.innerText || '').trim().slice(0, 40),
        placeholder: e.placeholder || '', aria: e.getAttribute('aria-label') || '',
        id: e.id || '', name: e.name || '', testid: e.getAttribute('data-testid') || ''}))"""

    def _dump(self, page, label: str) -> dict:
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:  # noqa: BLE001
            pass
        rows = page.evaluate(self._DUMP_JS)
        body = page.inner_text("body")[:6000] if page.locator("body").count() else ""
        money = [ln.strip()[:80] for ln in body.splitlines()
                 if re.search(r"balance|equity|available|margin|pnl", ln, re.I)][:12]
        return {"label": label, "url": page.url, "elements": rows, "money_lines": money,
                "png": page.screenshot(full_page=False)}

    def _scan(self) -> list[dict]:
        """Map the login page and the page after login so selectors can be captured."""
        self._ensure_ctx()
        page = self._ctx.new_page()
        page.set_default_timeout(15000)
        stages: list[dict] = []
        try:
            page.goto(PLATFORM_URL)
            stages.append(self._dump(page, "login page (before typing anything)"))
            pw_box = page.locator("input[type=password]")
            if pw_box.count():
                page.locator("input[type=email], input[name*=mail i], input[placeholder*=mail i]").first.fill(self._email)
                pw_box.first.fill(self._password)
                page.get_by_role("button", name=re.compile(r"log ?in|sign ?in|continue", re.I)).first.click()
                page.wait_for_timeout(6000)
            stages.append(self._dump(page, "after login"))
        finally:
            page.close()
        return stages

    def scan(self) -> list[dict]:
        return self._run(self._scan)

    def balance(self) -> float | None:
        return self._run(self._balance)

    def _select_symbol(self, symbol: str) -> None:
        self._page.fill(self._sel["symbol_search"], symbol)
        self._page.click(self._sel["symbol_result"].replace("{symbol}", symbol))

    def _market_order(self, symbol: str, side: str, qty: float) -> None:
        self._start()
        self._select_symbol(symbol)
        self._page.fill(self._sel["qty_input"], f"{qty:.6f}".rstrip("0").rstrip("."))
        self._page.click(self._sel["buy_button" if side == "buy" else "sell_button"])
        self._page.click(self._sel["confirm_button"])

    def _close_position(self, symbol: str) -> bool:
        self._start()
        row = self._page.locator(self._sel["position_row"].replace("{symbol}", symbol))
        if not row.count():
            return False
        row.first.locator(self._sel["close_position_button"]).click()
        self._page.click(self._sel["confirm_button"])
        return True

    def market_order(self, symbol: str, side: str, qty: float) -> None:
        self._run(self._market_order, symbol, side, qty)

    def close_position(self, symbol: str) -> bool:
        return self._run(self._close_position, symbol)

    def shutdown(self) -> None:
        def _stop() -> None:
            for closer in (getattr(self._ctx, "close", None), getattr(self._pw, "stop", None)):
                try:
                    if closer:
                        closer()
                except Exception:  # noqa: BLE001
                    pass
            self._ctx = self._pw = self._page = None
        try:
            self._run(_stop)
        finally:
            self._pool.shutdown(wait=False)


class VestBrokerClient(CryptoPaperBrokerClient):
    """dry: local simulation on Binance prices. live: drives the Vest web platform."""

    _browsers: dict[str, _VestBrowser] = {}
    _orders: dict[str, deque] = {}
    _funds: dict[str, tuple] = {}
    _guard = RLock()

    def __init__(self, credentials: dict[str, Any]) -> None:
        self._email = str(credentials.get("email") or "").strip()
        self._password = str(credentials.get("password") or "")
        mode = str(credentials.get("mode", "auto")).lower()
        self._mode = mode if mode in {"auto", "dry", "live"} else "auto"
        self._funds_checked = 0.0
        self._funded = False
        self._why = ""
        name = f"VEST-{(self._email.split('@')[0] or 'ACCOUNT').upper()}"
        super().__init__({
            "starting_balance": credentials.get("starting_balance", 500.0),
            "account_name": name,
        })

    @property
    def is_live(self) -> bool:
        """True when orders go to the real platform."""
        if self._mode == "dry":
            return False
        if self._mode == "live":
            return True
        return self._auto_ready()

    def _auto_ready(self) -> bool:
        """auto mode: real orders only with captured selectors, a working login and funds > 0."""
        now = time.monotonic()
        with VestBrokerClient._guard:
            cached = VestBrokerClient._funds.get(self._email)
            if cached and now - cached[0] < FUNDS_CACHE_SECONDS:
                self._why = cached[2]
                return cached[1]
        ready, why = False, ""
        try:
            selectors = load_selectors()
            if any(k not in selectors for k in REQUIRED_SELECTORS):
                why = "page selectors not captured yet (run /vestscan)"
            elif "balance_value" not in selectors:
                why = "no balance selector captured"
            elif not (self._email and self._password):
                why = "missing login"
            else:
                balance = self._browser().balance()
                ready = bool(balance and balance > 0)
                why = f"balance {balance}" if ready else "no funds in the account"
        except BrokerApiError as exc:
            why = str(exc)[:160]
            _log.warning("Vest auto check failed: %r", exc)
        except Exception as exc:  # noqa: BLE001
            why = f"login/balance check failed ({type(exc).__name__})"
            _log.warning("Vest auto check failed: %r", exc)
        with VestBrokerClient._guard:
            VestBrokerClient._funds[self._email] = (now, ready, why)
        self._why = why
        return ready

    def scan_pages(self) -> list[dict]:
        if not (self._email and self._password):
            raise BrokerApiError("Vest scan needs email and password (/setcreds vest ...).")
        with VestBrokerClient._guard:
            browser = VestBrokerClient._browsers.get(self._email)
            if browser is None:
                browser = VestBrokerClient._browsers[self._email] = _VestBrowser(
                    self._email, self._password, load_selectors()
                )
        return browser.scan()

    # ---- live plumbing --------------------------------------------------
    def _browser(self) -> _VestBrowser:
        selectors = load_selectors()
        missing = [k for k in REQUIRED_SELECTORS if k not in selectors]
        if missing:
            raise BrokerApiError(
                "Vest live mode needs captured page selectors (missing: "
                + ", ".join(missing[:4]) + ("..." if len(missing) > 4 else "")
                + "). See VEST_SETUP.md, or use dry mode."
            )
        if not (self._email and self._password):
            raise BrokerApiError("Vest live mode needs email and password.")
        with VestBrokerClient._guard:
            browser = VestBrokerClient._browsers.get(self._email)
            if browser is None:
                browser = VestBrokerClient._browsers[self._email] = _VestBrowser(
                    self._email, self._password, selectors
                )
            return browser

    def _throttle(self) -> None:
        now = time.monotonic()
        with VestBrokerClient._guard:
            recent = VestBrokerClient._orders.setdefault(self._email, deque())
            while recent and now - recent[0] > 60:
                recent.popleft()
            if len(recent) >= MAX_ORDERS_PER_MIN:
                raise BrokerApiError(f"Vest order cap reached ({MAX_ORDERS_PER_MIN}/min).")
            if recent and now - recent[-1] < MIN_SECONDS_BETWEEN_ORDERS:
                raise BrokerApiError("Vest orders too close together; skipped.")
            recent.append(now)

    # ---- BrokerClient surface -------------------------------------------
    def list_accounts(self) -> list[dict[str, Any]]:
        accounts = super().list_accounts()
        live = self.is_live
        why = f" · {self._why}" if self._why and self._mode == "auto" else ""
        for row in accounts:
            row["name"] = f"{row.get('name')} ({'REAL orders' if live else ('simulated' if self._mode == 'dry' else 'NOT trading')}{why})"
        return accounts

    def place_market_order(
        self,
        *,
        account_id: str | None,
        account_spec: str | None,
        symbol: str,
        side: str,
        quantity: float,
        stop_loss_price: float | None = None,
        take_profit_price: float | None = None,
    ) -> dict[str, Any]:
        if self._mode == "auto" and not self.is_live:
            raise BrokerApiError(f"Vest: not trading ({self._why or 'no funded account'}).")
        if not self.is_live:
            result = super().place_market_order(
                account_id=account_id, account_spec=account_spec, symbol=symbol, side=side,
                quantity=quantity, stop_loss_price=stop_loss_price, take_profit_price=take_profit_price,
            )
            result["broker"] = "vest"
            result["mode"] = "dry"
            return result
        normalized = "buy" if side.lower() in {"buy", "long"} else "sell"
        qty = float(quantity)
        if qty <= 0:
            raise BrokerApiError("Vest order qty must be positive.")
        if qty > MAX_ORDER_QTY:
            raise BrokerApiError(f"Vest order qty {qty} exceeds cap {MAX_ORDER_QTY}.")
        self._throttle()
        # Send the real order first. If the browser click fails, the local
        # paper book must stay untouched so the engine does not think it has a
        # position that Vest never opened.
        self._browser().market_order(vest_symbol(symbol), normalized, qty)
        try:
            result = super().place_market_order(
                account_id=account_id, account_spec=account_spec, symbol=symbol, side=side,
                quantity=quantity, stop_loss_price=stop_loss_price, take_profit_price=take_profit_price,
            )
        except Exception as exc:  # noqa: BLE001 - keep the real fill visible
            raise BrokerApiError(
                f"Vest live order was sent, but local position bookkeeping failed: {exc}"
            ) from exc
        result["broker"] = "vest"
        result["mode"] = "live"
        return result

    def close_symbol_position(
        self, *, account_id: str | None = None, symbol: str
    ) -> dict[str, Any]:
        if self._mode == "auto" and not self.is_live:
            return {"status": "flat"}   # nothing was opened, nothing to close
        if not self.is_live:
            return super().close_symbol_position(account_id=account_id, symbol=symbol)
        self._throttle()
        # Close the real Vest position first. If the UI has no open row or the
        # click fails, keep the local book open so no orphan is hidden.
        closed = self._browser().close_position(vest_symbol(symbol))
        if not closed:
            raise BrokerApiError(
                "Vest live close found no open position in the UI; local book unchanged."
            )
        result = super().close_symbol_position(account_id=account_id, symbol=symbol)
        result["ui_closed"] = True
        result["broker"] = "vest"
        result["mode"] = "live"
        return result

    def close_partial_position(
        self, *, account_id: str | None = None, symbol: str, quantity: float,
    ) -> dict[str, Any]:
        if self._mode == "auto" and not self.is_live:
            return {"status": "flat"}
        if self.is_live:
            # Vest's web UI only exposes a full-position close. Never let a
            # strategy's partial profit exit flatten the whole live position.
            raise BrokerApiError("Vest live mode supports full-position close only; partial exit skipped.")
        return super().close_partial_position(account_id=account_id, symbol=symbol, quantity=quantity)

    def modify_position_stop_loss(self, **_: Any) -> dict[str, Any]:
        return {"modified": False, "reason": "unsupported"}

    def close(self) -> None:
        return  # the shared browser stays logged in between commands

    @classmethod
    def shutdown_all(cls) -> None:
        with cls._guard:
            for browser in cls._browsers.values():
                browser.shutdown()
            cls._browsers.clear()

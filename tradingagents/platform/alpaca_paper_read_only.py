"""Read-only, paper-only Alpaca account snapshot for the Aegis MVP.

This module intentionally exposes no order mutation methods.  The transport is
restricted to HTTPS GET requests against Alpaca's paper hostname, and response
models never contain credentials or a complete account number.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from pydantic import Field, field_validator

from tradingagents.platform.contracts import ContractModel, NonNegativeDecimal

PAPER_HOST = "paper-api.alpaca.markets"
PAPER_BASE_URL = f"https://{PAPER_HOST}"


class AlpacaPaperConfigurationError(RuntimeError):
    pass


class AlpacaPaperUnavailable(RuntimeError):
    pass


class ReadOnlyTransport(Protocol):
    def get_json(self, path: str, query: dict[str, str] | None = None): ...


class AlpacaPaperPosition(ContractModel):
    symbol: str
    asset_class: str
    side: str
    quantity: Decimal
    average_entry_price: NonNegativeDecimal
    current_price: NonNegativeDecimal
    market_value: Decimal
    unrealized_pnl: Decimal
    unrealized_pnl_fraction: Decimal
    change_today_fraction: Decimal

    @field_validator("symbol")
    @classmethod
    def symbol_is_canonical(cls, value: str) -> str:
        return value.strip().upper()


class AlpacaPaperOpenOrder(ContractModel):
    order_reference: str
    symbol: str
    side: str
    order_type: str
    time_in_force: str
    quantity: Decimal
    filled_quantity: Decimal
    filled_average_price: NonNegativeDecimal | None = None
    fees: NonNegativeDecimal | None = None
    limit_price: NonNegativeDecimal | None = None
    stop_price: NonNegativeDecimal | None = None
    order_class: Literal["simple", "bracket", "oco", "oto"] = "simple"
    group_id: str | None = None
    group_role: Literal["entry", "take_profit", "stop_loss"] | None = None
    status: str
    submitted_at: datetime
    filled_at: datetime | None = None

    @field_validator("submitted_at", "filled_at")
    @classmethod
    def timestamps_are_aware(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return value
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("order timestamps must include a timezone")
        return value


class AlpacaPaperSnapshot(ContractModel):
    schema_version: Literal["alpaca-paper-read-only-1.0.0"] = "alpaca-paper-read-only-1.0.0"
    environment: Literal["paper"] = "paper"
    account_reference: str
    account_status: str
    currency: str
    equity: NonNegativeDecimal
    last_equity: NonNegativeDecimal
    cash: Decimal
    buying_power: NonNegativeDecimal
    trading_blocked: bool
    account_blocked: bool
    positions: list[AlpacaPaperPosition]
    open_orders: list[AlpacaPaperOpenOrder]
    recent_orders: list[AlpacaPaperOpenOrder] = Field(default_factory=list)
    synced_at: datetime
    credentials_configured: Literal[True] = True
    read_only: Literal[True] = True
    paper_only: Literal[True] = True
    order_submission_authorized: Literal[False] = False
    order_replacement_authorized: Literal[False] = False
    order_cancellation_authorized: Literal[False] = False
    position_close_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False

    @field_validator("synced_at")
    @classmethod
    def synced_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("synced_at must include a timezone")
        return value


class UrlLibReadOnlyTransport:
    def __init__(self, api_key: str, secret_key: str, *, timeout: float = 10.0) -> None:
        self._api_key = api_key
        self._secret_key = secret_key
        self._timeout = timeout

    def get_json(self, path: str, query: dict[str, str] | None = None):
        if not path.startswith("/v2/") and path != "/v2/account":
            raise AlpacaPaperConfigurationError("Alpaca read-only path is not allowlisted")
        suffix = f"?{urlencode(query)}" if query else ""
        request = Request(
            f"{PAPER_BASE_URL}{path}{suffix}",
            headers={
                "APCA-API-KEY-ID": self._api_key,
                "APCA-API-SECRET-KEY": self._secret_key,
                "Accept": "application/json",
                "User-Agent": "Aegis-Paper-Read-Only/1.0",
            },
            method="GET",
        )
        try:
            with urlopen(request, timeout=self._timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            request_id = error.headers.get("X-Request-ID", "unavailable")
            raise AlpacaPaperUnavailable(
                f"Alpaca paper read failed with HTTP {error.code}; request {request_id}"
            ) from None
        except (URLError, TimeoutError, json.JSONDecodeError) as error:
            raise AlpacaPaperUnavailable(
                f"Alpaca paper read failed: {type(error).__name__}"
            ) from None


class AlpacaPaperReadOnlyService:
    def __init__(
        self,
        transport: ReadOnlyTransport,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.transport = transport
        self.now = now or (lambda: datetime.now(timezone.utc))

    @classmethod
    def from_environment(cls) -> AlpacaPaperReadOnlyService:
        key = (os.environ.get("APCA_API_KEY_ID") or "").strip()
        secret = (os.environ.get("APCA_API_SECRET_KEY") or "").strip()
        configured_url = (os.environ.get("APCA_API_BASE_URL") or "").strip()
        if not key or not secret:
            raise AlpacaPaperConfigurationError("Alpaca paper credentials are not configured")
        parsed = urlsplit(configured_url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != PAPER_HOST
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or parsed.path not in ("", "/", "/v2", "/v2/")
            or parsed.query
            or parsed.fragment
        ):
            raise AlpacaPaperConfigurationError("Alpaca base URL is not the paper endpoint")
        return cls(UrlLibReadOnlyTransport(key, secret))

    def snapshot(self) -> AlpacaPaperSnapshot:
        account = self.transport.get_json("/v2/account")
        positions = self.transport.get_json("/v2/positions")
        orders = self.transport.get_json(
            "/v2/orders",
            {"status": "all", "limit": "100", "direction": "desc", "nested": "true"},
        )
        if not isinstance(account, dict) or not isinstance(positions, list) or not isinstance(orders, list):
            raise AlpacaPaperUnavailable("Alpaca paper response shapes are invalid")
        reference = str(account.get("account_number") or account.get("id") or "")
        if len(reference) < 4:
            raise AlpacaPaperUnavailable("Alpaca paper account identity is unavailable")
        projected_orders = [self._order(item) for item in orders]
        open_statuses = {
            "accepted", "new", "partially_filled", "calculated", "pending_new",
            "pending_cancel", "pending_replace", "accepted_for_bidding", "pending_review",
            "stopped", "suspended", "held",
        }
        return AlpacaPaperSnapshot(
            account_reference=f"••••{reference[-4:]}",
            account_status=str(account["status"]),
            currency=str(account.get("currency") or "USD"),
            equity=account["equity"],
            last_equity=account["last_equity"],
            cash=account["cash"],
            buying_power=account["buying_power"],
            trading_blocked=bool(account.get("trading_blocked", False)),
            account_blocked=bool(account.get("account_blocked", False)),
            positions=[self._position(item) for item in positions],
            open_orders=[item for item in projected_orders if item.status in open_statuses],
            recent_orders=projected_orders[:20],
            synced_at=self.now(),
        )

    @staticmethod
    def _position(item: dict) -> AlpacaPaperPosition:
        if not isinstance(item, dict):
            raise AlpacaPaperUnavailable("Alpaca paper position is invalid")
        return AlpacaPaperPosition(
            symbol=item["symbol"],
            asset_class=item["asset_class"],
            side=item["side"],
            quantity=item["qty"],
            average_entry_price=item["avg_entry_price"],
            current_price=item.get("current_price") or "0",
            market_value=item.get("market_value") or "0",
            unrealized_pnl=item.get("unrealized_pl") or "0",
            unrealized_pnl_fraction=item.get("unrealized_plpc") or "0",
            change_today_fraction=item.get("change_today") or "0",
        )

    @staticmethod
    def _order(item: dict) -> AlpacaPaperOpenOrder:
        if not isinstance(item, dict):
            raise AlpacaPaperUnavailable("Alpaca paper order is invalid")
        reference = str(item.get("id") or item.get("client_order_id") or "")
        if len(reference) < 6:
            raise AlpacaPaperUnavailable("Alpaca paper order identity is unavailable")
        legs = item.get("legs") if isinstance(item.get("legs"), list) else []
        stop_leg = next(
            (
                leg
                for leg in legs
                if isinstance(leg, dict)
                and (
                    leg.get("group_role") == "stop_loss"
                    or leg.get("type") in {"stop", "stop_limit"}
                )
            ),
            None,
        )
        take_profit_leg = next(
            (
                leg
                for leg in legs
                if isinstance(leg, dict)
                and (
                    leg.get("group_role") == "take_profit"
                    or leg.get("type") == "limit"
                )
            ),
            None,
        )
        return AlpacaPaperOpenOrder(
            order_reference=f"••••{reference[-6:]}",
            symbol=item["symbol"],
            side=item["side"],
            order_type=item["type"],
            time_in_force=item["time_in_force"],
            quantity=item["qty"],
            filled_quantity=item.get("filled_qty") or "0",
            filled_average_price=item.get("filled_avg_price"),
            fees=item.get("fees") if item.get("fees") is not None else item.get("commission"),
            limit_price=item.get("limit_price")
            or (take_profit_leg or {}).get("limit_price"),
            stop_price=item.get("stop_price") or (stop_leg or {}).get("stop_price"),
            order_class=item.get("order_class") or "simple",
            group_id=item.get("group_id"),
            group_role=item.get("group_role"),
            status=item["status"],
            submitted_at=item["submitted_at"],
            filled_at=item.get("filled_at"),
        )

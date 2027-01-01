"""Closing valuations, record validity checks, and asset allocation for PortfolioLedger."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
import math
from typing import Any

from data_provider.closing_prices import holding_closes
from src import portfolio_config
from src.portfolio_ledger._ports import Catalog, ClosePriceFeed, TradingCalendar
from src.portfolio_ledger._replay import FUND_TRADES, holding_kind, positive, replay_snapshot
from src.portfolio_ledger._store import ledger_revision
from src.trading_calendar import SHANGHAI

VALUATION_CUTOFF = time(18, 30)


def is_record_current(state: dict[str, Any], row: dict[str, Any] | None) -> bool:
    """Return True when a closing record has a valid NAV, no issues, and matches current revision."""
    return (
        row is not None
        and positive(row.get("nav"))
        and not row.get("issues")
        and row.get("revision") == ledger_revision(state, asof=row["date"])
    )


def valid_records(state: dict[str, Any], today: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter close records up to today against historical revision hashes."""
    records = sorted((r for r in state["records"] if r["date"] <= today), key=lambda r: r["date"])
    valid = [r for r in records if is_record_current(state, r)]
    return records, valid


def valuation_day(today: date, *, calendar: TradingCalendar, now: datetime | None = None) -> str | None:
    """Resolve the active valuation trading session based on the 18:30 Shanghai cutoff."""
    if now is not None and now.astimezone(SHANGHAI).time() >= VALUATION_CUTOFF:
        day = calendar.latest_trading_day_on_or_before(today, fallback=None)
    else:
        day = calendar.latest_trading_day_on_or_before(today - timedelta(days=1), fallback=None)
    return day.isoformat() if day else None


def close_record(
    state: dict[str, Any],
    asof: str,
    close_feed: ClosePriceFeed,
    *,
    config: dict[str, Any],
    catalog: Catalog,
    revision: str,
    strategy_revision: str,
) -> dict[str, Any]:
    """Build a daily closing valuation record, marking missing prices or NAVs as pending."""
    return value_close(asof, close_feed.close_prices,
                       lambda prices: replay_snapshot(state, asof, config=config, catalog=catalog, prices=prices),
                       revision, strategy_revision)


def value_close(asof, fetch, view_at, revision, strategy_revision):
    current = view_at(None)
    codes = [row["code"] for row in current["positions"]]
    prices, missing = holding_closes(codes, asof, fetch)
    issues = ["缺少当日收盘价：" + "、".join(missing)] if missing else []
    view = view_at(prices)
    for key in ("trading_accounts", "custody_cash", "custody_positions"):
        view.pop(key)
    missing_funds = [code for code, row in view["fund_positions"].items() if row["nav"] is None]
    if missing_funds:
        issues.append("缺少场外基金净值：" + "、".join(missing_funds))
    navs = view["strategy_navs"] if not issues else dict.fromkeys(portfolio_config.STRATEGY_NAMES)
    return {
        **view,
        "date": asof,
        "nav": None if issues else view["equity"] / view["units"],
        "strategy_navs": navs,
        "strategy_revision": strategy_revision,
        "issues": issues,
        "revision": revision,
        "closing_prices": {code: float(price) for code, price in prices.items()},
        "source": "收盘行情",
    }


def valuation_codes(
    state: dict[str, Any],
    today: date,
    *,
    config: dict[str, Any],
    catalog: Catalog,
) -> set[str]:
    """Collect listed security codes held or referenced by Portfolio Config."""
    codes = {row["code"] for row in replay_snapshot(state, today.isoformat(), config=config, catalog=catalog)["positions"]}
    for asset in portfolio_config.allocation_rows(config):
        if asset["code"] != "CASH" and not portfolio_config.fund_only(asset):
            codes.update((asset["code"], *asset.get("etf_codes", ())))
    return codes


def closing_prices(state: dict[str, Any], day: str | None) -> dict[str, float]:
    if day is None:
        return {}
    saved = state.get("valuation_closes", {})
    prices = dict(saved["prices"]) if saved.get("date") == day else {}
    for record in state["records"]:
        if record["date"] != day or record["source"] != "收盘行情":
            continue
        marks = record.get("closing_prices")
        if marks is None and not record.get("issues"):
            marks = {row["code"]: row["close"] for row in record["positions"]}
        prices.update(marks or {})
    return {code: price for code, price in prices.items() if positive(price)}


def merge_closing_prices(
    state: dict[str, Any],
    price_day: str,
    needed: set[str],
    fetched: dict[str, float],
) -> tuple[dict[str, float], bool]:
    """Non-destructively fill missing closing marks for price_day."""
    known = closing_prices(state, price_day)
    additions = {code: fetched[code] for code in needed - known.keys() if positive(fetched.get(code))}
    saved = state.get("valuation_closes", {})
    if additions and saved.get("date", "") <= price_day:
        state["valuation_closes"] = {"date": price_day, "prices": {**known, **additions}}
        return state["valuation_closes"]["prices"], True
    return known, False


def valuation_view(
    state: dict[str, Any],
    today: date,
    price_day: str | None,
    *,
    config: dict[str, Any],
    catalog: Catalog,
) -> dict[str, Any]:
    """Compute mark-to-market holdings view for price_day with Custody Account cent rounding."""
    prices = closing_prices(state, price_day)
    view = replay_snapshot(state, today.isoformat(), config=config, catalog=catalog, prices=prices)
    missing = {row["code"] for row in view["positions"] if row["code"] not in prices}
    for row in view["positions"] + view["strategy_positions"]:
        if row["code"] in missing:
            row.update(close=None, current_price=None, market_value=None)
            if row.get("strategy"):
                view["strategy_pnl"][row["strategy"]] = None
    missing_funds = []
    for code, row in view["fund_positions"].items():
        row.pop("book_price")
        if row["nav"] is None:
            row["market_value"] = None
            missing_funds.append(code)
    for key, positions in view["strategy_fund_positions"].items():
        for row in positions.values():
            row.pop("book_price")
            if row["nav"] is None:
                row["market_value"] = None
                view["strategy_pnl"][key] = None
    if missing or missing_funds:
        view.update(invested=None, equity=None, pnl=None)
    view["prices"] = prices
    listed = {(row["strategy"], row["code"]): row for row in view["strategy_positions"]}
    cumulative: dict[tuple[str, str, str], tuple[float, float]] = {}
    for row in view["custody_positions"]:
        key = row["strategy"], row["code"]
        fund = row["kind"] == "fund"
        holding = view["strategy_fund_positions"][key[0]][key[1]] if fund else listed[key]
        group = row["kind"], *key
        prior_qty, prior_value = cumulative.get(group, (0.0, 0.0))
        qty = round(prior_qty + row["qty"], 6)
        value = holding["market_value"]
        if value is None:
            row["market_value"] = None
        else:
            subtotal = round(value * qty / (holding["qty"] if fund else holding["count"]), 2)
            row["market_value"] = round(subtotal - prior_value, 2)
            cumulative[group] = qty, subtotal
    view["valuation"] = {"date": price_day, "missing": sorted(missing)}
    if missing_funds:
        view["valuation"]["missing_funds"] = sorted(missing_funds)
    return view


def asset_allocation(config: dict[str, Any], view: dict[str, Any], names: dict[str, str]) -> dict[str, float | None]:
    """Classify positions into broad asset classes using config overrides, product kind, and name keywords."""
    configured: dict[tuple[str, str], set[str]] = {}
    categories = {"equity": "equity", "bond": "bond", "gold": "commodity"}
    for asset in portfolio_config.allocation_rows(config):
        category = categories.get(asset["asset_type"])
        if category is None:
            continue
        products = [
            ("listed", code)
            for code in [asset["code"], *asset.get("etf_codes", ())]
            if code != "CASH" and not code.startswith("FUND:")
        ]
        products.extend(("fund", code) for code in asset.get("fund_codes", ()))
        for product in products:
            configured.setdefault(product, set()).add(category)
    groups = {"国内权益": "equity", "海外权益": "equity", "商品": "commodity", "利率": "bond"}
    for product in config.get("rotation", {}).get("pool", ()):
        category = groups.get(product["group"])
        if category:
            configured.setdefault(("listed", product["code"]), set()).add(category)

    values: dict[str, list[float | None]] = {
        key: [] for key in ("equity", "bond", "commodity", "cash", "mixed", "unknown")
    }
    values["cash"].append(view["cash"])
    for kind, rows in (("listed", view["positions"]), ("fund", view["fund_positions"].values())):
        for row in rows:
            classes = configured.get((kind, row["code"]), set())
            category = "unknown"
            override = config.get("asset_classes", {}).get(f"{kind}:{row['code']}")
            if override:
                category = override
            elif kind == "listed" and row["kind"] == "stock":
                category = "equity"
            elif len(classes) == 1:
                category = next(iter(classes))
            elif not classes:
                name = names.get(row["code"], "") if kind == "fund" else row.get("name", "")
                for keyword, candidate in (
                    ("货币", "cash"),
                    ("混合", "mixed"),
                    ("债券", "bond"),
                    ("黄金ETF", "commodity"),
                    ("原油", "commodity"),
                    ("商品", "commodity"),
                    ("股票", "equity"),
                    ("沪深300", "equity"),
                ):
                    if keyword in (name or ""):
                        category = candidate
                        break
            row["asset_class"] = category
            values[category].append(row["market_value"])
    return {
        key: round(math.fsum(amounts), 2) if None not in amounts else None
        for key, amounts in values.items()
        if amounts
    }


def valued_holdings(
    state: dict[str, Any],
    day: date,
    price_day: str | None,
    *,
    config: dict[str, Any],
    catalog: Catalog,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Enrich valuation view with product kinds, fund names, and asset allocation."""
    view = valuation_view(state, day, price_day, config=config, catalog=catalog)
    for row in view["positions"]:
        row["kind"] = holding_kind(row["code"])
    fund_codes = {event["code"] for event in state["events"] if event["side"] in FUND_TRADES}
    fund_codes.update(
        code for asset in portfolio_config.allocation_rows(config) for code in asset.get("fund_codes", [])
    )
    names = catalog.fund_names_for(fund_codes)
    strategy_funds = [row for positions in view["strategy_fund_positions"].values() for row in positions.values()]
    for row in [*view["fund_positions"].values(), *strategy_funds, *view["fund_pending"].values()]:
        if row["code"] in names:
            row["name"] = names[row["code"]]
    view["asset_allocation"] = asset_allocation(config, view, names)
    view["fund_names"] = {code: names.get(code) for code in sorted(fund_codes)}
    return view, names

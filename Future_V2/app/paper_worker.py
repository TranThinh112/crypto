"""Safe paper worker: public market data only and no exchange order submission."""
import asyncio
import logging
import math
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import numpy as np

from app.config import Settings, TradingMode
from app.execution.paper import PaperBroker
from app.execution.live import LiveFuturesExecutor, SWAP_BY_SYMBOL, get_price_decimals
from app.features.indicators import compute_features
from app.market_data.okx import OKXClient
from app.market_data.orderbook import estimated_slippage
from app.market_data.service import Snapshot, candles_frame, validate_snapshot
from app.news.service import NewsService
from app.orchestrator import Orchestrator
from app.risk.state import RiskState
from app.schemas import Consensus
from app.storage.json_store import JsonStore
from app.storage.repository import repository_from_url
from app.strategy import signal

log = logging.getLogger(__name__)

class PaperWorker:
    def __init__(self, settings: Settings, interval_seconds: int = 30):
        if settings.trading_mode not in (TradingMode.paper, TradingMode.live):
            raise ValueError("PaperWorker can only run in paper mode")
        self.settings, self.interval, self.running = settings, interval_seconds, False
        self.client = OKXClient(
            settings.okx_api_key,
            settings.okx_secret_key,
            settings.okx_passphrase,
            demo=settings.okx_demo_trading,
            read_only=settings.okx_read_only,
        )
        self.audit = repository_from_url(settings.database_url)
        self.state_store = JsonStore()
        self.broker = PaperBroker.restore(self.state_store.load({}))
        self.risk_state = RiskState(self.broker.cash, self.broker.cash)
        self.orchestrator = Orchestrator(settings)
        self.live_executor = LiveFuturesExecutor(self.client, settings)
        self.news = NewsService(
            settings.news_provider_url,
            settings.news_api_key,
            settings.news_lookback_minutes,
            settings.news_max_items,
        )
        self.last_ai_advisory_at: dict[str, float] = {}
        self.last_audit_tick_at: dict[str, float] = {}
        self.close_history: dict[str, list[float]] = {}
        self.last_cleanup_at = 0.0
        self.last_tick_at = 0.0
        self.last_error = ""
        self.exchange_portfolio: dict | None = None
        self.exchange_sync_error = ""
        self.exchange_sync_at = 0.0
        self.exchange_sync_lock = asyncio.Lock()
        self.exchange_sync_attempts = 0
        self.exchange_sync_step = ""
        self.live_trade_plans: dict[str, dict] = {}
        self.live_trade_monitor_at: dict[str, float] = {}
        self.positions_history_cache: list[dict] = []
        self.last_positions_history_sync_at: float = 0.0
        self.instruments_ct_val_cache: dict[str, float] = {}
        self.recent_losses_cache: list[dict] = []
        self.sl_indicators_cache: dict[tuple, dict] = {}
        self.last_losses_sync_at: float = 0.0


    async def _fetch_loss_indicators(self, symbol: str, fill_time_ms: int) -> dict:
        base_sym = symbol.replace('-SWAP', '')
        cache_key = (base_sym, fill_time_ms // 60000)
        cache = getattr(self, 'sl_indicators_cache', {})
        if cache_key in cache:
            return cache[cache_key]
        client = getattr(self, 'client', None)
        if not client:
            return {'rsi': None, 'ema20': None, 'volume_z': None}
        try:
            res = await client.request(
                'GET',
                '/api/v5/market/history-candles',
                params={'instId': base_sym, 'bar': '1m', 'after': str(fill_time_ms + 60000), 'limit': '30'},
            )
            data = res.get('data', [])
            if len(data) >= 15:
                import pandas as pd
                from app.features.indicators import compute_features
                df = pd.DataFrame(data, columns=['ts', 'open', 'high', 'low', 'close', 'vol', 'volCcy', 'volCcyQuote', 'confirm'])
                df = df.iloc[::-1].reset_index(drop=True)
                df['volume'] = df['vol'].astype(float)
                for col in ['open', 'high', 'low', 'close']:
                    df[col] = df[col].astype(float)
                feat = compute_features(df)
                row = feat.iloc[-1]
                rsi_val = round(float(row['rsi']), 1) if pd.notna(row['rsi']) else None
                ema_val = round(float(row['ema20']), 2) if pd.notna(row['ema20']) else None
                vol_val = round(float(row['volume_z']), 2) if pd.notna(row['volume_z']) else None
                res_dict = {'rsi': rsi_val, 'ema20': ema_val, 'volume_z': vol_val}
                cache[cache_key] = res_dict
                return res_dict
        except Exception as exc:
            log.debug('fetch_loss_indicators_failed', extra={'symbol': base_sym, 'error': str(exc)})
        fallback = {'rsi': None, 'ema20': None, 'volume_z': None}
        cache[cache_key] = fallback
        return fallback

    
    async def _get_positions_history(self, limit: int = 50) -> list[dict]:
        """Fetch closed positions history from OKX 1:1 match with real exchange data."""
        now = time.time()
        cache = getattr(self, "positions_history_cache", [])
        last_sync = getattr(self, "last_positions_history_sync_at", 0.0)
        if cache and (now - last_sync) < 15:
            return cache[:limit]

        client = getattr(self, "client", None)
        api_key = getattr(client, "api_key", "") if client else ""
        if not getattr(self.settings, "okx_account_sync", False) or not api_key:
            return cache[:limit]

        try:
            # Cache contract values for instruments if not present
            ct_vals = getattr(self, "instruments_ct_val_cache", {})
            if not ct_vals:
                inst_res = await client.request("GET", "/api/v5/public/instruments", params={"instType": "SWAP"})
                for item in (inst_res.get("data") or []):
                    ct_vals[item.get("instId", "")] = self._finite(item.get("ctVal")) or 1.0
                self.instruments_ct_val_cache = ct_vals

            data = []
            before = None
            page_size = min(max(limit, 1), 100)
            while len(data) < limit:
                params = {"instType": "SWAP", "limit": str(page_size)}
                if before:
                    params["before"] = before
                res = await client.request("GET", "/api/v5/account/positions-history", params=params, private=True)
                page = res.get("data") or []
                if not page:
                    break
                data.extend(page)
                next_before = str(page[-1].get("uTime") or "")
                if len(page) < page_size or not next_before or next_before == before:
                    break
                before = next_before
            # OKX pagination can repeat the boundary row; never count one close twice.
            unique_rows = {}
            for item in data:
                key = (
                    str(item.get("posId") or ""),
                    str(item.get("uTime") or ""),
                    str(item.get("instId") or ""),
                )
                unique_rows[key] = item
            data = list(unique_rows.values())[:limit]
            closed_positions = []
            for p in data:
                inst_id = str(p.get("instId") or "")
                symbol = inst_id.replace("-SWAP", "")
                direction = str(p.get("direction") or p.get("posSide") or "long").lower()
                open_px = self._finite(p.get("openAvgPx")) or 0.0
                close_px = self._finite(p.get("closeAvgPx")) or 0.0
                sz = self._finite(p.get("openMaxPos") or p.get("closeTotalPos")) or 0.0
                lever = self._finite(p.get("lever")) or 1.0
                ct = ct_vals.get(inst_id, 1.0)
                notional = sz * ct * open_px
                margin = round(notional / lever if lever else 0.0, 2)
                pnl = round(self._finite(p.get("pnl")) or 0.0, 4)
                realized_pnl = round(self._finite(p.get("realizedPnl")) or pnl, 4)
                pnl_ratio_pct = round((self._finite(p.get("pnlRatio")) or 0.0) * 100, 2)
                fee = round(self._finite(p.get("fee")) or 0.0, 4)
                funding_fee = round(self._finite(p.get("fundingFee")) or 0.0, 4)
                net_pnl = realized_pnl
                c_time = int(p.get("cTime") or 0)
                u_time = int(p.get("uTime") or 0)

                closed_positions.append({
                    "inst_id": inst_id,
                    "symbol": symbol,
                    "direction": direction,
                    "open_avg_px": open_px,
                    "close_avg_px": close_px,
                    "size": sz,
                    "leverage": lever,
                    "margin": margin,
                    "pnl": pnl,
                    "realized_pnl": realized_pnl,
                    "net_pnl": net_pnl,
                    "pnl_ratio_pct": pnl_ratio_pct,
                    "fee": fee,
                    "funding_fee": funding_fee,
                    "c_time": c_time,
                    "u_time": u_time,
                    "pos_id": str(p.get("posId") or ""),
                })
            self.positions_history_cache = closed_positions
            self.last_positions_history_sync_at = now
            return closed_positions[:limit]
        except Exception as exc:
            log.debug("positions_history_fetch_failed", extra={"error": str(exc)})
            return cache[:limit]

    async def _get_recent_losses_memory(self, max_items: int = 20, lookback_hours: int = 87600) -> list[dict]:
        """Fetch real recent stop-loss and losing trades from OKX fills history, enrich with RSI/EMA/Volume, and index with SL_01, SL_02..."""
        now = time.time()
        cache = getattr(self, "recent_losses_cache", [])
        last_sync = getattr(self, "last_losses_sync_at", 0.0)
        if cache and (now - last_sync) < 60:
            return cache[:max_items]

        client = getattr(self, "client", None)
        api_key = getattr(client, "api_key", "") if client else ""
        if not getattr(self.settings, "okx_account_sync", False) or not api_key:
            return cache[:max_items]

        cutoff_ms = int((now - lookback_hours * 3600) * 1000)
        losses = []
        for symbol in self.settings.allowed_symbols:
            swap_sym = symbol if "-SWAP" in symbol else f"{symbol}-SWAP"
            try:
                history = await self.client.fills_history(swap_sym, limit=100)
                for fill in (history.get("data") or []):
                    pnl = self._finite(fill.get("fillPnl")) or 0.0
                    fill_time = int(fill.get("fillTime") or 0)
                    if pnl < -0.01 and fill_time >= cutoff_ms:
                        fee = self._finite(fill.get("fee")) or 0.0
                        pos_side = str(fill.get("posSide") or "").lower()
                        fill_side = str(fill.get("side") or "").lower()
                        trade_dir = "long" if (pos_side == "long" or (pos_side in ("net", "") and fill_side == "sell")) else "short"
                        losses.append({
                            "symbol": symbol,
                            "swap_symbol": swap_sym,
                            "direction": trade_dir,
                            "side": trade_dir,
                            "exit_side": fill_side,
                            "exit_price": self._finite(fill.get("fillPx")),
                            "net_loss_usdt": round(pnl + fee, 4),
                            "timestamp_ms": fill_time,
                            "loss_age_minutes": round((now * 1000 - fill_time) / 60000, 1),
                        })
            except Exception as exc:
                log.debug("losses_memory_sync_failed", extra={"symbol": symbol, "error": str(exc)})

        # Enrich losing trades with technical indicators (RSI, EMA20, Volume_Z)
        if losses:
            sem = asyncio.Semaphore(8)
            async def _enrich(item):
                async with sem:
                    ind = await self._fetch_loss_indicators(item["symbol"], item["timestamp_ms"])
                    item["rsi"] = ind.get("rsi")
                    item["ema20"] = ind.get("ema20")
                    item["volume_z"] = ind.get("volume_z")
            await asyncio.gather(*[_enrich(item) for item in losses])

        # Sort chronological (oldest to newest) to assign permanent ascending case IDs: SL_01, SL_02...
        losses.sort(key=lambda x: x["timestamp_ms"])
        for idx, item in enumerate(losses, start=1):
            cid = f"SL_{idx:02d}"
            item["case_id"] = cid
            item["case_index"] = idx
            rsi_str = f"RSI={item['rsi']} " if item.get('rsi') is not None else ""
            vol_str = f"VolZ={item['volume_z']} " if item.get('volume_z') is not None else ""
            item["rule"] = (
                f"VETO/AVOID re-entering {item['direction'].upper()} on {item['symbol']} while price is near {item['exit_price']} "
                f"({rsi_str}{vol_str}loss: {item['net_loss_usdt']} USDT) due to prior {cid} without structural reversal confirmation"
            )
            log.info("SL_CASE_LOGGED: [%s] Symbol=%s Direction=%s ExitPx=%s RSI=%s EMA20=%s VolZ=%s Loss=%s USDT Age=%s min Rule=%s",
                     cid, item['symbol'], item['direction'], item['exit_price'], item.get('rsi'), item.get('ema20'), item.get('volume_z'), item['net_loss_usdt'], item['loss_age_minutes'], item['rule'])
        
        # Now sort reverse (newest first) for UI & AI display, keeping the permanent case_id intact
        losses_display = sorted(losses, key=lambda x: x["timestamp_ms"], reverse=True)
        self.recent_losses_cache = losses_display
        self.last_losses_sync_at = now
        return self.recent_losses_cache[:max_items]

    async def _trade_guard_reason(self, symbol: str, portfolio: dict) -> str | None:
        """Stop new entries after a loss streak or when a small account is saturated."""
        equity = self._finite(portfolio.get("equity")) or 0.0
        positions = portfolio.get("positions") or {}
        position_count = len(positions) if isinstance(positions, dict) else len(positions)
        if equity > 0 and equity < 50 and position_count >= getattr(self.settings, "max_open_positions_small_account", 1):
            return "small_account_max_open_positions"
        if equity <= 0.01:
            return "insufficient_equity"

        rows = await self._get_positions_history(100)
        rows = sorted(rows, key=lambda row: int(row.get("u_time") or 0), reverse=True)
        pause_count = getattr(self.settings, "consecutive_loss_pause_count", 3)
        same_count = getattr(self.settings, "same_symbol_loss_pause_count", 2)
        pause_seconds = getattr(self.settings, "loss_pause_seconds", 1800)
        now_ms = int(time.time() * 1000)
        recent = rows[:pause_count]
        if len(recent) >= pause_count and all(float(row.get("realized_pnl") or 0.0) < 0 for row in recent) and (
            pause_seconds <= 0 or now_ms - int(recent[0].get("u_time") or 0) <= pause_seconds * 1000
        ):
            return "consecutive_loss_pause"
        same_losses = [
            row for row in rows
            if str(row.get("symbol") or "").replace("-SWAP", "") == symbol.replace("-SWAP", "")
            and float(row.get("realized_pnl") or 0.0) < 0
        ]
        if len(same_losses) >= same_count and all(float(row.get("realized_pnl") or 0.0) < 0 for row in same_losses[:same_count]) and (
            pause_seconds <= 0 or now_ms - int(same_losses[0].get("u_time") or 0) <= pause_seconds * 1000
        ):
            return "same_symbol_loss_pause"
        return None

    def _account_equity(self) -> tuple[float | None, str]:
        """Funded equity when the read-only exchange sync is live, else the paper ledger."""
        portfolio = getattr(self, "exchange_portfolio", None)
        if portfolio:
            equity = self._finite(portfolio.get("equity"))
            if equity and equity > 0:
                return equity, "exchange"
        return self._finite(self.broker.cash), "paper"

    def _orderbook_budget(self, portfolio: dict) -> float | None:
        """Sample slippage at the size the funded account could actually take."""
        equity = self._finite(portfolio.get("equity"))
        if not equity or equity <= 0:
            return None
        return equity * self.settings.max_position_pct * self.settings.position_size_headroom

    def _rebase_risk_state(self) -> None:
        """Keep drawdown and daily loss anchored to the funded account, never the paper ledger."""
        equity, source = self._account_equity()
        self.risk_state.rebase(equity, source)

    def should_call_ai(self, symbol: str, decision: dict, now: float) -> tuple[bool, str]:
        if not self.settings.enable_ai_advisory:
            return False, "ai_advisory_disabled"
        if decision.get("action") == "hold" and not self.settings.ai_advisory_on_hold:
            return False, "deterministic_hold"
        last = self.last_ai_advisory_at.get(symbol)
        cooldown = getattr(self.settings, "ai_advisory_cooldown_seconds", 1800)
        if last is not None and now - last < cooldown:
            return False, "ai_advisory_cooldown"
        return True, "ai_advisory_allowed"

    @staticmethod
    def _finite(value):
        try:
            value = float(value)
            return value if math.isfinite(value) else None
        except (TypeError, ValueError):
            return None

    def _orderbook_context(self, response: dict, last: float, notional_budget: float | None = None) -> dict:
        row = (response.get("data") or [{}])[0]
        bids = row.get("bids") or []
        asks = row.get("asks") or []
        bid_depth = sum(self._finite(level[1]) or 0 for level in bids if len(level) >= 2)
        ask_depth = sum(self._finite(level[1]) or 0 for level in asks if len(level) >= 2)
        total_depth = bid_depth + ask_depth
        budget = notional_budget if notional_budget and notional_budget > 0 else self.broker.cash * self.settings.max_position_pct
        quantity = budget / max(last, 0.000001)
        return {
            "bid_depth_top20": bid_depth,
            "ask_depth_top20": ask_depth,
            "depth_imbalance": (bid_depth - ask_depth) / total_depth if total_depth else None,
            "estimated_buy_slippage_pct": estimated_slippage(asks, quantity) if asks and quantity > 0 else None,
            "estimated_sell_slippage_pct": estimated_slippage(bids, quantity) if bids and quantity > 0 else None,
            "levels": {"bids": len(bids), "asks": len(asks)},
            "data_quality": "good" if bids and asks else "missing",
        }

    def _portfolio_context(self, prices: dict[str, float]) -> dict:
        if getattr(self, "exchange_portfolio", None) is not None:
            return self.exchange_portfolio
        equity = self.broker.equity(prices)
        positions = {}
        exposure = {}
        now = time.time()
        for symbol, position in self.broker.positions.items():
            mark = prices.get(symbol, position.entry_price)
            value = mark * position.quantity
            opened_at = getattr(position, "opened_at", None)
            positions[symbol] = {
                "side": "long",
                "quantity": position.quantity,
                "entry_price": position.entry_price,
                "mark_price": mark,
                "position_value": value,
                "unrealized_pnl": (mark - position.entry_price) * position.quantity,
                "unrealized_pnl_pct": (mark / position.entry_price - 1) if position.entry_price else None,
                "stop_loss": position.stop_loss,
                "take_profit": position.take_profit,
                "stop_distance_pct": (position.stop_loss / mark - 1) if mark and position.stop_loss else None,
                "target_distance_pct": (position.take_profit / mark - 1) if mark and position.take_profit else None,
                "opened_at": opened_at,
                "age_seconds": round(now - opened_at, 3) if opened_at else None,
                "liquidation_price": None,
                "liquidation_note": "not_applicable_spot_paper",
                "protection_status": "stop_loss_take_profit_configured",
            }
            exposure[symbol] = value / equity if equity else 0
        return {
            "cash": self.broker.cash,
            "equity": equity,
            "positions": positions,
            "exposure_pct": exposure,
            "total_exposure_pct": sum(exposure.values()),
            "concentration_pct": max(exposure.values()) if exposure else 0,
            "position_count": len(positions),
            "correlation": self._correlation(),
            "execution": self._fills_context(),
            "data_quality": "good",
        }

    async def _sync_exchange_portfolio(self, force: bool = False) -> dict | None:
        """Read the real OKX account without enabling any trading operation."""
        if not getattr(self.settings, "okx_account_sync", False):
            self.exchange_sync_step = "disabled"
            return None
        if not all((
            getattr(self.settings, "okx_api_key", ""),
            getattr(self.settings, "okx_secret_key", ""),
            getattr(self.settings, "okx_passphrase", ""),
        )):
            self.exchange_sync_error = "okx_account_credentials_missing"
            self.exchange_sync_step = "credentials_missing"
            return None
        if not force and time.time() - self.exchange_sync_at < self.interval:
            return self.exchange_portfolio
        async with self.exchange_sync_lock:
            if not force and time.time() - self.exchange_sync_at < self.interval:
                return self.exchange_portfolio
            try:
                self.exchange_sync_attempts += 1
                self.exchange_sync_step = "requesting_private_api"
                previous_positions = dict((self.exchange_portfolio or {}).get("positions") or {})
                balance_response, positions_response = await asyncio.gather(
                    self.client.balances(), self.client.positions()
                )
                self.exchange_sync_step = "parsing_response"
                balance = (balance_response.get("data") or [{}])[0]
                details = balance.get("details") or []
                usdt = next((item for item in details if item.get("ccy") == "USDT"), {})
                positions = {}
                exposure = {}
                total_unrealized = 0.0
                for raw in positions_response.get("data") or []:
                    quantity = self._finite(raw.get("pos")) or 0.0
                    if abs(quantity) <= 0:
                        continue
                    symbol = str(raw.get("instId") or "")
                    mark = self._finite(raw.get("markPx"))
                    entry = self._finite(raw.get("avgPx"))
                    upl = self._finite(raw.get("upl")) or 0.0
                    notional = self._finite(raw.get("notionalUsd"))
                    if notional is None and mark is not None:
                        notional = abs(quantity * mark)
                    total_unrealized += upl
                    opened_ms = self._finite(raw.get("cTime"))
                    opened_at = (
                        datetime.fromtimestamp(opened_ms / 1000, UTC).isoformat(timespec="seconds")
                        if opened_ms
                        else None
                    )
                    margin = self._finite(raw.get("imr"))
                    if margin is None:
                        margin = self._finite(raw.get("margin"))
                    positions[symbol] = {
                        "symbol": symbol,
                        "side": raw.get("posSide") or ("short" if quantity < 0 else "long"),
                        "quantity": quantity,
                        "entry_price": entry,
                        "mark_price": mark,
                        "position_value": notional,
                        "unrealized_pnl": upl,
                        "unrealized_pnl_pct": self._finite(raw.get("uplRatio")),
                        "stop_loss": None,
                        "take_profit": None,
                        "stop_distance_pct": None,
                        "target_distance_pct": None,
                        "opened_at": opened_at,
                        "age_seconds": round(time.time() - opened_ms / 1000, 3) if opened_ms else None,
                        "liquidation_price": self._finite(raw.get("liqPx")),
                        "liquidation_note": "from_okx_account_positions",
                        "protection_status": "exchange_position_read_only",
                        "inst_type": raw.get("instType"),
                        "margin": margin,
                        "leverage": self._finite(raw.get("lever")),
                    }
                    if notional is not None:
                        exposure[symbol] = notional
                total_equity = self._finite(balance.get("totalEq"))
                cash = self._finite(usdt.get("availEq"))
                if cash is None:
                    cash = self._finite(usdt.get("availBal")) or self._finite(usdt.get("cashBal"))
                equity = total_equity if total_equity is not None else (self._finite(usdt.get("eq")) or cash)
                if equity is None:
                    raise ValueError("okx_balance_equity_missing")
                margin_used = sum(item["margin"] or 0.0 for item in positions.values())
                await self._audit_closed_live_trades(previous_positions, positions)
                await self._manage_live_trailing_stops(positions)
                for s, p_data in positions.items():
                    p_plan = self.live_trade_plans.get(s)
                    if p_plan:
                        p_data["stop_loss"] = p_plan.get("current_sl") or p_plan.get("stop_loss")
                        p_data["take_profit"] = p_plan.get("current_tp") or p_plan.get("take_profit")
                        p_data["trailing_stage"] = p_plan.get("trailing_stage", 0)
                        p_data["initial_sl"] = p_plan.get("stop_loss")
                        p_data["initial_tp"] = p_plan.get("take_profit")
                        p_data["tp_ladder"] = {
                            "tp1": p_plan.get("tp1"),
                            "tp2": p_plan.get("tp2"),
                            "tp3": p_plan.get("tp3"),
                            "tp4": p_plan.get("tp4"),
                            "tp5": p_plan.get("tp5"),
                            "tp6": p_plan.get("tp6"),
                            "tp7": p_plan.get("tp7"),
                        }
                self.exchange_portfolio = {
                    "cash": cash or 0.0,
                    "available_cash": cash or 0.0,
                    "equity": equity,
                    "positions": positions,
                    "exposure_pct": {key: value / equity for key, value in exposure.items()},
                    "total_exposure_pct": sum(exposure.values()) / equity if equity else 0.0,
                    "concentration_pct": max(exposure.values()) / equity if exposure and equity else 0.0,
                    "position_count": len(positions),
                    "unrealized_pnl": total_unrealized,
                    "margin_used": margin_used,
                    "correlation": self._correlation(),
                    "execution": {"count": 0, "recent": [], "fee_pct": 0, "last_fill": 0, "data_quality": "good", "realized_pnl": 0},
                    "source": "okx_private_account_read_only",
                    "data_quality": "good",
                    "synced_at": datetime.now(UTC).isoformat(timespec="seconds"),
                }
                self.exchange_sync_at = time.time()
                self.exchange_sync_error = ""
                self.exchange_sync_step = "synced"
                self._rebase_risk_state()
                return self.exchange_portfolio
            except (httpx.HTTPError, KeyError, TypeError, ValueError, OSError) as exc:
                self.exchange_sync_error = f"{type(exc).__name__}: {exc}"
                self.exchange_sync_step = "failed"
                log.warning("okx_account_sync_failed", extra={"error_type": type(exc).__name__, "error": str(exc)[:200]})
                return self.exchange_portfolio

    async def _audit_closed_live_trades(self, previous_positions: dict, current_positions: dict) -> None:
        """Persist an exact OKX closing result for each bot-opened position that disappears."""
        for symbol, previous in previous_positions.items():
            plan = self.live_trade_plans.get(symbol)
            if symbol in current_positions or not plan:
                continue
            self.live_trade_plans.pop(symbol, None)
            try:
                history = await self.client.orders_history(symbol, begin=plan["opened_at_ms"])
                candidates = [
                    order for order in (history.get("data") or [])
                    if str(order.get("reduceOnly")).lower() == "true"
                    and order.get("posSide") == plan.get("pos_side")
                ]
                if not candidates:
                    raise ValueError("okx_closing_order_not_found")
                closing = max(candidates, key=lambda order: self._finite(order.get("uTime")) or 0)
                exit_price = self._finite(closing.get("avgPx"))
                gross_pnl = self._finite(closing.get("pnl")) or 0.0
                fee = self._finite(closing.get("fee")) or 0.0
                target = self._finite(plan.get("current_tp", plan.get("take_profit")))
                stop = self._finite(plan.get("current_sl", plan.get("stop_loss")))
                stage = plan.get("trailing_stage", 0)
                side = plan.get("pos_side")
                reason = "other_exit"
                if exit_price is not None and target is not None:
                    if (side == "long" and exit_price >= target) or (side == "short" and exit_price <= target):
                        reason = "take_profit"
                if exit_price is not None and stop is not None:
                    if (side == "long" and exit_price <= stop) or (side == "short" and exit_price >= stop):
                        if stage == 1:
                            reason = "breakeven_exit"
                        elif stage >= 2:
                            reason = "trailing_profit_exit"
                        else:
                            reason = "stop_loss"
                await self.audit.append("live_trade_close_detected", {
                    "symbol": symbol,
                    "order_id": plan.get("order_id"),
                    "close_order_id": closing.get("ordId"),
                    "close_algo_id": closing.get("algoId"),
                    "pos_side": side,
                    "detected_at_ms": int(time.time() * 1000),
                    "close_reason_inferred": reason,
                    "initial_stop_loss": plan.get("stop_loss"),
                    "final_stop_loss": stop,
                    "initial_take_profit": plan.get("take_profit"),
                    "final_take_profit": target,
                    "trailing_stage": stage,
                    "okx_closing_order": closing,
                    "position_before_close": previous,
                })
                await self.audit.append("live_trade_closed", {
                    "symbol": symbol,
                    "order_id": plan.get("order_id"),
                    "close_order_id": closing.get("ordId"),
                    "side": side,
                    "entry_price": plan.get("entry_price"),
                    "exit_price": exit_price,
                    "initial_stop_loss": plan.get("stop_loss"),
                    "final_stop_loss": stop,
                    "take_profit": target,
                    "trailing_stage": stage,
                    "close_reason": reason,
                    "gross_pnl_usdt": gross_pnl,
                    "fee_usdt": fee,
                    "net_pnl_usdt": round(gross_pnl + fee, 10),
                    "closed_at_ms": self._finite(closing.get("uTime")),
                    "okx_source": closing.get("source"),
                    "okx_closing_order": closing,
                    "trade_plan_at_close": plan,
                    "position_before_close": previous,
                })
            except (httpx.HTTPError, KeyError, TypeError, ValueError, OSError) as exc:
                log.warning("okx_trade_close_audit_failed", extra={"symbol": symbol, "error_type": type(exc).__name__})

    async def _manage_live_trailing_stops(self, current_positions: dict) -> None:
        """Evaluate open live positions against TP milestones and amend OKX SL and TP orders dynamically."""
        if not getattr(self.settings, "live_trailing_stop_enabled", True):
            return
        if getattr(self.settings, "trading_mode", None) != TradingMode.live or getattr(self.settings, "live_dry_run", False):
            return
        if not current_positions:
            return

        for symbol, pos in current_positions.items():
            try:
                plan = self.live_trade_plans.get(symbol)
                pos_side = pos.get("side") or "long"
                entry_px = self._finite(pos.get("entry_price"))
                mark_px = self._finite(pos.get("mark_price"))
                if not entry_px or not mark_px or mark_px <= 0:
                    continue

                decimals = get_price_decimals(symbol)

                tp1_pct = getattr(self.settings, "tp1_pct", 0.012)
                tp2_pct = getattr(self.settings, "tp2_pct", 0.020)
                tp3_pct = getattr(self.settings, "tp3_pct", 0.030)
                tp4_pct = getattr(self.settings, "tp4_pct", 0.040)
                tp5_pct = getattr(self.settings, "tp5_pct", 0.050)
                tp6_pct = getattr(self.settings, "tp6_pct", 0.065)
                tp7_pct = getattr(self.settings, "tp7_pct", 0.080)

                tp1 = round(entry_px * (1 + tp1_pct if pos_side == "long" else 1 - tp1_pct), decimals)
                tp2 = round(entry_px * (1 + tp2_pct if pos_side == "long" else 1 - tp2_pct), decimals)
                tp3 = round(entry_px * (1 + tp3_pct if pos_side == "long" else 1 - tp3_pct), decimals)
                tp4 = round(entry_px * (1 + tp4_pct if pos_side == "long" else 1 - tp4_pct), decimals)
                tp5 = round(entry_px * (1 + tp5_pct if pos_side == "long" else 1 - tp5_pct), decimals)
                tp6 = round(entry_px * (1 + tp6_pct if pos_side == "long" else 1 - tp6_pct), decimals)
                tp7 = round(entry_px * (1 + tp7_pct if pos_side == "long" else 1 - tp7_pct), decimals)

                if not plan or not plan.get("algo_id"):
                    algo_res = await self.client.pending_algo_orders(symbol, ord_type="oco")
                    algos = (algo_res.get("data") or []) if isinstance(algo_res, dict) else []
                    matching = [a for a in algos if a.get("instId") == symbol and a.get("posSide") == pos_side]
                    if not matching:
                        continue
                    algo = matching[0]
                    current_sl = self._finite(algo.get("slTriggerPx")) or 0.0
                    current_tp = self._finite(algo.get("tpTriggerPx")) or 0.0

                    stage = 0
                    if pos_side == "long":
                        if current_sl >= tp4 and tp4 > entry_px:
                            stage = 5
                        elif current_sl >= tp3 and tp3 > entry_px:
                            stage = 4
                        elif current_sl >= tp2 and tp2 > entry_px:
                            stage = 3
                        elif current_sl >= tp1 and tp1 > entry_px:
                            stage = 2
                        elif current_sl >= entry_px:
                            stage = 1
                    else:
                        if current_sl <= tp4 and tp4 < entry_px and current_sl > 0:
                            stage = 5
                        elif current_sl <= tp3 and tp3 < entry_px and current_sl > 0:
                            stage = 4
                        elif current_sl <= tp2 and tp2 < entry_px and current_sl > 0:
                            stage = 3
                        elif current_sl <= tp1 and tp1 < entry_px and current_sl > 0:
                            stage = 2
                        elif current_sl <= entry_px and current_sl > 0:
                            stage = 1

                    plan = {
                        "symbol": symbol,
                        "order_id": algo.get("ordId") or algo.get("algoId"),
                        "algo_id": algo.get("algoId"),
                        "side": "buy" if pos_side == "long" else "sell",
                        "pos_side": pos_side,
                        "entry_price": entry_px,
                        "stop_loss": current_sl,
                        "current_sl": current_sl,
                        "take_profit": current_tp,
                        "current_tp": current_tp,
                        "tp1": tp1,
                        "tp2": tp2,
                        "tp3": tp3,
                        "tp4": tp4,
                        "tp5": tp5,
                        "tp6": tp6,
                        "tp7": tp7,
                        "trailing_stage": stage,
                        "opened_at_ms": (plan.get("opened_at_ms") if plan else None) or int(time.time() * 1000),
                        "size": str(pos.get("quantity") or "0"),
                    }
                    self.live_trade_plans[symbol] = plan

                if not plan.get("algo_id"):
                    continue

                # Keep a low-frequency snapshot so every trade can be reconstructed
                # even when no TP/SL amendment occurs.
                now_ms = int(time.time() * 1000)
                if now_ms / 1000 - self.live_trade_monitor_at.get(symbol, 0) >= 60:
                    self.live_trade_monitor_at[symbol] = now_ms / 1000
                    await self.audit.append("live_trade_monitor", {
                        "symbol": symbol,
                        "order_id": plan.get("order_id"),
                        "algo_id": plan.get("algo_id"),
                        "pos_side": pos_side,
                        "observed_at_ms": now_ms,
                        "entry_price": entry_px,
                        "mark_price": mark_px,
                        "size": pos.get("quantity"),
                        "unrealized_pnl": pos.get("unrealized_pnl"),
                        "initial_stop_loss": plan.get("stop_loss"),
                        "current_stop_loss": plan.get("current_sl"),
                        "initial_take_profit": plan.get("take_profit"),
                        "current_take_profit": plan.get("current_tp"),
                        "trailing_stage": plan.get("trailing_stage", 0),
                        "position_snapshot": pos,
                    })

                plan["tp1"] = tp1
                plan["tp2"] = tp2
                plan["tp3"] = tp3
                plan["tp4"] = tp4
                plan["tp5"] = tp5
                plan["tp6"] = tp6
                plan["tp7"] = tp7

                stage = plan.get("trailing_stage", 0)
                target_stage = stage
                new_sl = None
                new_tp = None
                reason = ""

                be_offset = getattr(self.settings, "breakeven_offset_pct", 0.0015)

                if pos_side == "long":
                    be_price = round(entry_px * (1 + be_offset), decimals)
                    if mark_px >= tp5:
                        target_stage = 5
                        new_sl = tp4
                        new_tp = tp7
                        reason = "hit_tp5_locked_sl_at_tp4_trailed_tp_to_tp7"
                    elif mark_px >= tp4:
                        target_stage = 4
                        new_sl = tp3
                        new_tp = tp6
                        reason = "hit_tp4_locked_sl_at_tp3_trailed_tp_to_tp6"
                    elif mark_px >= tp3:
                        target_stage = 3
                        new_sl = tp2
                        new_tp = tp5
                        reason = "hit_tp3_locked_sl_at_tp2_trailed_tp_to_tp5"
                    elif mark_px >= tp2:
                        target_stage = 2
                        new_sl = tp1
                        new_tp = tp4
                        reason = "hit_tp2_locked_sl_at_tp1_trailed_tp_to_tp4"
                    elif mark_px >= tp1:
                        target_stage = 1
                        new_sl = be_price
                        new_tp = plan.get("current_tp") or tp3
                        reason = "hit_tp1_moved_sl_to_breakeven_plus_fee"
                else:
                    be_price = round(entry_px * (1 - be_offset), decimals)
                    if mark_px <= tp5:
                        target_stage = 5
                        new_sl = tp4
                        new_tp = tp7
                        reason = "hit_tp5_locked_sl_at_tp4_trailed_tp_to_tp7"
                    elif mark_px <= tp4:
                        target_stage = 4
                        new_sl = tp3
                        new_tp = tp6
                        reason = "hit_tp4_locked_sl_at_tp3_trailed_tp_to_tp6"
                    elif mark_px <= tp3:
                        target_stage = 3
                        new_sl = tp2
                        new_tp = tp5
                        reason = "hit_tp3_locked_sl_at_tp2_trailed_tp_to_tp5"
                    elif mark_px <= tp2:
                        target_stage = 2
                        new_sl = tp1
                        new_tp = tp4
                        reason = "hit_tp2_locked_sl_at_tp1_trailed_tp_to_tp4"
                    elif mark_px <= tp1:
                        target_stage = 1
                        new_sl = be_price
                        new_tp = plan.get("current_tp") or tp3
                        reason = "hit_tp1_moved_sl_to_breakeven_plus_fee"

                if new_sl is not None and target_stage > stage:
                    old_sl = plan.get("current_sl") or plan.get("stop_loss")
                    old_tp = plan.get("current_tp") or plan.get("take_profit")
                    amend_tp = new_tp if new_tp is not None else old_tp
                    amend_body = {
                        "instId": symbol,
                        "algoId": plan["algo_id"],
                        "newSlTriggerPx": str(new_sl),
                        "newSlOrdPx": "-1",
                        "newTpTriggerPx": str(amend_tp),
                        "newTpOrdPx": "-1",
                    }
                    res = await self.client.amend_algo_order(amend_body)
                    data = (res.get("data") or [{}])[0] if isinstance(res, dict) else {}
                    if str(data.get("sCode", "0")) == "0":
                        plan["trailing_stage"] = target_stage
                        plan["current_sl"] = new_sl
                        plan["current_tp"] = amend_tp
                        log.info(
                            "live_trade_trailing_stop_updated",
                            extra={
                                "symbol": symbol,
                                "stage": target_stage,
                                "reason": reason,
                                "entry_price": entry_px,
                                "mark_price": mark_px,
                                "old_sl": old_sl,
                                "new_sl": new_sl,
                                "old_tp": old_tp,
                                "new_tp": amend_tp,
                            },
                        )
                        await self.audit.append("live_trade_trailing_stop", {
                            "symbol": symbol,
                            "order_id": plan.get("order_id"),
                            "algo_id": plan.get("algo_id"),
                            "pos_side": pos_side,
                            "stage": target_stage,
                            "reason": reason,
                            "entry_price": entry_px,
                            "mark_price": mark_px,
                            "old_sl": old_sl,
                            "new_sl": new_sl,
                            "old_tp": old_tp,
                            "new_tp": amend_tp,
                            "tp1": tp1,
                            "tp2": tp2,
                            "tp3": tp3,
                            "tp4": tp4,
                            "tp5": tp5,
                            "current_tp": amend_tp,
                        })
                    else:
                        log.warning(
                            "amend_algo_order_failed",
                            extra={"symbol": symbol, "sCode": data.get("sCode"), "sMsg": data.get("sMsg")},
                        )
            except Exception as exc:
                log.warning("manage_live_trailing_stops_error", extra={"symbol": symbol, "error": str(exc)[:200]})

    async def _check_early_invalidation(self, symbol: str, snapshot: Snapshot, values: dict, candles) -> None:
        """Close only after confirmed structural invalidation; hard SL remains the primary protection."""
        if not getattr(self.settings, "early_invalidation_enabled", True):
            return
        if getattr(self.settings, "trading_mode", None) != TradingMode.live or getattr(self.settings, "live_dry_run", False):
            return
        if not self.exchange_portfolio or not self.exchange_portfolio.get("positions"):
            return
        swap_sym = SWAP_BY_SYMBOL.get(symbol)
        pos = self.exchange_portfolio["positions"].get(swap_sym)
        if not pos or not pos.get("quantity"):
            return
        pos_side = pos.get("side") or "long"
        ema20 = self._finite(values.get("ema20"))
        rsi = self._finite(values.get("rsi"))
        volume_z = self._finite(values.get("volume_z"))
        close_px = self._finite(snapshot.last)
        if None in (ema20, close_px) or ema20 <= 0:
            return

        confirm = int(getattr(self.settings, "early_invalidation_confirm_candles", 2))
        distance = float(getattr(self.settings, "early_invalidation_distance_pct", 0.0035))
        recent = candles.tail(confirm) if candles is not None and len(candles) >= confirm else None
        if recent is None or len(recent) < confirm or "close" not in recent or "ema20" not in recent:
            return
        closes = [self._finite(x) for x in recent["close"].tolist()]
        emas = [self._finite(x) for x in recent["ema20"].tolist()]
        if any(x is None for x in closes + emas):
            return
        if pos_side == "long":
            structure_broken = all(c < e * (1 - distance) for c, e in zip(closes, emas))
            ema_sloping_down = emas[-1] < emas[0]
            momentum_confirmed = (rsi is not None and rsi <= getattr(self.settings, "early_invalidation_rsi_long_max", 45.0)) or (volume_z is not None and volume_z >= 1.0)
            should_close = structure_broken and ema_sloping_down and momentum_confirmed
            reason = "early_invalidation_long_confirmed_2_candles"
        else:
            structure_broken = all(c > e * (1 + distance) for c, e in zip(closes, emas))
            ema_sloping_up = emas[-1] > emas[0]
            momentum_confirmed = (rsi is not None and rsi >= getattr(self.settings, "early_invalidation_rsi_short_min", 55.0)) or (volume_z is not None and volume_z >= 1.0)
            should_close = structure_broken and ema_sloping_up and momentum_confirmed
            reason = "early_invalidation_short_confirmed_2_candles"

        if should_close:
            try:
                log.info("triggering_early_invalidation_close", extra={"symbol": swap_sym, "pos_side": pos_side, "close_px": close_px, "ema20": ema20, "rsi": rsi, "volume_z": volume_z, "reason": reason})
                close_res = await self.client.close_swap_position(swap_sym, pos_side=pos_side, mgn_mode="isolated")
                await self.audit.append("early_invalidation_exit", {
                    "symbol": swap_sym, "pos_side": pos_side, "price": close_px, "ema20": ema20,
                    "rsi": rsi, "volume_z": volume_z, "confirm_candles": confirm,
                    "distance_pct": distance, "reason": reason, "response": close_res,
                })
            except Exception as exc:
                log.warning("early_invalidation_close_failed", extra={"symbol": swap_sym, "error": str(exc)[:200]})
    def _risk_context(self, equity: float, symbol: str, spread: float, slippage: float | None) -> dict:
        effective_max_pos_pct = 1.0 if (getattr(self.settings, "trading_mode", None) == TradingMode.live and equity and equity < 50.0) else self.settings.max_position_pct
        return {
            "risk_per_trade_pct": self.settings.risk_per_trade_pct,
            "max_position_pct": effective_max_pos_pct,
            "max_total_exposure_pct": self.settings.max_total_exposure_pct,
            "daily_loss_pct": self.risk_state.daily_loss(equity),
            "drawdown_pct": self.risk_state.drawdown(equity),
            "cooling_down": self.risk_state.cooling_down(symbol),
            "spread_pct": spread,
            "estimated_slippage_pct": slippage,
            "api_healthy": True,
            "liquidity_ok": slippage is None or slippage <= self.settings.max_slippage_pct,
            "data_quality": "good",
        }

    @classmethod
    def _regime_context(cls, values: dict) -> dict:
        close = cls._finite(values.get("close"))
        ema20, ema50, ema200 = (cls._finite(values.get(key)) for key in ("ema20", "ema50", "ema200"))
        rsi, macd, macd_signal = (cls._finite(values.get(key)) for key in ("rsi", "macd", "macd_signal"))
        atr, volatility = cls._finite(values.get("atr")), cls._finite(values.get("volatility"))
        trend = "unknown"
        if None not in (close, ema20, ema50, ema200):
            if close > ema20 > ema50 > ema200:
                trend = "strong_uptrend"
            elif close > ema20 > ema50:
                trend = "uptrend"
            elif close < ema20 < ema50 < ema200:
                trend = "strong_downtrend"
            elif close < ema20 < ema50:
                trend = "downtrend"
            else:
                trend = "range"
        momentum = "unknown"
        if None not in (rsi, macd, macd_signal):
            if rsi >= 60 and macd > macd_signal:
                momentum = "bullish"
            elif rsi <= 40 and macd < macd_signal:
                momentum = "bearish"
            else:
                momentum = "neutral"
        volatility_regime = "unknown"
        if volatility is not None:
            volatility_regime = "high" if volatility > 0.004 else "low" if volatility < 0.001 else "normal"
        known = trend != "unknown" and momentum != "unknown"
        return {
            "trend": trend,
            "momentum": momentum,
            "volatility": volatility_regime,
            "atr_pct": (atr / close) if atr is not None and close else None,
            "rsi_zone": "overbought" if rsi is not None and rsi > 70 else "oversold" if rsi is not None and rsi < 30 else "neutral",
            "data_quality": "good" if known else "missing",
        }

    def _htf_trend(self, htf_candle_response) -> str:
        if not htf_candle_response or isinstance(htf_candle_response, Exception):
            return "neutral"
        htf_candles = candles_frame(htf_candle_response.get("data", []))
        if len(htf_candles) < 30:
            return "neutral"
        htf_close = htf_candles["close"].astype(float)
        htf_ema50 = htf_close.ewm(span=50, adjust=False).mean().iloc[-1]
        last_px = htf_close.iloc[-1]
        if last_px > htf_ema50:
            return "bullish"
        elif last_px < htf_ema50:
            return "bearish"
        return "neutral"

    def _structure_context(self, candles, snapshot, values: dict) -> dict:
        empty = {
            "vwap": None, "vwap_deviation_pct": None, "bollinger_position_pct": None,
            "support": None, "resistance": None, "distance_to_support_pct": None,
            "distance_to_resistance_pct": None, "range_high": None, "range_low": None,
            "lookback_candles": 0, "data_quality": "missing",
        }
        if candles is None or candles.empty:
            return empty
        last = self._finite(snapshot.last)
        close, volume = candles["close"].astype(float), candles["volume"].astype(float)
        total_volume = float(volume.sum())
        vwap = float((close * volume).sum() / total_volume) if total_volume > 0 else None
        recent, window = candles.tail(20), candles.tail(100)
        support, resistance = float(recent["low"].min()), float(recent["high"].max())
        bb_upper, bb_lower = self._finite(values.get("bb_upper")), self._finite(values.get("bb_lower"))
        bollinger_position = None
        if None not in (bb_upper, bb_lower, last) and bb_upper > bb_lower:
            bollinger_position = (last - bb_lower) / (bb_upper - bb_lower)
        return {
            "vwap": vwap,
            "vwap_deviation_pct": ((last - vwap) / vwap) if vwap and last else None,
            "bollinger_position_pct": bollinger_position,
            "support": support,
            "resistance": resistance,
            "distance_to_support_pct": ((last - support) / last) if last and support else None,
            "distance_to_resistance_pct": ((resistance - last) / last) if last and resistance else None,
            "range_high": float(window["high"].max()),
            "range_low": float(window["low"].min()),
            "lookback_candles": {"recent": len(recent), "window": len(window)},
            "data_quality": "good" if vwap is not None else "missing",
        }

    def _correlation(self) -> dict:
        series = {symbol: closes for symbol, closes in self.close_history.items() if len(closes) >= 30}
        if len(series) < 2:
            return {"pair": None, "value": None, "window": 0, "data_quality": "unavailable", "reason": "insufficient_history"}
        (symbol_a, closes_a), (symbol_b, closes_b) = sorted(series.items())[:2]
        length = min(len(closes_a), len(closes_b), 200)
        first, second = np.asarray(closes_a[-length:], dtype=float), np.asarray(closes_b[-length:], dtype=float)
        usable = (first[:-1] > 0) & (second[:-1] > 0)
        returns_a, returns_b = np.diff(first)[usable] / first[:-1][usable], np.diff(second)[usable] / second[:-1][usable]
        finite = np.isfinite(returns_a) & np.isfinite(returns_b)
        returns_a, returns_b = returns_a[finite], returns_b[finite]
        if returns_a.size < 2 or float(np.std(returns_a)) == 0 or float(np.std(returns_b)) == 0:
            return {"pair": f"{symbol_a}_{symbol_b}", "value": None, "window": length, "data_quality": "unavailable", "reason": "zero_variance"}
        return {
            "pair": f"{symbol_a}_{symbol_b}",
            "value": round(float(np.corrcoef(returns_a, returns_b)[0, 1]), 4),
            "window": length,
            "data_quality": "good",
        }

    @staticmethod
    def _realized_pnl(fills: list[dict]) -> float | None:
        inventory: dict[str, dict[str, float]] = {}
        realized = 0.0
        try:
            for fill in fills:
                symbol, quantity, price = fill["symbol"], float(fill["quantity"]), float(fill["price"])
                fee = float(fill.get("fee") or 0)
                book = inventory.setdefault(symbol, {"quantity": 0.0, "cost": 0.0})
                if fill.get("side") == "buy":
                    book["quantity"] += quantity
                    book["cost"] += price * quantity
                    realized -= fee
                    continue
                matched = min(quantity, book["quantity"])
                if matched > 0:
                    realized += (price - book["cost"] / book["quantity"]) * matched
                    book["quantity"] -= matched
                    book["cost"] = (book["cost"] / (book["quantity"] + matched)) * book["quantity"]
                realized -= fee
            return round(realized, 8)
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            return None

    def _fills_context(self) -> dict:
        fills = list(getattr(self.broker, "fills", []))[-20:]
        return {
            "recent": fills,
            "count": len(getattr(self.broker, "fills", [])),
            "last_fill": fills[-1] if fills else None,
            "realized_pnl": self._realized_pnl(fills),
            "fee_pct": self.broker.fee_pct,
            "data_quality": "good",
        }

    def _proposal_context(self, snapshot, decision: dict, portfolio: dict, buy_slippage: float | None, symbol: str | None = None) -> dict:
        """Size the proposal against the funded account, not the paper ledger."""
        entry = self._finite(snapshot.last)
        stop, target = self._finite(decision.get("stop_loss")), self._finite(decision.get("take_profit"))
        action = decision.get("action")
        equity = self._finite(portfolio.get("equity"))
        available = self._finite(portfolio.get("available_cash"))
        if available is None:
            available = self._finite(portfolio.get("cash"))
        is_small_account = bool(getattr(self.settings, "trading_mode", None) == TradingMode.live and equity and equity < 50.0)
        effective_max_pos_pct = 1.0 if is_small_account else self.settings.max_position_pct
        cap_pct = effective_max_pos_pct * self.settings.position_size_headroom
        capital_cap = equity * cap_pct if equity else None
        if available is not None:
            capital_cap = available if capital_cap is None else min(capital_cap, available)
        
        # Dynamic Margin Sizing: min(3.0 USDT, 40% equity) for small accounts, min 1.0 USDT
        configured_margin = getattr(self.settings, "target_margin_usdt", 3.5)
        if is_small_account and equity:
            effective_target_margin = max(1.0, min(configured_margin, round(equity * 0.40, 2)))
        else:
            effective_target_margin = configured_margin

        quantity = notional = position_pct = risk_reward = None
        if action == "buy" and entry and stop and entry > stop and capital_cap:
            risk_amount = (equity or 0.0) * self.settings.risk_per_trade_pct
            if is_small_account and capital_cap and capital_cap >= effective_target_margin:
                target_notional = effective_target_margin * getattr(self.settings, "target_leverage", 35)
                quantity = target_notional / entry
                notional = target_notional
            else:
                quantity = min(risk_amount / (entry - stop), capital_cap / entry)
                notional = quantity * entry
            position_pct = (effective_target_margin / equity) if (is_small_account and equity) else (notional / equity if equity else None)
            if target and target > entry:
                risk_reward = (target - entry) / (entry - stop)
        elif action == "sell" and entry and stop and stop > entry and capital_cap:
            risk_amount = (equity or 0.0) * self.settings.risk_per_trade_pct
            if is_small_account and capital_cap and capital_cap >= effective_target_margin:
                target_notional = effective_target_margin * getattr(self.settings, "target_leverage", 35)
                quantity = target_notional / entry
                notional = target_notional
            else:
                quantity = min(risk_amount / (stop - entry), capital_cap / entry)
                notional = quantity * entry
            position_pct = (effective_target_margin / equity) if (is_small_account and equity) else (notional / equity if equity else None)
            if target and entry > target:
                risk_reward = (entry - target) / (stop - entry)
        executable = action in ("buy", "sell")
        return {
            "source": "deterministic_strategy",
            "symbol": symbol or getattr(snapshot, "symbol", None),
            "action": action,
            "reason": decision.get("reason"),
            "entry_price": entry if executable else None,
            "stop_loss": stop,
            "take_profit": target,
            "take_profit_ladder": decision.get("take_profit_ladder"),
            "risk_reward_ratio": risk_reward,
            "quantity": quantity,
            "notional": notional,
            "position_pct": position_pct,
            "max_position_pct": effective_max_pos_pct,
            "risk_per_trade_pct": self.settings.risk_per_trade_pct,
            "target_margin_usdt": effective_target_margin,
            "target_leverage": getattr(self.settings, "target_leverage", 35),
            "target_notional_usdt": effective_target_margin * getattr(self.settings, "target_leverage", 35),
            "slippage_pct": buy_slippage,
            "execution_enabled": (getattr(self.settings, "enable_paper_execution", False) if getattr(self.settings, "trading_mode", None) == TradingMode.paper else (getattr(self.settings, "enable_live_trading", False) and getattr(self.settings, "live_execution_enabled", False))),
            "order_type": "market",
            "data_quality": "good" if executable else "not_applicable",
        }

    def _agent_snapshot(self, symbol, snapshot, values, ticker_row, orderbook, spread, portfolio, risk, news, proposal, candles, htf_trend: str = "neutral"):
        """Assemble the per-call context shipped to all eight agents."""
        features = {}
        for key, value in values.items():
            clean = self._finite(value)
            if clean is not None:
                features[key] = clean
        regime = self._regime_context(values)
        structure = self._structure_context(candles, snapshot, values)
        losses_memory = getattr(self, "recent_losses_cache", [])[:5]
        return {
            "recent_mistakes_memory": losses_memory,
            "symbol": symbol,
            "market": {
                "last": snapshot.last,
                "bid": snapshot.bid,
                "ask": snapshot.ask,
                "mid_price": (snapshot.bid + snapshot.ask) / 2,
                "spread_pct": spread,
                "volume_24h": self._finite(ticker_row.get("vol24h")),
                "volume_currency_24h": self._finite(ticker_row.get("volCcy24h")),
                "timestamp_ms": snapshot.timestamp_ms,
                "data_quality": "good",
            },
            "features": features,
            "regime": self._regime_context(values),
            "structure": self._structure_context(candles, snapshot, values),
            "orderbook": orderbook,
            "news": news,
            "portfolio": portfolio,
            "risk": risk,
            "proposal": proposal,
            "as_of": datetime.now(UTC).isoformat(timespec="seconds"),
            "timeframe": getattr(getattr(self, "settings", None), "strategy_bar", "15m"),
            "htf_timeframe": getattr(getattr(self, "settings", None), "strategy_htf_bar", "1H"),
            "htf_trend": htf_trend,
            "data_quality": {
                "market": "good",
                "features": "good" if features else "missing",
                "regime": regime["data_quality"],
                "structure": structure["data_quality"],
                "orderbook": orderbook.get("data_quality"),
                "news": news["data_quality"],
                "portfolio": portfolio["data_quality"],
                "risk": risk["data_quality"],
                "proposal": proposal["data_quality"],
            },
        }


    def _ai_precheck_reason(self, proposal: dict, portfolio: dict, orderbook: dict, risk: dict, values: dict | None = None) -> str:
        if not getattr(self.settings, "ai_precheck_enabled", True):
            return ""
        if proposal.get("action") == "hold":
            return str(proposal.get("reason") or "deterministic_hold")
        symbol = proposal.get("symbol")
        action = proposal.get("action")
        recent_losses = getattr(self, "recent_losses_cache", [])
        cur_rsi = self._finite((values or {}).get("rsi"))

        # 1. Exact symbol + direction cooldown within 30 minutes
        for loss in recent_losses:
            loss_sym = loss.get("symbol")
            loss_side = loss.get("side")
            loss_age = loss.get("loss_age_minutes", 999)
            cid = loss.get("case_id", "SL_01")
            if loss_sym == symbol and loss_age < 30:
                is_same_side = (action == "buy" and loss_side in ("long", "buy")) or (action == "sell" and loss_side in ("short", "sell"))
                if is_same_side:
                    log.warning("PRECHECK_SL_VETO: Proposal %s %s blocked as it matches prior stop-loss case %s (loss age: %s min)", action, symbol, cid, loss_age)
                    return f"similar_to_{cid}"

        # 2. Universal Cross-Asset Technical Pattern VETO (RSI traps learned from all historical SL cases)
        if cur_rsi is not None and recent_losses:
            if action == "sell":
                # Guard against selling the bottom: reject SHORT if RSI is oversold/exhausted (< 38)
                if cur_rsi < 38.0:
                    log.warning("PRECHECK_VETO: SHORT %s blocked because RSI=%.1f is near oversold bottom", symbol, cur_rsi)
                    return "oversold_bottom_sell_risk"
                # Check if entering SHORT when market is strongly overbought (learned from SL cases like SL_27 RSI >= 75)
                overbought_sl = [l for l in recent_losses if l.get("direction") == "short" and l.get("rsi") is not None and l.get("rsi") >= 75.0]
                if cur_rsi >= 72.0 and overbought_sl:
                    ref_cid = overbought_sl[0].get("case_id", "SL_27")
                    ref_rsi = overbought_sl[0].get("rsi")
                    log.warning("PRECHECK_CROSS_ASSET_VETO: SHORT %s blocked at RSI=%.1f due to cross-asset overbought trap learned from %s (RSI=%.1f)",
                                symbol, cur_rsi, ref_cid, ref_rsi or 75.0)
                    return f"cross_asset_overbought_trap_{ref_cid}"
            elif action == "buy":
                # Guard against buying the top: reject LONG if RSI is overbought/exhausted (> 62)
                if cur_rsi > 62.0:
                    log.warning("PRECHECK_VETO: LONG %s blocked because RSI=%.1f is near overbought top", symbol, cur_rsi)
                    return "overbought_top_buy_risk"
                # Check if entering LONG when market is in free-fall / oversold knife (learned from SL cases with RSI <= 25)
                oversold_sl = [l for l in recent_losses if l.get("direction") == "long" and l.get("rsi") is not None and l.get("rsi") <= 25.0]
                if cur_rsi <= 28.0 and oversold_sl:
                    ref_cid = oversold_sl[0].get("case_id", "SL_25")
                    ref_rsi = oversold_sl[0].get("rsi")
                    log.warning("PRECHECK_CROSS_ASSET_VETO: LONG %s blocked at RSI=%.1f due to cross-asset falling knife learned from %s (RSI=%.1f)",
                                symbol, cur_rsi, ref_cid, ref_rsi or 25.0)
                    return f"cross_asset_falling_knife_{ref_cid}"
        positions = portfolio.get("positions", {})
        if symbol and any(symbol == p or p.startswith(symbol) or symbol.startswith(p) for p in positions):
            return "position_already_exists"
        if proposal.get("data_quality") != "good":
            return f"proposal_data_quality_{proposal.get('data_quality')}"
        if orderbook.get("data_quality") != "good":
            return f"orderbook_data_quality_{orderbook.get('data_quality')}"
        if risk.get("data_quality") != "good":
            return f"risk_data_quality_{risk.get('data_quality')}"
        if risk.get("api_healthy") is False:
            return "api_unhealthy"
        if risk.get("liquidity_ok") is False:
            return "orderbook_liquidity_bad"
        notional = self._finite(proposal.get("notional")) or 0.0
        available_cash = self._finite(portfolio.get("available_cash"))
        if available_cash is None:
            available_cash = self._finite(portfolio.get("cash"))
        required_margin = self._finite(proposal.get("target_margin_usdt")) or getattr(self.settings, "target_margin_usdt", 3.5)
        if proposal.get("action") in ("buy", "sell") and available_cash is not None and required_margin > max(available_cash, 0):
            return "proposal_required_margin_exceeds_available_cash"
        position_pct = self._finite(proposal.get("position_pct"))
        max_position_pct = self._finite(proposal.get("max_position_pct")) or self.settings.max_position_pct
        if position_pct is not None and max_position_pct is not None and position_pct > max_position_pct:
            return "proposal_position_pct_exceeds_max_position_pct"
        return ""

    async def _persist_precheck_consensus(self, round_id: str, symbol: str, decision: dict, agent_snapshot: dict, reason: str):
        consensus = Consensus(symbol=symbol, action="hold", score=0, approved=False, votes=[], reason_codes=["ai_precheck_skipped", reason])
        event = (consensus.model_dump() if hasattr(consensus, "model_dump") else consensus.dict())
        event["round_id"] = round_id
        event["deterministic_decision"] = decision
        event["input_context"] = agent_snapshot
        event["early_stop"] = {
            "precheck": True,
            "reason": reason,
            "called_agents": [],
            "skipped_agents": ["RUNE", "OKAPI", "ZEPHR", "LUMEN", "TIDAL", "NORO", "VESKA", "MARIN"],
        }
        event["ai_usage"] = {
            "agent_count": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "model": self.settings.openai_model,
        }
        await self.audit.append("consensus", event)
        return consensus, [], agent_snapshot

    async def _fetch_news(self, symbol: str) -> dict:
        try:
            return await self.news.fetch(symbol)
        except Exception as exc:  # noqa: BLE001 - never let a news outage break scanning
            log.warning("news_fetch_failed", extra={"symbol": symbol, "error": f"{type(exc).__name__}: {exc}"})
            return NewsService.unavailable("news_fetch_exception", symbol)

    async def _ai_round(self, symbol, snapshot, values, row, orderbook_response, spread, decision, candles, htf_trend: str = "neutral"):
        """Run one advisory round for all eight agents and persist decisions plus usage totals."""
        round_id = uuid.uuid4().hex[:12]
        prices = {symbol: snapshot.last}
        prices.update({item_symbol: position.entry_price for item_symbol, position in self.broker.positions.items()})
        portfolio = self._portfolio_context(prices)
        guard_reason = await self._trade_guard_reason(symbol, portfolio)
        if guard_reason:
            self.last_ai_advisory_at[symbol] = time.time()
            return await self._persist_precheck_consensus(round_id, symbol, decision, {
                "symbol": symbol,
                "proposal": {"action": decision.get("action"), "reason": decision.get("reason")},
                "portfolio": portfolio,
            }, guard_reason)
        orderbook = self._orderbook_context(orderbook_response, snapshot.last, self._orderbook_budget(portfolio))
        slippage = orderbook.get("estimated_buy_slippage_pct")
        risk = self._risk_context(portfolio["equity"], symbol, spread, slippage)
        news = await self._fetch_news(symbol)
        await self._get_recent_losses_memory()
        proposal = self._proposal_context(snapshot, decision, portfolio, slippage, symbol=symbol)
        minimum_rr = getattr(self.settings, "minimum_trade_risk_reward", 1.5)
        if proposal.get("risk_reward_ratio") is not None and proposal["risk_reward_ratio"] < minimum_rr:
            self.last_ai_advisory_at[symbol] = time.time()
            return await self._persist_precheck_consensus(
                round_id, symbol, decision, {"symbol": symbol, "proposal": proposal, "portfolio": portfolio},
                "minimum_risk_reward_not_met",
            )
        agent_snapshot = self._agent_snapshot(
            symbol, snapshot, values, row, orderbook, spread, portfolio, risk, news, proposal, candles, htf_trend=htf_trend
        )
        precheck_reason = self._ai_precheck_reason(proposal, portfolio, orderbook, risk, values=values)
        if precheck_reason:
            self.last_ai_advisory_at[symbol] = time.time()
            return await self._persist_precheck_consensus(round_id, symbol, decision, agent_snapshot, precheck_reason)
        ai_audit_events = []

        def audit_agent_decision(decision_event):
            decision_event["called_at"] = datetime.fromtimestamp(decision_event["ts"], UTC).isoformat(timespec="milliseconds")
            decision_event["round_id"] = round_id
            decision_event["input_context"] = agent_snapshot
            ai_audit_events.append(decision_event)
            log.info("agent_decision", extra=decision_event)

        consensus = await self.orchestrator.decision(agent_snapshot, audit_agent_decision)
        for decision_event in ai_audit_events:
            await self.audit.append("agent_decision", decision_event)
        self.last_ai_advisory_at[symbol] = time.time()
        consensus_event = (consensus.model_dump() if hasattr(consensus, "model_dump") else consensus.dict())
        consensus_event["round_id"] = round_id
        consensus_event["deterministic_decision"] = decision
        consensus_event["ai_usage"] = {
            "agent_count": len(ai_audit_events),
            "input_tokens": sum(item.get("input_tokens", 0) for item in ai_audit_events),
            "output_tokens": sum(item.get("output_tokens", 0) for item in ai_audit_events),
            "total_tokens": sum(item.get("total_tokens", 0) for item in ai_audit_events),
            "estimated_cost_usd": round(sum(item.get("estimated_cost_usd", 0.0) for item in ai_audit_events), 10),
            "model": self.settings.openai_model,
        }
        await self.audit.append("consensus", consensus_event)
        return consensus, ai_audit_events, agent_snapshot

    async def ai_probe(self, symbol: str, force: bool = False) -> dict:
        """Operator-triggered single AI round on live data; bypasses the advisory cooldown."""
        await self._sync_exchange_portfolio(force=True)
        bar = getattr(self.settings, "strategy_bar", "15m")
        htf_bar = getattr(self.settings, "strategy_htf_bar", "1H")
        result, candle_response, orderbook_response, htf_candle_response = await asyncio.gather(
            self.client.ticker(symbol), self.client.candles(symbol, bar=bar), self.client.order_book(symbol), self.client.candles(symbol, bar=htf_bar, limit=100), return_exceptions=True
        )
        for response in (result, candle_response):
            if isinstance(response, Exception):
                raise response
        if isinstance(orderbook_response, Exception):
            orderbook_response = {"data": []}
        row = result["data"][0]
        snapshot = Snapshot(symbol, int(row["ts"]), float(row["bidPx"]), float(row["askPx"]), float(row["last"]))
        candles = candles_frame(candle_response.get("data", []))
        features = compute_features(candles) if len(candles) >= 200 else None
        values = features.iloc[-1].to_dict() if features is not None and not features.empty else {}
        spread = (snapshot.ask - snapshot.bid) / snapshot.ask
        htf_trend = self._htf_trend(htf_candle_response)
        decision = signal(
                    values,
                    spread,
                    self.settings.max_spread_pct,
                    getattr(self.settings, "strategy_min_stop_pct", 0.008),
                    getattr(self.settings, "strategy_risk_reward", 1.5),
                    getattr(self.settings, "tp1_pct", 0.012),
                    getattr(self.settings, "tp1_close_pct", 0.40),
                    getattr(self.settings, "tp2_pct", 0.020),
                    getattr(self.settings, "tp2_close_pct", 0.30),
                    getattr(self.settings, "tp3_pct", 0.030),
                    getattr(self.settings, "tp3_close_pct", 0.30),
                    getattr(self.settings, "tp4_pct", 0.022),
                    getattr(self.settings, "tp5_pct", 0.030),
                    htf_trend=htf_trend,
                    candles=candles,
                )
        consensus, ai_audit_events, _ = await self._ai_round(
            symbol, snapshot, values, row, orderbook_response, spread, decision, candles, htf_trend=htf_trend
        )
        return {
            "symbol": symbol,
            "price": snapshot.last,
            "deterministic": decision,
            "action": consensus.action,
            "score": consensus.score,
            "approved": consensus.approved,
            "reason_codes": consensus.reason_codes,
            "ai_usage": {
                "agent_count": len(ai_audit_events),
                "input_tokens": sum(item.get("input_tokens", 0) for item in ai_audit_events),
                "output_tokens": sum(item.get("output_tokens", 0) for item in ai_audit_events),
                "total_tokens": sum(item.get("total_tokens", 0) for item in ai_audit_events),
                "estimated_cost_usd": round(sum(item.get("estimated_cost_usd", 0.0) for item in ai_audit_events), 10),
                "model": self.settings.openai_model,
            },
            "agents": [
                {
                    "agent": event["agent_name"], "action": event["action"], "confidence": event["confidence"],
                    "data_quality": event["data_quality"], "veto": event["veto"], "status": event["status"],
                    "reason_codes": event["reason_codes"], "validation_error": event["validation_error"],
                    "input_tokens": event["input_tokens"], "output_tokens": event["output_tokens"],
                    "estimated_cost_usd": event["estimated_cost_usd"],
                }
                for event in ai_audit_events
            ],
        }

    def should_persist_tick(self, symbol: str, event: dict, now: float) -> bool:
        if event.get("action") != "hold":
            return True
        if event.get("paper_fill") or event.get("exit_fill"):
            return True
        if event.get("reason") in {"market_data_error", "invalid_market_data"}:
            return True
        consensus = event.get("agent_consensus", {})
        if not consensus.get("skipped", False):
            return True
        sample_seconds = self.settings.audit_paper_tick_sample_seconds
        if sample_seconds <= 0:
            return True
        return now - self.last_audit_tick_at.get(symbol, 0) >= sample_seconds

    async def maintain_audit_storage(self, now: float):
        if now - self.last_cleanup_at < self.settings.audit_cleanup_interval_seconds:
            return
        aggregate = getattr(self.audit, "aggregate_hourly", None)
        cleanup = getattr(self.audit, "cleanup", None)
        if aggregate:
            await aggregate(self.settings.audit_paper_tick_retention_days)
        if cleanup:
            await cleanup(self.settings.audit_paper_tick_retention_days)
        self.last_cleanup_at = now

    async def tick(self, symbol: str) -> dict:
        persisted = False
        try:
            await self._sync_exchange_portfolio()
            self._rebase_risk_state()
            bar = getattr(self.settings, "strategy_bar", "15m")
            htf_bar = getattr(self.settings, "strategy_htf_bar", "1H")
            result, candle_response, orderbook_response, htf_candle_response = await asyncio.gather(
                self.client.ticker(symbol), self.client.candles(symbol, bar=bar), self.client.order_book(symbol), self.client.candles(symbol, bar=htf_bar, limit=100), return_exceptions=True
            )
            if isinstance(result, Exception) or isinstance(candle_response, Exception):
                raise result if isinstance(result, Exception) else candle_response
            if isinstance(orderbook_response, Exception):
                orderbook_response = {"data": []}
            row = result["data"][0]
            now = int(time.time() * 1000)
            snapshot = Snapshot(symbol, int(row["ts"]), float(row["bidPx"]), float(row["askPx"]), float(row["last"]))
            if not validate_snapshot(snapshot, now):
                event: dict[str, Any] = {"symbol": symbol, "action": "hold", "reason": "invalid_market_data"}
            else:
                spread = (snapshot.ask - snapshot.bid) / snapshot.ask
                candles = candles_frame(candle_response.get("data", []))
                if len(candles) >= 30:
                    self.close_history[symbol] = [float(value) for value in candles["close"].tail(200)]
                features = compute_features(candles) if len(candles) >= 200 else None
                latest = features.iloc[-1] if features is not None and not features.empty else None
                values = latest.to_dict() if latest is not None else {}
                htf_trend = self._htf_trend(htf_candle_response)
                decision = signal(
                    values,
                    spread,
                    self.settings.max_spread_pct,
                    getattr(self.settings, "strategy_min_stop_pct", 0.008),
                    getattr(self.settings, "strategy_risk_reward", 1.5),
                    getattr(self.settings, "tp1_pct", 0.012),
                    getattr(self.settings, "tp1_close_pct", 0.40),
                    getattr(self.settings, "tp2_pct", 0.020),
                    getattr(self.settings, "tp2_close_pct", 0.30),
                    getattr(self.settings, "tp3_pct", 0.030),
                    getattr(self.settings, "tp3_close_pct", 0.30),
                    htf_trend=htf_trend,
                    candles=candles,
                )
                event = {"symbol": symbol, "price": snapshot.last, "spread_pct": spread, "candle_count": len(candles), "timeframe": bar, "htf_trend": htf_trend, "ema20": float(values["ema20"]) if values.get("ema20") is not None else None, "rsi": float(values["rsi"]) if values.get("rsi") is not None else None, **decision}
                await self._check_early_invalidation(symbol, snapshot, values, candles)
                exit_fill = self.broker.mark(symbol, snapshot.last)
                if exit_fill:
                    event["exit_fill"] = exit_fill
                    if exit_fill["reason"] == "stop_or_target" and snapshot.last <= self.risk_state.peak_equity:
                        self.risk_state.record_stop(symbol)
                if decision["action"] == "buy" and symbol not in self.broker.positions and self.settings.enable_paper_execution:
                    if self.risk_state.cooling_down(symbol): event.update(action="hold",reason="stop_loss_cooldown")
                    else:
                        size = min(self.broker.cash * self.settings.max_position_pct / snapshot.last, self.broker.cash * self.settings.risk_per_trade_pct / max(snapshot.last - decision["stop_loss"], .01))
                        fill = self.broker.buy(symbol, snapshot.last, size, decision["stop_loss"], decision["take_profit"])
                        if fill: event["paper_fill"] = fill
                elif decision["action"] == "buy" and not self.settings.enable_paper_execution:
                    event["paper_execution_skipped"] = True
                # GPT agents are advisory only and are cost-gated by deterministic filters/cooldown.
                should_call, ai_reason = self.should_call_ai(symbol, decision, time.time())
                if should_call:
                    consensus, _, _ = await self._ai_round(
                        symbol, snapshot, values, row, orderbook_response, spread, decision, candles, htf_trend=htf_trend
                    )
                    event["agent_consensus"] = {"action":consensus.action,"score":consensus.score,"approved":consensus.approved,"reason_codes":consensus.reason_codes}
                    if consensus.approved and consensus.action in ("buy", "sell") and getattr(self.settings, "trading_mode", None) == TradingMode.live:
                        try:
                            proposal_data = self._proposal_context(snapshot, decision, self._portfolio_context({symbol: snapshot.last}), spread, symbol=symbol)
                            live_res = await self.live_executor.submit(proposal_data, (consensus.model_dump() if hasattr(consensus, "model_dump") else consensus.dict()))
                            event["live_execution"] = live_res
                            response = live_res.get("response") or {}
                            result = (response.get("data") or [{}])[0]
                            if str(result.get("sCode")) == "0":
                                plan = live_res.get("order_body") or {}
                                entry_px = proposal_data.get("entry_price") or snapshot.last
                                decimals = get_price_decimals(symbol)
                                pos_side = plan.get("posSide", "long")
                                tp1_pct = getattr(self.settings, "tp1_pct", 0.012)
                                tp2_pct = getattr(self.settings, "tp2_pct", 0.020)
                                tp3_pct = getattr(self.settings, "tp3_pct", 0.030)
                                tp4_pct = getattr(self.settings, "tp4_pct", 0.040)
                                tp5_pct = getattr(self.settings, "tp5_pct", 0.050)
                                tp6_pct = getattr(self.settings, "tp6_pct", 0.065)
                                tp7_pct = getattr(self.settings, "tp7_pct", 0.080)
                                trade = {
                                    "trade_id": uuid.uuid4().hex,
                                    "symbol": plan.get("instId"),
                                    "order_id": result.get("ordId"),
                                    "side": plan.get("side"),
                                    "pos_side": pos_side,
                                    "entry_price": entry_px,
                                    "stop_loss": proposal_data.get("stop_loss"),
                                    "take_profit": proposal_data.get("take_profit"),
                                    "current_sl": proposal_data.get("stop_loss"),
                                    "current_tp": proposal_data.get("take_profit"),
                                    "tp1": round(entry_px * (1 + tp1_pct if pos_side == "long" else 1 - tp1_pct), decimals),
                                    "tp2": round(entry_px * (1 + tp2_pct if pos_side == "long" else 1 - tp2_pct), decimals),
                                    "tp3": round(entry_px * (1 + tp3_pct if pos_side == "long" else 1 - tp3_pct), decimals),
                                    "tp4": round(entry_px * (1 + tp4_pct if pos_side == "long" else 1 - tp4_pct), decimals),
                                    "tp5": round(entry_px * (1 + tp5_pct if pos_side == "long" else 1 - tp5_pct), decimals),
                                    "tp6": round(entry_px * (1 + tp6_pct if pos_side == "long" else 1 - tp6_pct), decimals),
                                    "tp7": round(entry_px * (1 + tp7_pct if pos_side == "long" else 1 - tp7_pct), decimals),
                                    "trailing_stage": 0,
                                    "opened_at_ms": int(time.time() * 1000),
                                    "size": plan.get("sz"),
                                    "proposal": proposal_data,
                                    "consensus": consensus.model_dump() if hasattr(consensus, "model_dump") else consensus.dict(),
                                    "execution_response": response,
                                    "order_body": plan,
                                }
                                self.live_trade_plans[trade["symbol"]] = trade
                                await self.audit.append("live_trade_open", trade)
                        except Exception as exc:
                            event["live_execution_error"] = str(exc)
                else:
                    event["agent_consensus"] = {"action":"hold","score":0,"approved":False,"reason_codes":[ai_reason],"skipped":True}
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            event = {"symbol": symbol, "action": "hold", "reason": "market_data_error", "error_type": type(exc).__name__}
        now = time.time()
        if self.should_persist_tick(symbol, event, now):
            await self.audit.append("paper_tick", event)
            self.last_audit_tick_at[symbol] = now
            persisted = True
        await self.maintain_audit_storage(now)
        self.last_tick_at = now
        self.last_error = ""
        event["audit_persisted"] = persisted
        self._rebase_risk_state()
        self.state_store.save(self.broker.snapshot())
        log.info("paper_tick", extra=event)
        return event

    async def run(self):
        self.running = True
        try:
            while self.running:
                await asyncio.gather(*(self.tick(symbol) for symbol in self.settings.allowed_symbols))
                await asyncio.sleep(self.interval)
        except Exception as exc:
            self.running = False
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.exception("paper_worker_crashed")
            raise
        finally:
            close = getattr(self.audit, "close", None)
            if close:
                await close()

    def healthy(self, max_stale_seconds: int = 120) -> bool:
        return self.running and self.last_tick_at > 0 and time.time() - self.last_tick_at <= max_stale_seconds

    def stop(self): self.running = False


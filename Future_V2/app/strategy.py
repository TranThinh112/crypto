"""Deterministic paper-only signal. It is intentionally conservative."""


def signal(
    latest,
    spread_pct: float,
    max_spread_pct: float,
    min_stop_pct: float = 0.010,
    risk_reward: float = 1.5,
    tp1_pct: float = 0.012,
    tp1_close_pct: float = 0.40,
    tp2_pct: float = 0.020,
    tp2_close_pct: float = 0.30,
    tp3_pct: float = 0.030,
    tp3_close_pct: float = 0.30,
    tp4_pct: float = 0.040,
    tp5_pct: float = 0.050,
    htf_trend: str | None = None,
    candles=None,
) -> dict:
    required = ("ema20", "ema50", "rsi", "macd", "macd_signal", "atr", "close")
    if any(key not in latest or latest[key] is None for key in required):
        return {"action": "hold", "reason": "missing_features"}
    if spread_pct > max_spread_pct:
        return {"action": "hold", "reason": "spread_limit"}
    close = float(latest["close"])
    ema20 = float(latest["ema20"])
    ema50 = float(latest["ema50"])
    rsi = float(latest["rsi"])
    macd = float(latest["macd"])
    macd_signal = float(latest["macd_signal"])
    atr = float(latest["atr"])
    volume_z = float(latest.get("volume_z", 0.0) or 0.0)
    # Base stop distance fallback (e.g. 1.5 * atr, minimum min_stop_pct)
    base_stop_distance = max(1.5 * atr, close * min_stop_pct)

    # When candles are provided for dynamic swing SL, cap maximum SL at min(2.0 * atr, close * 0.010) to prevent oversized losses
    max_stop_distance = max(close * min_stop_pct, close * 0.010)

    if candles is not None and len(candles) >= 5:
        tail5 = candles.tail(5)
        recent_high = float(tail5["high"].astype(float).max())
        recent_low = float(tail5["low"].astype(float).min())

        # For SHORT: place SL just above the swing high + 0.2% buffer, bounded by max_stop_distance
        short_sl_raw = recent_high * 1.002
        short_stop_dist = max(short_sl_raw - close, close * min_stop_pct)
        short_stop_dist = min(short_stop_dist, max_stop_distance)

        # For BUY: place SL just below the swing low - 0.2% buffer, bounded by max_stop_distance
        buy_sl_raw = recent_low * 0.998
        buy_stop_dist = max(close - buy_sl_raw, close * min_stop_pct)
        buy_stop_dist = min(buy_stop_dist, max_stop_distance)
    else:
        short_stop_dist = base_stop_distance
        buy_stop_dist = base_stop_distance
    ladder = {
        "tp1_pct": tp1_pct,
        "tp1_close_pct": tp1_close_pct,
        "tp2_pct": tp2_pct,
        "tp2_close_pct": tp2_close_pct,
        "tp3_pct": tp3_pct,
        "tp3_close_pct": tp3_close_pct,
        "tp4_pct": tp4_pct,
        "tp5_pct": tp5_pct,
    }

    # Guard: Detect recent strong bottom bounce or near-support low to avoid shorting into bottom
    if candles is not None and len(candles) >= 5:
        tail16 = candles.tail(16)
        lowest_support = float(tail16["low"].astype(float).min())
        dist_from_support = (close - lowest_support) / close if close > 0 else 0.0

        tail8 = candles.tail(8)
        lowest_tail = float(tail8["low"].astype(float).min())
        bounce_pct = (close - lowest_tail) / lowest_tail if lowest_tail > 0 else 0.0
        last_c = candles.iloc[-1]
        c_open, c_high, c_low, c_close = float(last_c["open"]), float(last_c["high"]), float(last_c["low"]), float(last_c["close"])
        c_range = max(c_high - c_low, 1e-6)
        lower_shadow = min(c_open, c_close) - c_low
        has_strong_hammer = (lower_shadow / c_range) >= 0.35 and c_close > c_open
        # Block short if bounced >= 0.5%, has strong hammer, or price is within 0.3% of 16-candle support low
        is_near_support = dist_from_support <= 0.003
        if bounce_pct >= 0.005 or has_strong_hammer or is_near_support:
            recent_bounce_risk = True
        else:
            recent_bounce_risk = False
    else:
        recent_bounce_risk = False

    # Require a clean trend and confirmation candle before sending a signal onward.
    if candles is None or len(candles) < 25:
        return {"action": "hold", "reason": "scan_insufficient_candles"}
    close_series = candles["close"].astype(float)
    ema20_series = close_series.ewm(span=20, adjust=False).mean()
    ema20_prev = float(ema20_series.iloc[-4])
    ema20_slope_pct = (ema20 - ema20_prev) / ema20_prev if ema20_prev else 0.0
    slope_floor = 0.00015
    latest_candle = candles.iloc[-1]
    candle_open = float(latest_candle["open"])
    candle_high = float(latest_candle["high"])
    candle_low = float(latest_candle["low"])
    candle_close = float(latest_candle["close"])
    candle_range = max(candle_high - candle_low, close * 1e-6)
    candle_body_ratio = abs(candle_close - candle_open) / candle_range
    candle_atr_ratio = candle_range / max(atr, close * 1e-6)
    previous_candle = candles.iloc[-2]
    prev_open = float(previous_candle["open"])
    prev_close = float(previous_candle["close"])
    lower_shadow = min(candle_open, candle_close) - candle_low
    upper_shadow = candle_high - max(candle_open, candle_close)
    bullish_engulfing = prev_close < prev_open and candle_close > candle_open and candle_open <= prev_close and candle_close >= prev_open
    bearish_engulfing = prev_close > prev_open and candle_close < candle_open and candle_open >= prev_close and candle_close <= prev_open
    hammer = candle_close > candle_open and lower_shadow >= candle_range * 0.45 and upper_shadow <= candle_range * 0.25
    shooting_star = candle_close < candle_open and upper_shadow >= candle_range * 0.45 and lower_shadow <= candle_range * 0.25
    doji = candle_body_ratio < 0.18
    candle_pattern = "bullish_engulfing" if bullish_engulfing else "bearish_engulfing" if bearish_engulfing else "hammer" if hammer else "shooting_star" if shooting_star else "doji" if doji else "none"
    if candle_body_ratio < 0.25:
        return {"action": "hold", "reason": "scan_weak_confirmation_candle"}
    if candle_atr_ratio > 2.2:
        return {"action": "hold", "reason": "scan_volatility_spike"}
    if abs(volume_z) > 3.5:
        return {"action": "hold", "reason": "scan_abnormal_volume"}

    # Guard: Detect recent top rejection to avoid buying into top-drop
    if candles is not None and len(candles) >= 5:
        tail8 = candles.tail(8)
        highest_tail = float(tail8["high"].astype(float).max())
        drop_pct = (highest_tail - close) / highest_tail if highest_tail > 0 else 0.0
        last_c = candles.iloc[-1]
        c_open, c_high, c_low, c_close = float(last_c["open"]), float(last_c["high"]), float(last_c["low"]), float(last_c["close"])
        c_range = max(c_high - c_low, 1e-6)
        upper_shadow = c_high - max(c_open, c_close)
        has_shooting_star = (upper_shadow / c_range) >= 0.40 and c_close < c_open
        if drop_pct >= 0.006 or has_shooting_star:
            recent_drop_risk = True
        else:
            recent_drop_risk = False
    else:
        recent_drop_risk = False

    # Guard: Over-extension filter (prevent chasing when price is too far from EMA20)
    ema20_dist_pct = abs(close - ema20) / ema20 if ema20 > 0 else 0.0
    # Strict 1.5% distance limit from EMA20 to prevent buying the top or selling the bottom
    over_extended_buy = ema20_dist_pct > 0.015
    over_extended_short = ema20_dist_pct > 0.015

    # Guard: Bollinger Bands extreme filter
    bb_upper = float(latest.get("bb_upper", 0.0) or 0.0)
    bb_lower = float(latest.get("bb_lower", 0.0) or 0.0)
    bb_overbought = bb_upper > bb_lower and close >= bb_upper
    bb_oversold = bb_upper > bb_lower and close <= bb_lower

    # BUY condition: Support established trend (close > ema20 > ema50) OR fresh breakout (close > ema20 and macd > macd_signal)
    is_buy_trend = (close > ema20 > ema50) or (close > ema20 and ema20 >= ema50 * 0.995 and macd > macd_signal and macd > 0)
    resistance = float(candles.tail(20)["high"].astype(float).max())
    support = float(candles.tail(20)["low"].astype(float).min())
    near_resistance = resistance > close and (resistance - close) / close < 0.003
    near_support = support < close and (close - support) / close < 0.003
    buy_confirmed = candle_close > candle_open and ema20_slope_pct >= slope_floor and candle_pattern in ("bullish_engulfing", "hammer")
    short_confirmed = candle_close < candle_open and ema20_slope_pct <= -slope_floor and candle_pattern in ("bearish_engulfing", "shooting_star")

    if is_buy_trend and 45 <= rsi <= 64 and macd > macd_signal and buy_confirmed:
        if htf_trend == "bearish":
            return {"action": "hold", "reason": "htf_trend_conflict_bearish", "htf_trend": "bearish"}
        if over_extended_buy:
            return {"action": "hold", "reason": "over_extended_above_ema20", "htf_trend": htf_trend or "aligned"}
        if bb_overbought:
            return {"action": "hold", "reason": "bollinger_upper_overbought", "htf_trend": htf_trend or "aligned"}
        if recent_drop_risk:
            return {"action": "hold", "reason": "recent_top_rejection_pullback", "htf_trend": htf_trend or "aligned"}
        if near_resistance:
            return {"action": "hold", "reason": "scan_too_close_to_resistance", "htf_trend": htf_trend or "aligned"}
        return {
            "action": "buy",
            "reason": "trend_momentum",
            "stop_loss": float(close - buy_stop_dist),
            "take_profit": float(close + max(buy_stop_dist * risk_reward, close * tp1_pct)),
            "take_profit_ladder": {
                "tp1": float(close * (1 + tp1_pct)),
                "tp2": float(close * (1 + tp2_pct)),
                "tp3": float(close * (1 + tp3_pct)),
                "tp4": float(close * (1 + tp4_pct)),
                "tp5": float(close * (1 + tp5_pct)),
                **ladder,
            },
            "htf_trend": htf_trend or "aligned",
            "candle_pattern": candle_pattern,
        }

    # SHORT condition: Requires clear downward trend with momentum, rejecting near-support/exhaustion
    if close < ema20 < ema50 and 40 <= rsi <= 50 and macd < macd_signal and short_confirmed:
        if htf_trend == "bullish":
            return {"action": "hold", "reason": "htf_trend_conflict_bullish", "htf_trend": "bullish"}
        if over_extended_short:
            return {"action": "hold", "reason": "over_extended_below_ema20", "htf_trend": htf_trend or "aligned"}
        if bb_oversold:
            return {"action": "hold", "reason": "bollinger_lower_oversold", "htf_trend": htf_trend or "aligned"}
        if recent_bounce_risk:
            return {"action": "hold", "reason": "recent_bottom_bounce_rebound", "htf_trend": htf_trend or "aligned"}
        if near_support:
            return {"action": "hold", "reason": "scan_too_close_to_support", "htf_trend": htf_trend or "aligned"}
        return {
            "action": "sell",
            "reason": "trend_momentum_short",
            "stop_loss": float(close + short_stop_dist),
            "take_profit": float(close - max(short_stop_dist * risk_reward, close * tp1_pct)),
            "take_profit_ladder": {
                "tp1": float(close * (1 - tp1_pct)),
                "tp2": float(close * (1 - tp2_pct)),
                "tp3": float(close * (1 - tp3_pct)),
                "tp4": float(close * (1 - tp4_pct)),
                "tp5": float(close * (1 - tp5_pct)),
                **ladder,
            },
            "htf_trend": htf_trend or "aligned",
            "candle_pattern": candle_pattern,
        }
    return {"action": "hold", "reason": "no_conservative_setup"}

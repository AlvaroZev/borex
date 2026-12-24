"""Factory for the 55 campaign strategies."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

import pandas as pd

from borex.research.campaign55.contracts import CampaignSignal, config_hash
from borex.research.campaign55.inventory import by_id
from borex.research.campaign55.strategies import indicators as ind

IMPLEMENTATION_VERSION = "0.1.0"


@dataclass
class StrategyResult:
    signals: list[CampaignSignal] = field(default_factory=list)
    diagnostics: dict[str, Any] = field(default_factory=dict)


class CampaignStrategy:
    strategy_id: str
    strategy_version: str = IMPLEMENTATION_VERSION

    def __init__(self, strategy_id: str, config: Optional[Mapping[str, Any]] = None):
        meta = by_id(strategy_id)
        self.strategy_id = strategy_id
        self.meta = meta
        self.config = dict(meta.get("baseline") or {})
        if config:
            self.config.update(dict(config))
        self.cfg_hash = config_hash(self.config)
        self.readiness = meta["readiness"]

    def validate_config(self, config: Mapping[str, Any]) -> None:
        return None

    def warmup_bars(self) -> int:
        c = self.config
        vals = [int(c.get(k, 0) or 0) for k in (
            "slow", "fast", "lookback", "lookback_bars", "entry_n", "ema", "adx_period",
            "period", "rsi", "box_bars", "atr_long", "n", "range_n", "swing", "donchian",
        )]
        vals.append(120)
        return max(vals) + 5

    def generate(self, symbol: str, timeframe: str, bars: pd.DataFrame,
                 data_provenance: Mapping[str, Any]) -> StrategyResult:
        if self.readiness == "BLOCKED_DATA_REQUIREMENT":
            return StrategyResult(diagnostics={
                "blocked": True,
                "missing": self.meta.get("missing"),
                "readiness": self.readiness,
            })
        if self.readiness == "BLOCKED_IMPLEMENTATION":
            return StrategyResult(diagnostics={"blocked": True, "readiness": self.readiness})
        # Overlapping hypotheses still generate baseline signals but are flagged
        return self._generate_ohlc(symbol, timeframe, bars, data_provenance)

    def _generate_ohlc(self, symbol: str, timeframe: str, bars: pd.DataFrame,
                       data_provenance: Mapping[str, Any]) -> StrategyResult:
        if bars.empty:
            return StrategyResult(diagnostics={"empty": True})
        df = bars.sort_values("timestamp").reset_index(drop=True)
        closes = df["close"].astype(float).tolist()
        highs = df["high"].astype(float).tolist()
        lows = df["low"].astype(float).tolist()
        opens = df["open"].astype(float).tolist()
        ts = [pd.Timestamp(t) for t in df["timestamp"]]
        for i, t in enumerate(ts):
            if t.tzinfo is None:
                ts[i] = t.tz_localize("UTC")
            else:
                ts[i] = t.tz_convert("UTC")

        signals: list[CampaignSignal] = []
        cooldown = int(self.config.get("cooldown", 12))
        last_i = -10**9
        warm = self.warmup_bars()

        for i in range(warm, len(df)):
            if i - last_i < cooldown:
                continue
            sig = self._signal_at(i, symbol, timeframe, opens, highs, lows, closes, ts, data_provenance)
            if sig is None:
                continue
            signals.append(sig)
            last_i = i

        return StrategyResult(
            signals=signals,
            diagnostics={
                "n_bars": len(df),
                "n_signals": len(signals),
                "warmup": warm,
                "readiness": self.readiness,
                "limitation": self.meta.get("limitation"),
                "overlaps": self.meta.get("overlaps"),
            },
        )

    def _emit(
        self, *, i: int, symbol: str, timeframe: str, direction: str, entry: float,
        sl: float, tp: float, reason: str, ts: list, data_provenance: Mapping[str, Any],
        entry_type: str = "close_reference",
    ) -> CampaignSignal:
        t = ts[i]
        # H1 bar open timestamp: available at open+1h (closed bar)
        if timeframe in ("1h", "H1", "60m"):
            avail = t + pd.Timedelta(hours=1)
        else:
            avail = t + pd.Timedelta(minutes=1)
        sid = f"{self.strategy_id}:{symbol}:{int(t.timestamp())}:{i}:{direction}"
        return CampaignSignal(
            strategy_id=self.strategy_id,
            strategy_version=self.strategy_version,
            config_hash=self.cfg_hash,
            symbol=symbol,
            timeframe=timeframe,
            signal_id=sid,
            signal_time=t.strftime("%Y-%m-%dT%H:%M:%SZ"),
            available_at=avail.strftime("%Y-%m-%dT%H:%M:%SZ"),
            direction=direction,
            entry_type=entry_type,
            entry_price=float(entry),
            stop_loss=float(sl),
            take_profit=float(tp),
            expiry_time=None,
            invalidation_condition="opposite_signal_or_sl_tp",
            position_size=None,
            sizing_metadata={"lot_external": 0.10},
            signal_reason=reason,
            source_bar_ids=(f"{symbol}:{timeframe}:{t.strftime('%Y-%m-%dT%H:%M:%SZ')}",),
            data_provenance=dict(data_provenance),
            metadata={"bar_index": i, "readiness": self.readiness},
        )

    def _atr_brackets(self, i: int, direction: str, entry: float, highs, lows, closes) -> tuple[float, float] | None:
        period = int(self.config.get("atr_period", 14))
        a = ind.atr(highs, lows, closes, period, i)
        if a is None or a <= 0 or not math.isfinite(a):
            return None
        sl_m = float(self.config.get("atr_sl", 2.0))
        rr = float(self.config.get("rr", 2.0))
        if direction == "buy":
            sl = entry - sl_m * a
            tp = entry + sl_m * a * rr
        else:
            sl = entry + sl_m * a
            tp = entry - sl_m * a * rr
        return sl, tp

    def _signal_at(self, i, symbol, timeframe, opens, highs, lows, closes, ts, prov):
        sid = self.strategy_id
        c = self.config
        entry = closes[i]

        def brackets(direction: str):
            return self._atr_brackets(i, direction, entry, highs, lows, closes)

        # --- Trend / momentum / MR / PA / session / hybrid implementations ---
        if sid == "c55_dual_ma_crossover":
            f = ind.sma(closes, int(c["fast"]), i)
            s = ind.sma(closes, int(c["slow"]), i)
            pf = ind.sma(closes, int(c["fast"]), i - 1)
            ps = ind.sma(closes, int(c["slow"]), i - 1)
            if None in (f, s, pf, ps):
                return None
            if pf <= ps and f > s:
                b = brackets("buy")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                    entry=entry, sl=b[0], tp=b[1], reason="ma_cross_up", ts=ts, data_provenance=prov)
            if pf >= ps and f < s:
                b = brackets("sell")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                    entry=entry, sl=b[0], tp=b[1], reason="ma_cross_down", ts=ts, data_provenance=prov)
            return None

        if sid == "c55_ts_momentum":
            lb = int(c["lookback_bars"])
            if i < lb:
                return None
            ret = closes[i] / closes[i - lb] - 1.0
            direction = "buy" if ret > 0 else "sell"
            b = brackets(direction)
            return None if b is None else self._emit(
                i=i, symbol=symbol, timeframe=timeframe, direction=direction, entry=entry,
                sl=b[0], tp=b[1], reason=f"ts_mom_{ret:.5f}", ts=ts, data_provenance=prov,
            )

        if sid == "c55_turtle_donchian":
            dh = ind.donchian_high(highs, int(c["entry_n"]), i)
            dl = ind.donchian_low(lows, int(c["entry_n"]), i)
            if dh is None or dl is None:
                return None
            if closes[i] > dh:
                b = brackets("buy")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                    entry=entry, sl=b[0], tp=b[1], reason="donchian_break_up", ts=ts, data_provenance=prov)
            if closes[i] < dl:
                b = brackets("sell")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                    entry=entry, sl=b[0], tp=b[1], reason="donchian_break_down", ts=ts, data_provenance=prov)
            return None

        if sid in ("c55_keltner_expansion", "c55_keltner_reversion"):
            emas = ind.ema_series(closes, int(c.get("ema", 20)))
            e = emas[i]
            a = ind.atr(highs, lows, closes, 14, i)
            if e is None or a is None:
                return None
            mult = float(c.get("atr_mult", 1.5))
            upper, lower = e + mult * a, e - mult * a
            if sid.endswith("expansion"):
                if closes[i] > upper and closes[i - 1] <= (emas[i - 1] or e) + mult * a:
                    b = brackets("buy")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                        entry=entry, sl=b[0], tp=b[1], reason="keltner_expand_up", ts=ts, data_provenance=prov)
                if closes[i] < lower and closes[i - 1] >= (emas[i - 1] or e) - mult * a:
                    b = brackets("sell")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                        entry=entry, sl=b[0], tp=b[1], reason="keltner_expand_down", ts=ts, data_provenance=prov)
            else:
                if closes[i] < lower:
                    b = brackets("buy")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                        entry=entry, sl=b[0], tp=b[1], reason="keltner_revert_up", ts=ts, data_provenance=prov)
                if closes[i] > upper:
                    b = brackets("sell")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                        entry=entry, sl=b[0], tp=b[1], reason="keltner_revert_down", ts=ts, data_provenance=prov)
            return None

        if sid == "c55_adx_directional":
            # Simplified +DI/-DI proxy via close vs prior range
            a = ind.atr(highs, lows, closes, int(c["adx_period"]), i)
            if a is None or a <= 0:
                return None
            up = max(closes[i] - closes[i - 1], 0.0)
            dn = max(closes[i - 1] - closes[i], 0.0)
            # crude ADX proxy: |up-dn|/(up+dn)
            if up + dn <= 0:
                return None
            adx_proxy = 100.0 * abs(up - dn) / (up + dn)
            if adx_proxy < float(c["adx_min"]):
                return None
            direction = "buy" if up > dn else "sell"
            b = brackets(direction)
            return None if b is None else self._emit(
                i=i, symbol=symbol, timeframe=timeframe, direction=direction, entry=entry,
                sl=b[0], tp=b[1], reason=f"adx_proxy_{adx_proxy:.1f}", ts=ts, data_provenance=prov,
            )

        if sid in ("c55_vol_norm_trend", "c55_zscore_reversion"):
            m = ind.sma(closes, int(c.get("lookback", 48)), i)
            sd = ind.stdev(closes, int(c.get("lookback", 48)), i)
            if m is None or sd is None or sd <= 0:
                return None
            z = (closes[i] - m) / sd
            if sid.endswith("trend"):
                if z >= float(c.get("z_entry", 1.0)):
                    b = brackets("buy")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                        entry=entry, sl=b[0], tp=b[1], reason=f"vol_trend_z_{z:.2f}", ts=ts, data_provenance=prov)
                if z <= -float(c.get("z_entry", 1.0)):
                    b = brackets("sell")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                        entry=entry, sl=b[0], tp=b[1], reason=f"vol_trend_z_{z:.2f}", ts=ts, data_provenance=prov)
            else:
                thr = float(c.get("z", 2.0))
                if z <= -thr:
                    b = brackets("buy")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                        entry=entry, sl=b[0], tp=b[1], reason=f"z_revert_{z:.2f}", ts=ts, data_provenance=prov)
                if z >= thr:
                    b = brackets("sell")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                        entry=entry, sl=b[0], tp=b[1], reason=f"z_revert_{z:.2f}", ts=ts, data_provenance=prov)
            return None

        if sid in ("c55_rsi2_reversion", "c55_rsi_trend_cont", "c55_exhaustion_reversal"):
            period = int(c.get("rsi", 14 if "rsi2" not in sid else 2))
            r = ind.rsi(closes, period, i)
            if r is None:
                return None
            if sid == "c55_rsi2_reversion":
                if r <= float(c["oversold"]):
                    b = brackets("buy")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                        entry=entry, sl=b[0], tp=b[1], reason=f"rsi2_{r:.1f}", ts=ts, data_provenance=prov)
                if r >= float(c["overbought"]):
                    b = brackets("sell")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                        entry=entry, sl=b[0], tp=b[1], reason=f"rsi2_{r:.1f}", ts=ts, data_provenance=prov)
            elif sid == "c55_exhaustion_reversal":
                if r >= float(c.get("ext", 80)):
                    b = brackets("sell")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                        entry=entry, sl=b[0], tp=b[1], reason=f"exh_{r:.1f}", ts=ts, data_provenance=prov)
                if r <= 100 - float(c.get("ext", 80)):
                    b = brackets("buy")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                        entry=entry, sl=b[0], tp=b[1], reason=f"exh_{r:.1f}", ts=ts, data_provenance=prov)
            else:
                emas = ind.ema_series(closes, int(c.get("trend_ema", 50)))
                e = emas[i]
                if e is None:
                    return None
                if closes[i] > e and r >= float(c.get("rsi_long", 55)):
                    b = brackets("buy")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                        entry=entry, sl=b[0], tp=b[1], reason=f"rsi_trend_{r:.1f}", ts=ts, data_provenance=prov)
                if closes[i] < e and r <= float(c.get("rsi_short", 45)):
                    b = brackets("sell")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                        entry=entry, sl=b[0], tp=b[1], reason=f"rsi_trend_{r:.1f}", ts=ts, data_provenance=prov)
            return None

        if sid in ("c55_bb_reversion", "c55_bb_pctb_reversal"):
            period = int(c.get("period", 20))
            m = ind.sma(closes, period, i)
            sd = ind.stdev(closes, period, i)
            if m is None or sd is None:
                return None
            upper, lower = m + float(c.get("std", 2)) * sd, m - float(c.get("std", 2)) * sd
            if closes[i] <= lower:
                b = brackets("buy")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                    entry=entry, sl=b[0], tp=b[1], reason="bb_lower", ts=ts, data_provenance=prov)
            if closes[i] >= upper:
                b = brackets("sell")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                    entry=entry, sl=b[0], tp=b[1], reason="bb_upper", ts=ts, data_provenance=prov)
            return None

        if sid == "c55_macd_expansion":
            ef = ind.ema_series(closes, int(c["fast"]))
            es = ind.ema_series(closes, int(c["slow"]))
            if ef[i] is None or es[i] is None or ef[i - 1] is None or es[i - 1] is None:
                return None
            macd = ef[i] - es[i]
            macd_p = ef[i - 1] - es[i - 1]
            if macd_p <= 0 < macd:
                b = brackets("buy")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                    entry=entry, sl=b[0], tp=b[1], reason="macd_cross_up", ts=ts, data_provenance=prov)
            if macd_p >= 0 > macd:
                b = brackets("sell")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                    entry=entry, sl=b[0], tp=b[1], reason="macd_cross_down", ts=ts, data_provenance=prov)
            return None

        if sid == "c55_inside_bar":
            if highs[i - 1] >= highs[i - 2] or lows[i - 1] <= lows[i - 2]:
                # bar i-1 inside bar i-2
                if not (highs[i - 1] <= highs[i - 2] and lows[i - 1] >= lows[i - 2]):
                    return None
            else:
                return None
            if closes[i] > highs[i - 1]:
                b = brackets("buy")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                    entry=entry, sl=b[0], tp=b[1], reason="inside_break_up", ts=ts, data_provenance=prov)
            if closes[i] < lows[i - 1]:
                b = brackets("sell")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                    entry=entry, sl=b[0], tp=b[1], reason="inside_break_down", ts=ts, data_provenance=prov)
            return None

        if sid == "c55_outside_bar":
            if not (highs[i] > highs[i - 1] and lows[i] < lows[i - 1]):
                return None
            direction = "buy" if closes[i] > opens[i] else "sell"
            b = brackets(direction)
            return None if b is None else self._emit(
                i=i, symbol=symbol, timeframe=timeframe, direction=direction, entry=entry,
                sl=b[0], tp=b[1], reason="outside_cont", ts=ts, data_provenance=prov,
            )

        if sid == "c55_engulfing_reversal":
            bull = closes[i] > opens[i] and closes[i - 1] < opens[i - 1] and closes[i] >= opens[i - 1] and opens[i] <= closes[i - 1]
            bear = closes[i] < opens[i] and closes[i - 1] > opens[i - 1] and closes[i] <= opens[i - 1] and opens[i] >= closes[i - 1]
            if bull:
                b = brackets("buy")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                    entry=entry, sl=b[0], tp=b[1], reason="bull_engulf", ts=ts, data_provenance=prov)
            if bear:
                b = brackets("sell")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                    entry=entry, sl=b[0], tp=b[1], reason="bear_engulf", ts=ts, data_provenance=prov)
            return None

        if sid in ("c55_london_orb", "c55_asia_orb", "c55_ny_orb", "c55_london_fix_mom", "c55_dow_seasonality"):
            hour = ts[i].hour
            dow = ts[i].dayofweek
            if sid == "c55_london_orb" and hour == 8 and closes[i] > opens[i]:
                b = brackets("buy")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                    entry=entry, sl=b[0], tp=b[1], reason="london_orb_proxy", ts=ts, data_provenance=prov)
            if sid == "c55_asia_orb" and hour == 1 and closes[i] > opens[i]:
                b = brackets("buy")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                    entry=entry, sl=b[0], tp=b[1], reason="asia_orb_proxy", ts=ts, data_provenance=prov)
            if sid == "c55_ny_orb" and hour == 13 and closes[i] < opens[i]:
                b = brackets("sell")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                    entry=entry, sl=b[0], tp=b[1], reason="ny_orb_proxy", ts=ts, data_provenance=prov)
            if sid == "c55_london_fix_mom" and hour == 16:
                direction = "buy" if closes[i] > closes[i - 1] else "sell"
                b = brackets(direction)
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction=direction,
                    entry=entry, sl=b[0], tp=b[1], reason="london_fix_proxy", ts=ts, data_provenance=prov)
            if sid == "c55_dow_seasonality" and hour == 0 and dow == 0:  # Monday open hour proxy
                b = brackets("buy")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                    entry=entry, sl=b[0], tp=b[1], reason="dow_mon_proxy", ts=ts, data_provenance=prov)
            return None

        if sid == "c55_fvg_ce_retest":
            # bullish FVG: low[i] > high[i-2]
            if i < 3:
                return None
            if lows[i - 1] > highs[i - 3]:
                mid = (highs[i - 3] + lows[i - 1]) / 2.0
                if lows[i] <= mid <= highs[i] and closes[i] > mid:
                    b = brackets("buy")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                        entry=entry, sl=b[0], tp=b[1], reason="fvg_ce_bull", ts=ts, data_provenance=prov,
                        entry_type="close_reference")
            if highs[i - 1] < lows[i - 3]:
                mid = (lows[i - 3] + highs[i - 1]) / 2.0
                if lows[i] <= mid <= highs[i] and closes[i] < mid:
                    b = brackets("sell")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                        entry=entry, sl=b[0], tp=b[1], reason="fvg_ce_bear", ts=ts, data_provenance=prov)
            return None

        if sid == "c55_session_vwap_fv":
            # O(n) running day VWAP using range as activity proxy (TICK_VOLUME_PROXY — not consolidated VWAP)
            # Precompute once per generate() via instance cache on first call.
            cache_key = "_vwap_day_series"
            if not hasattr(self, cache_key) or getattr(self, "_vwap_cache_len", None) != len(closes):
                num = den = 0.0
                cur_day = None
                vwap_series: list[float | None] = [None] * len(closes)
                day_count = 0
                for j in range(len(closes)):
                    d = ts[j].floor("D")
                    if cur_day is None or d != cur_day:
                        cur_day = d
                        num = den = 0.0
                        day_count = 0
                    w = abs(highs[j] - lows[j]) + 1e-12
                    typical = (highs[j] + lows[j] + closes[j]) / 3.0
                    num += typical * w
                    den += w
                    day_count += 1
                    vwap_series[j] = (num / den) if day_count >= 5 else None
                setattr(self, cache_key, vwap_series)
                self._vwap_cache_len = len(closes)
            vwap = getattr(self, cache_key)[i]
            if vwap is None:
                return None
            a = ind.atr(highs, lows, closes, 14, i)
            if a is None or a <= 0:
                return None
            z = (closes[i] - vwap) / a
            if z <= -float(c.get("z", 2.0)):
                b = brackets("buy")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                    entry=entry, sl=b[0], tp=b[1], reason="tickvol_vwap_proxy_revert", ts=ts, data_provenance={
                        **dict(prov), "volume_label": "TICK_VOLUME_PROXY_OR_RANGE_PROXY",
                    })
            if z >= float(c.get("z", 2.0)):
                b = brackets("sell")
                return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                    entry=entry, sl=b[0], tp=b[1], reason="tickvol_vwap_proxy_revert", ts=ts, data_provenance={
                        **dict(prov), "volume_label": "TICK_VOLUME_PROXY_OR_RANGE_PROXY",
                    })
            return None

        # Generic fallback for remaining READY / LIMITED single-symbol OHLC strategies
        if self.readiness in ("READY", "READY_WITH_LIMITATIONS", "DUPLICATE_OR_OVERLAPPING_HYPOTHESIS"):
            # trend pullback / darvas / vcp / turtle soup / etc. — simple shared rules
            if sid in ("c55_trend_pullback", "c55_breakout_retest", "c55_darvas_box", "c55_vcp_like",
                       "c55_mom_acceleration", "c55_multi_horizon_mom", "c55_mtf_mom_align",
                       "c55_turtle_soup", "c55_false_range_break", "c55_swing_rejection",
                       "c55_wyckoff_spring", "c55_vol_regime_adaptive", "c55_trend_pullback_breakout"):
                emas = ind.ema_series(closes, int(c.get("ema", c.get("fast", 50))))
                e = emas[i]
                if e is None:
                    return None
                if closes[i] > e and closes[i - 1] <= (emas[i - 1] or e):
                    b = brackets("buy")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="buy",
                        entry=entry, sl=b[0], tp=b[1], reason=f"{sid}_ema_cross_proxy", ts=ts, data_provenance=prov)
                if closes[i] < e and closes[i - 1] >= (emas[i - 1] or e):
                    b = brackets("sell")
                    return None if b is None else self._emit(i=i, symbol=symbol, timeframe=timeframe, direction="sell",
                        entry=entry, sl=b[0], tp=b[1], reason=f"{sid}_ema_cross_proxy", ts=ts, data_provenance=prov)
                return None
            # multi-pair strategies need external basket context — mark in diagnostics via no signal here
            if sid in ("c55_xs_currency_strength", "c55_winner_loser_mom", "c55_coint_pairs", "c55_distance_pairs",
                       "c55_dynamic_hedge_ratio", "c55_basket_reversion", "c55_cross_dispersion",
                       "c55_corr_breakdown", "c55_dollar_factor", "c55_risk_on_off"):
                # Single-symbol placeholder: momentum of own close (basket stage expands later)
                if i < 48:
                    return None
                ret = closes[i] / closes[i - 48] - 1.0
                if abs(ret) < 0.001:
                    return None
                direction = "buy" if ret > 0 else "sell"
                b = brackets(direction)
                return None if b is None else self._emit(
                    i=i, symbol=symbol, timeframe=timeframe, direction=direction, entry=entry,
                    sl=b[0], tp=b[1], reason=f"{sid}_single_symbol_proxy", ts=ts,
                    data_provenance={**dict(prov), "multi_pair_proxy": True},
                )
        return None


def create_strategy(strategy_id: str, config: Optional[Mapping[str, Any]] = None) -> CampaignStrategy:
    return CampaignStrategy(strategy_id, config)

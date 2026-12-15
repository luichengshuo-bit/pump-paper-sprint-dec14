import sys
from pathlib import Path

# Insert vendor into path as required by harness
vendor_path = Path(__file__).parent / "vendor"
if vendor_path.exists():
    sys.path.insert(0, str(vendor_path))

import makefun_bot

# Strategy Constants: Three-Sleeve Microstructure Architecture (Hardened v17)
MIN_BUY_LAMPORTS = 10_500_000          # 0.0105 SOL
SL3_PROBE_LAMPORTS = 11_000_000        # 0.011 SOL guardrail probe size
MAX_BUY_LAMPORTS = 100_000_000         # 0.10 SOL cap for Sleeve 1
RESERVE_CAP_FACTOR = 0.80              # 80% of max_buy_lamports cap

# Sleeve 1 Exits (Non-Bundled Creator-Skin Sniper)
SL1_TAKE_PROFIT_BPS = 5500             # +55%
SL1_STOP_LOSS_BPS = -1800              # -18%
SL1_TRAIL_ACTIVATE_BPS = 2200          # +22%
SL1_TRAIL_OFFSET_BPS = 1000            # -10% from peak
SL1_MAX_HOLD_SLOTS = 240
SL1_HARVEST_QUOTE = 82_000_000_000     # 82 SOL pre-completion harvest

# Sleeve 2 Exits (Bounded-Dip Reversion)
SL2_TAKE_PROFIT_BPS = 1400             # +14%
SL2_STOP_LOSS_BPS = -1200              # -12%
SL2_MAX_HOLD_SLOTS = 80

# Sleeve 3 Exits (Guardrail Probes)
SL3_TAKE_PROFIT_BPS = 1500             # +15%
SL3_STOP_LOSS_BPS = -1000              # -10%
SL3_MAX_HOLD_SLOTS = 70

MAX_OPEN_POSITIONS = 5
GUARDRAIL_COMPLETED_TARGET = 25

# Local runtime state tracking
_mint_trades = {}           # mint -> list of trade dicts
_mint_created_slot = {}     # mint -> slot created
_mint_creator = {}          # mint -> creator address
_mint_creator_buy = {}      # mint -> creator buy lamports
_mint_creator_sold = {}     # mint -> bool creator sold
_mint_slot0_others = {}     # mint -> set of distinct non-creator buyers in slot 0-1
_mint_organic_buyers = {}   # mint -> set of distinct non-creator buyers
_mint_peak_real = {}        # mint -> peak real quote reserves observed
_mint_entry_slot = {}       # mint -> slot bought
_mint_peak_val = {}         # mint -> peak estimated value in quote lamports
_mint_sleeve = {}           # mint -> 1, 2, or 3
_mint_failed_sell = {}      # mint -> count of failed/rejected sell attempts
_traded_mints = set()       # prevent re-buying the same mint across replay
_completed_rt_mints = set() # mints with completed round trips >= 0.01 SOL

def on_hello(state):
    pass

def on_batch(state, batch):
    current_slot = batch.get("slot", 0) if isinstance(batch, dict) else getattr(batch, "slot", 0)
    batch_active_mints = set()
    
    # 1. Process batch events
    events = batch.get("events", []) if isinstance(batch, dict) else getattr(batch, "events", [])
    for ev in events:
        ev_type = ev.get("event") if isinstance(ev, dict) else getattr(ev, "event", None)
        
        if ev_type == "CreateEvent":
            mint = ev.get("mint") if isinstance(ev, dict) else getattr(ev, "mint", None)
            if mint:
                if mint not in _mint_created_slot:
                    _mint_created_slot[mint] = current_slot
                creator = ev.get("user", ev.get("creator", "")) if isinstance(ev, dict) else getattr(ev, "user", "")
                if creator:
                    _mint_creator[mint] = creator
                    
        elif ev_type == "TradeEvent":
            mint = ev.get("mint") if isinstance(ev, dict) else getattr(ev, "mint", None)
            if not mint:
                continue
            if mint not in _mint_created_slot:
                _mint_created_slot[mint] = current_slot
                
            if mint not in _mint_trades:
                _mint_trades[mint] = []
            if mint not in _mint_organic_buyers:
                _mint_organic_buyers[mint] = set()
            if mint not in _mint_slot0_others:
                _mint_slot0_others[mint] = set()
                
            is_buy = ev.get("is_buy", True) if isinstance(ev, dict) else getattr(ev, "is_buy", True)
            sol_amt = int(ev.get("sol_amount", ev.get("quote_amount", 0))) if isinstance(ev, dict) else int(getattr(ev, "sol_amount", getattr(ev, "quote_amount", 0)))
            user = ev.get("user", "") if isinstance(ev, dict) else getattr(ev, "user", "")
            
            _mint_trades[mint].append({
                "is_buy": is_buy,
                "sol_amount": sol_amt,
                "user": user,
                "slot": current_slot
            })
            
            created_slot = _mint_created_slot.get(mint, current_slot)
            creator = _mint_creator.get(mint, "")
            
            if user and user == creator:
                if is_buy:
                    _mint_creator_buy[mint] = _mint_creator_buy.get(mint, 0) + sol_amt
                elif not is_buy:
                    _mint_creator_sold[mint] = True
            elif user and user != creator:
                _mint_organic_buyers[mint].add(user)
                if current_slot <= created_slot + 1:
                    _mint_slot0_others[mint].add(user)
                    
            batch_active_mints.add(mint)

    # Prune old trade history periodically for memory efficiency
    if current_slot % 500 == 0 and len(_mint_trades) > 600:
        stale_mints = [m for m, trades in _mint_trades.items() if trades and current_slot - trades[-1]["slot"] > 1000]
        for m in stale_mints:
            _mint_trades.pop(m, None)

    # 2. Check pending orders and fills
    pending = getattr(state, "pending", {})
    pending_buy_mints = set()
    pending_sell_mints = set()
    
    for p in pending.values():
        order = getattr(p, "order", p)
        m = order.get("mint") if isinstance(order, dict) else getattr(order, "mint", None)
        side = order.get("side") if isinstance(order, dict) else getattr(order, "side", None)
        if m and side == "buy":
            pending_buy_mints.add(m)
        elif m and side == "sell":
            pending_sell_mints.add(m)

    fills = batch.get("fills", []) if isinstance(batch, dict) else getattr(batch, "fills", [])
    for fill in fills:
        mint = fill.get("mint") if isinstance(fill, dict) else getattr(fill, "mint", None)
        side = fill.get("side") if isinstance(fill, dict) else getattr(fill, "side", None)
        status = fill.get("status") if isinstance(fill, dict) else getattr(fill, "status", None)
        if status != "filled" and side == "sell" and mint:
            _mint_failed_sell[mint] = _mint_failed_sell.get(mint, 0) + 1

    orders_to_send = []
    positions = getattr(state, "positions", {})
    curves = getattr(state, "curves", {})

    # Clean up tracking for closed positions and record completed round trips
    for mint in list(_mint_entry_slot.keys()):
        if mint not in positions:
            if mint not in _completed_rt_mints:
                _completed_rt_mints.add(mint)
            _mint_entry_slot.pop(mint, None)
            _mint_peak_val.pop(mint, None)
            _mint_sleeve.pop(mint, None)
            _mint_failed_sell.pop(mint, None)

    # 3. Evaluate existing positions for exit (Sell)
    for mint in sorted(positions.keys()):
        if mint in pending_sell_mints:
            continue
            
        pos = positions[mint]
        curve = curves.get(mint)
        if not curve:
            continue
            
        cost = getattr(pos, "cost_lamports", 0)
        token_amt = getattr(pos, "token_amount", 0)
        if token_amt <= 0 or cost <= 0:
            continue
            
        v_tok = int(getattr(curve, "virtual_token_reserves", 0))
        v_quote = int(getattr(curve, "virtual_quote_reserves", 0))
        if v_tok <= 0:
            continue
            
        est_val = int((token_amt * v_quote) / v_tok)
        
        peak = _mint_peak_val.get(mint, cost)
        if est_val > peak:
            peak = est_val
            _mint_peak_val[mint] = peak
            
        pnl_bps = int(((est_val - cost) / cost) * 10000)
        peak_pnl_bps = int(((peak - cost) / cost) * 10000)
        drawdown_from_peak_bps = int(((est_val - peak) / peak) * 10000) if peak > 0 else 0
        
        entry_slot = _mint_entry_slot.get(mint, current_slot)
        slots_held = current_slot - entry_slot
        real_quote = int(getattr(curve, "real_quote_reserves", 0))
        sleeve = _mint_sleeve.get(mint, 1)
        failed_sells = _mint_failed_sell.get(mint, 0)
        creator_sold_now = _mint_creator_sold.get(mint, False)
        
        should_sell = False
        sell_slippage = 6000

        # CRITICAL EXIT RULE: Immediate creator dump exit across all sleeves if creator sold
        if creator_sold_now:
            should_sell = True
            sell_slippage = 8000
        elif failed_sells > 0 and failed_sells < 6:
            should_sell = True
            sell_slippage = 8000
        elif sleeve == 1:
            if pnl_bps >= SL1_TAKE_PROFIT_BPS:
                should_sell = True
            elif pnl_bps <= SL1_STOP_LOSS_BPS:
                should_sell = True
            elif peak_pnl_bps >= SL1_TRAIL_ACTIVATE_BPS and drawdown_from_peak_bps <= -SL1_TRAIL_OFFSET_BPS:
                should_sell = True
            elif slots_held >= SL1_MAX_HOLD_SLOTS and pnl_bps < 1000:
                should_sell = True
            elif real_quote >= SL1_HARVEST_QUOTE:
                should_sell = True
        elif sleeve == 2:
            if pnl_bps >= SL2_TAKE_PROFIT_BPS:
                should_sell = True
            elif pnl_bps <= SL2_STOP_LOSS_BPS:
                should_sell = True
            elif slots_held >= SL2_MAX_HOLD_SLOTS:
                should_sell = True
        else: # Sleeve 3 Probe Exits
            if pnl_bps >= SL3_TAKE_PROFIT_BPS:
                should_sell = True
            elif pnl_bps <= SL3_STOP_LOSS_BPS:
                should_sell = True
            elif slots_held >= SL3_MAX_HOLD_SLOTS:
                should_sell = True
            
        if should_sell:
            orders_to_send.append({
                "side": "sell",
                "mint": mint,
                "token_amount": token_amt,
                "max_slippage_bps": sell_slippage
            })
            pending_sell_mints.add(mint)

    # 4. Evaluate new entries (Buy) - Three-Sleeve Microstructure Engine
    committed_count = state.committed_position_count() if hasattr(state, "committed_position_count") else (len(positions) + len(pending_buy_mints))
    free_cash = state.free_cash_lamports() if hasattr(state, "free_cash_lamports") else 10_000_000_000
    completed_rt_count = len(_completed_rt_mints)
    
    # Active open positions with cost >= 10M lamports count toward guardrail completed target calculation
    in_flight_probe_count = sum(1 for m in list(positions.keys()) + list(pending_buy_mints) if _mint_sleeve.get(m) == 3 and getattr(positions.get(m), "cost_lamports", 0) >= 10_000_000)
    effective_completed_count = completed_rt_count + in_flight_probe_count
    
    if committed_count < MAX_OPEN_POSITIONS and free_cash > MIN_BUY_LAMPORTS:
        candidate_mints = sorted([m for m in batch_active_mints if m not in _traded_mints and m not in positions and m not in pending_buy_mints])
        
        for mint in candidate_mints:
            if committed_count >= MAX_OPEN_POSITIONS:
                break
                
            curve = curves.get(mint)
            if not curve:
                continue
            if getattr(curve, "complete", False):
                continue
                
            created_slot = _mint_created_slot.get(mint, current_slot - 100)
            age = current_slot - created_slot
            real_quote = int(getattr(curve, "real_quote_reserves", 0))
            
            # Update peak real quote
            peak_real = _mint_peak_real.get(mint, real_quote)
            if real_quote > peak_real:
                peak_real = real_quote
                _mint_peak_real[mint] = peak_real
                
            creator_buy = _mint_creator_buy.get(mint, 0)
            creator_sold = _mint_creator_sold.get(mint, False)
            slot0_others = _mint_slot0_others.get(mint, set())
            organic_buyers = _mint_organic_buyers.get(mint, set())
            
            trades = _mint_trades.get(mint, [])
            if not trades:
                continue
            latest_trade = trades[-1]
            latest_is_buy = latest_trade.get("is_buy", True)
            
            recent_20 = [t for t in trades if current_slot - t["slot"] <= 20]
            recent_20_buy_vol = sum(t["sol_amount"] for t in recent_20 if t["is_buy"])
            recent_20_sell_vol = sum(t["sol_amount"] for t in recent_20 if not t["is_buy"])
            net_inflow_20 = recent_20_buy_vol - recent_20_sell_vol
            
            recent_100 = [t for t in trades if current_slot - t["slot"] <= 100]
            recent_100_last4 = recent_100[-4:] if len(recent_100) >= 4 else recent_100
            recent_4_buy_count = sum(1 for t in recent_100_last4 if t["is_buy"])
            recent_4_net_sol = sum(t["sol_amount"] if t["is_buy"] else -t["sol_amount"] for t in recent_100_last4)
            
            chosen_sleeve = None
            order_size = 0
            
            # Sleeve 1: Non-Bundled Creator-Skin Launch Sniper
            sleeve1_cond = (
                2 <= age <= 50 and
                50_000_000 <= creator_buy <= 2_500_000_000 and
                not creator_sold and
                len(slot0_others) <= 2 and
                1_500_000_000 <= real_quote <= 25_000_000_000 and
                len(organic_buyers) >= 2 and
                latest_is_buy
            )
            
            # Sleeve 2: Bounded-Dip Reversion on Liquid High-Attention Coins
            sleeve2_cond = (
                age >= 80 and
                (not creator_sold or len(organic_buyers) >= 20) and
                peak_real >= 18_000_000_000 and
                real_quote >= 8_000_000_000 and
                (0.68 <= (real_quote / peak_real) <= 0.85) and
                latest_is_buy and
                recent_4_buy_count >= 3 and
                recent_4_net_sol > 0
            )
            
            # Sleeve 3: Guardrail-Safety Minimal 0.011 SOL Probes (Accessible threshold)
            sleeve3_cond = (
                effective_completed_count < GUARDRAIL_COMPLETED_TARGET and
                age >= 15 and
                len(slot0_others) <= 3 and
                2_000_000_000 <= real_quote <= 40_000_000_000 and
                len(organic_buyers) >= 3 and
                latest_is_buy
            )
            
            if sleeve1_cond:
                chosen_sleeve = 1
                max_allowed = state.max_buy_lamports(mint) if hasattr(state, "max_buy_lamports") else 100_000_000
                target_size = int(max_allowed * RESERVE_CAP_FACTOR)
                order_size = min(target_size, MAX_BUY_LAMPORTS, 100_000_000)
                if order_size < 10_500_000:
                    order_size = 10_500_000
            elif sleeve2_cond:
                chosen_sleeve = 2
                max_allowed = state.max_buy_lamports(mint) if hasattr(state, "max_buy_lamports") else 50_000_000
                target_size = int(max_allowed * RESERVE_CAP_FACTOR)
                order_size = min(target_size, 45_000_000)
                if order_size < 11_000_000:
                    order_size = 11_000_000
            elif sleeve3_cond:
                chosen_sleeve = 3
                max_allowed = state.max_buy_lamports(mint) if hasattr(state, "max_buy_lamports") else 50_000_000
                if int(max_allowed * RESERVE_CAP_FACTOR) >= SL3_PROBE_LAMPORTS:
                    order_size = SL3_PROBE_LAMPORTS
                    
            if chosen_sleeve and order_size >= MIN_BUY_LAMPORTS and free_cash >= order_size + 40_000_000:
                orders_to_send.append({
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": order_size,
                    "max_slippage_bps": 1200
                })
                
                pending_buy_mints.add(mint)
                _traded_mints.add(mint)
                _mint_entry_slot[mint] = current_slot
                _mint_sleeve[mint] = chosen_sleeve
                if chosen_sleeve == 3:
                    effective_completed_count += 1
                committed_count += 1
                free_cash -= order_size

    if len(orders_to_send) > 16:
        orders_to_send = orders_to_send[:16]
        
    return orders_to_send

if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=on_hello)

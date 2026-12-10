import pytest
from maker_bot import (
    compute_momentum_toward, check_trend_away, compute_btc_speed,
    check_early_entry, check_normal_entry, should_cancel_early_order
)

# Momentum
def test_momentum_toward_yes():
    prices = [68100, 68080, 68060, 68040, 68020, 68000]  # dropping
    mom = compute_momentum_toward(prices, distance_sign=1)
    assert mom > 0  # toward for yes side

def test_momentum_away_yes():
    prices = [68000, 68020, 68040, 68060, 68080, 68100]  # rising
    mom = compute_momentum_toward(prices, distance_sign=1)
    assert mom < 0  # away for yes

def test_momentum_toward_no():
    prices = [68000, 68020, 68040, 68060, 68080, 68100]  # rising
    mom = compute_momentum_toward(prices, distance_sign=-1)
    assert mom > 0  # toward for no side

def test_momentum_empty():
    assert compute_momentum_toward([], 1) == 0

# Trend
def test_trend_away_yes():
    assert check_trend_away(68100, 68050, 1)

def test_trend_toward_yes():
    assert not check_trend_away(68050, 68100, 1)

def test_trend_away_no():
    assert check_trend_away(67900, 67950, -1)

def test_trend_toward_no():
    assert not check_trend_away(67950, 67900, -1)

# Speed
def test_btc_speed():
    prices = [68000, 68010, 68025, 68050]  # 3 minutes
    speed = compute_btc_speed(prices, n_minutes=3)
    assert abs(speed - 16.67) < 1  # $50 / 3 min

# Early entry — B24 tiers: T1=$140, T2=$95, T3=$70
def test_early_qualifies_t2():
    # current_dist=85 + speed=15 = projected 100 > T2's 95
    result = check_early_entry(
        current_dist=85, mr=8, speed_per_min=15,
        vol_scale=1.0, bid=0.65, trend_ok=True, mom_ok=True
    )
    assert result["qualifies"]
    assert result["projected_tier"] == "T2"

def test_early_no_projection():
    result = check_early_entry(
        current_dist=40, mr=8, speed_per_min=5,
        vol_scale=1.0, bid=0.65, trend_ok=True, mom_ok=True
    )
    assert not result["qualifies"]

def test_early_blocked_by_momentum():
    result = check_early_entry(
        current_dist=85, mr=8, speed_per_min=15,
        vol_scale=1.0, bid=0.65, trend_ok=True, mom_ok=False
    )
    assert not result["qualifies"]

def test_early_blocked_by_trend():
    result = check_early_entry(
        current_dist=85, mr=8, speed_per_min=15,
        vol_scale=1.0, bid=0.65, trend_ok=False, mom_ok=True
    )
    assert not result["qualifies"]

# Normal entry — B24 tiers: T1=$140
def test_normal_qualifies_t1():
    result = check_normal_entry(dist=150, mr=8, bid=0.70, vol_scale=1.0, trend_ok=True, mom_ok=True)
    assert result["qualifies"]
    assert result["tier"] == "T1"

def test_normal_no_qualify():
    result = check_normal_entry(dist=50, mr=8, bid=0.70, vol_scale=1.0, trend_ok=True, mom_ok=True)
    assert not result["qualifies"]

def test_normal_blocked_trend():
    result = check_normal_entry(dist=150, mr=8, bid=0.70, vol_scale=1.0, trend_ok=False, mom_ok=True)
    assert not result["qualifies"]

# Cancel reasons
def test_cancel_btc_cross():
    assert should_cancel_early_order(50, 60, True, False, 5) == "btc_crossed_strike"

def test_cancel_mr_low():
    assert should_cancel_early_order(50, 60, False, False, 0.5) == "mr_below_1"

def test_cancel_tier_qualified():
    assert should_cancel_early_order(50, 60, False, True, 5) == "tier_qualified_handoff"

def test_cancel_timeout():
    assert should_cancel_early_order(0, 100, False, False, 5) == "timeout_90s"

def test_no_cancel():
    assert should_cancel_early_order(50, 60, False, False, 5) is None


# Momentum threshold tests (Critical Fix 2)
def test_momentum_15_allowed():
    """$15/candle toward strike should be allowed (below $20 threshold)."""
    prices = [68000, 67997, 67994, 67991, 67988, 67985]  # dropping $3/candle
    mom = compute_momentum_toward(prices, distance_sign=1)
    assert mom > 0 and mom < 20  # toward but below threshold


def test_momentum_25_blocked():
    """$25/candle toward strike should be blocked (above $20 threshold)."""
    prices = [68000, 67975, 67950, 67925, 67900, 67875]  # dropping $25/candle
    mom = compute_momentum_toward(prices, distance_sign=1)
    assert mom > 20  # above threshold

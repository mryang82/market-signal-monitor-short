#!/usr/bin/env python3
"""
auto_signal_short.py — 단기 v2 신호 + 통합 JSON 생성
====================================================

매일 KST 07:30, 22:30 실행 (장기 07:17, 22:17 + 13분 후)

작업 흐름:
  1. yfinance fetch: SPX, VIX, VIX3M, VIX9D, VVIX, SKEW, NDX, RUT,
                     HYG, TLT, XLP, XLY, DXY, TNX, KRE, IWM, SOXX
  2. v2 단기 신호 계산 (3M ±10% 시간 지평)
  3. 컨텍스트 알람 계산 (KRE, SOXX, IWM)
  4. 장기 저장소 data.json fetch
  5. 나스닥100 -10% 첫 진입, 추세 방어 모드(월말 10개월선)
  6. data_short.json + data_unified.json 저장 (충돌 신호는 v14에서 운영 제외)
  7. Telegram 알림 (레벨 변경·나스닥 사건·방어 모드 전환·결측, 전송 성공 시에만 기록)

GitHub Actions Secrets 필요:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""

import os
import sys
import html
import json
import requests
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import numpy as np
import yfinance as yf

# ──────────────────────────────────────────────────────────────
# 설정
# ──────────────────────────────────────────────────────────────
LONG_TERM_DATA_URL = "https://raw.githubusercontent.com/mryang82/market-signal-monitor-auto/main/data.json"

STATE_FILE = Path("previous_signal_short.json")
DATA_SHORT_FILE = Path("data_short.json")
DATA_UNIFIED_FILE = Path("data_unified.json")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

LONG_TERM_STALE_HOURS = 36   # v8 data.json이 이보다 오래되면 '묵음' 경고

_NY = ZoneInfo("America/New_York")
_KST = ZoneInfo("Asia/Seoul")


def utc_now_iso():
    """PWA가 시간대를 정확히 읽도록 UTC(+00:00) 포함"""
    return datetime.now(timezone.utc).isoformat()


def kst_now_str():
    return datetime.now(_KST).strftime("%Y-%m-%d %H:%M")


def is_intraday_now():
    now = datetime.now(_NY)
    return now.weekday() < 5 and (now.hour, now.minute) < (16, 15)


_BAR_LOG = {}   # 티커별 받은 원본 마지막 봉 기록 (종가 누락 원인 추적, 2026-12-19)


def drop_intraday_bar(series, name=None):
    """마지막 봉이 뉴욕 기준 오늘이고 16:15 전이면 제거 (장중 가격으로 판정하지 않음, 2026-10-29 감사)"""
    if series is None or len(series) == 0:
        return series
    last = series.index[-1]
    last_date = (last.tz_convert(_NY) if getattr(last, "tzinfo", None) else last).date()
    now = datetime.now(_NY)
    dropped = last_date == now.date() and (now.hour, now.minute) < (16, 15)
    if name:
        _BAR_LOG[name] = {"raw_last": str(last_date), "raw_value": round(float(series.iloc[-1]), 4),
                          "prev": str(series.index[-2].date()) if len(series) > 1 else None,
                          "dropped_as_intraday": dropped}
    if dropped:
        return series.iloc[:-1]
    return series


def expected_last_close(now=None):
    """지금(뉴욕) 기준 이미 확정됐어야 할 마지막 NYSE 종가일. 달력 모듈이 없으면 None (2026-12-19).
    12/16 아침 실행 3회가 12/15 종가 없이 12/14 값으로 판정한 사례 → 감지용."""
    try:
        import exchange_calendars as xcals
        cal = xcals.get_calendar("XNYS")
        now = now or datetime.now(_NY)
        d = pd.Timestamp(now.date())
        if cal.is_session(d):
            return d.date() if (now.hour, now.minute) >= (16, 15) else cal.previous_session(d).date()
        return cal.date_to_session(d, "previous").date()
    except Exception as e:
        print(f"   ⚠️ 거래일 달력 사용 불가: {str(e)[:60]}")
        return None


def stale_close_check(market_data, long_data):
    """SPX 마지막 봉과 v8 판정 종가일(asof)이 있어야 할 종가일보다 이른지. 표시·로그용"""
    exp = expected_last_close()
    spx = market_data.get("SPX")
    spx_last = spx.index[-1].date() if spx is not None and len(spx) else None
    v8_asof = (long_data or {}).get("asof")
    stale = []
    if exp and spx_last and spx_last < exp:
        stale.append("v2")
    if exp and v8_asof and v8_asof < str(exp):
        stale.append("v8")
    return {"expected_close": str(exp) if exp else None,
            "spx_last_close": str(spx_last) if spx_last else None,
            "v8_asof": v8_asof, "stale_close": stale, "spx_bar": _BAR_LOG.get("SPX")}


def stale_limit_hours():
    """평일 36h. 주말 공백(토 아침 → 월 밤 실행이 화 새벽까지 밀림)이 있는 KST 일·월·화 정오 전은 72h"""
    k = datetime.now(_KST)
    weekend_gap = k.weekday() in (6, 0) or (k.weekday() == 1 and k.hour < 12)
    return LONG_TERM_STALE_HOURS + (36 if weekend_gap else 0)


def long_term_age_hours(long_data):
    """v8 data.json timestamp 경과 시간. 옛 형식(시간대 없음)은 러너 기준 UTC로 해석"""
    try:
        ts = datetime.fromisoformat(long_data["timestamp"])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).total_seconds() / 3600
    except Exception:
        return None

# ──────────────────────────────────────────────────────────────
# yfinance fetch
# ──────────────────────────────────────────────────────────────
TICKERS = {
    "^GSPC": "SPX",
    "^VIX": "VIX",
    "^VIX3M": "VIX3M",
    "^VIX9D": "VIX9D",
    "^VVIX": "VVIX",
    "^SKEW": "SKEW",
    "^NDX": "NDX",
    "^RUT": "RUT",
    "^TNX": "TNX",
    "HYG": "HYG",
    "TLT": "TLT",
    "XLP": "XLP",
    "XLY": "XLY",
    "DX-Y.NYB": "DXY",
    "KRE": "KRE",
    "IWM": "IWM",
    "SOXX": "SOXX",
}


# v2 점수에 직접 쓰이는 입력 (빠지면 점수가 달라짐)
SIGNAL_INPUTS = {"SPX", "VIX", "VIX3M", "VVIX", "SKEW", "HYG", "XLP", "XLY", "DXY", "TNX"}


def lagging_tickers(market_data):
    """SPX보다 마지막 날짜가 이른 티커 (Yahoo 지연 → 비율 지표가 다른 날짜끼리 섞임). 표시용"""
    spx = market_data.get("SPX")
    if spx is None or len(spx) == 0:
        return []
    ref = spx.index[-1]
    return sorted(k for k, v in market_data.items() if v is not None and len(v) and v.index[-1] < ref)


def trim_to_spx(market_data):
    """SPX 마지막 거래일보다 늦은 행 제거 (2026-12-01).
    미국 휴장일(추수감사절 등)에도 VIX·DXY 등은 값이 찍혀, 전일 SPX와 섞여 v2 등급이 바뀐 사례(11/26)."""
    spx = market_data.get("SPX")
    if spx is None or len(spx) == 0:
        return []
    ref = spx.index[-1].date()
    trimmed = []
    for k, v in list(market_data.items()):
        if v is None or len(v) == 0 or k == "SPX":
            continue
        keep = [d.date() <= ref for d in v.index]
        if not all(keep):
            market_data[k] = v[keep]
            trimmed.append(k)
    return sorted(trimmed)


def fetch_yfinance(period="6mo"):
    """yfinance에서 6개월치 데이터 일괄 다운로드"""
    print(f"📡 yfinance fetch (period={period})...")
    data = {}
    failed = []
    for ticker, name in TICKERS.items():
        try:
            t = yf.Ticker(ticker)
            hist = t.history(period=period, auto_adjust=False)
            if hist is None or len(hist) == 0:
                failed.append(name)
                continue
            data[name] = drop_intraday_bar(hist["Close"].dropna(), name)
        except Exception as e:
            print(f"   ❌ {name}: {str(e)[:50]}")
            failed.append(name)
    
    print(f"   ✓ {len(data)}/{len(TICKERS)} 성공")
    if failed:
        print(f"   ⚠️  실패: {failed}")
    return data


def safe_last(series):
    if series is None or len(series) == 0:
        return None
    return float(series.iloc[-1])


def safe_pct_change(series, n):
    """n일 전 대비 % 변화"""
    if series is None or len(series) < n + 1:
        return None
    cur = series.iloc[-1]
    past = series.iloc[-1 - n]
    if past == 0 or pd.isna(past):
        return None
    return float((cur / past - 1) * 100)


def safe_bp_change(series, n):
    """n일 전 대비 bp 변화 (TNX 같은 yield 변화)"""
    if series is None or len(series) < n + 1:
        return None
    cur = series.iloc[-1]
    past = series.iloc[-1 - n]
    return float((cur - past) * 100)  # %포인트 → bp


# ──────────────────────────────────────────────────────────────
# v2 단기 신호 엔진 (4-Pillar)
# ──────────────────────────────────────────────────────────────

def compute_v2_signal(d):
    """v2 단기 신호 계산
    
    Returns:
        dict with level, score, pillars, triggers_buy, triggers_sell
    """
    spx_5d = d.get("SPX_5d_chg")
    spx_20d = d.get("SPX_20d_chg")
    spx_ma50_pct = d.get("SPX_pct_above_MA50")
    spx_ma200_pct = d.get("SPX_pct_above_MA200")
    vix = d.get("VIX")
    vix_5d = d.get("VIX_5d_chg")
    vix3m_ratio = d.get("VIX_VIX3M_ratio")
    vvix = d.get("VVIX")
    skew = d.get("SKEW")
    hyg_5d = d.get("HYG_5d_chg")
    xlp_xly_20d = d.get("XLP_XLY_20d_chg")
    dxy_20d = d.get("DXY_20d_chg")
    tnx_5d_bp = d.get("TNX_5d_chg_bp")
    
    triggers_buy = []
    triggers_sell = []
    
    # ── 매수 트리거 (패닉 기반) ──
    if vix is not None and vix > 30:
        triggers_buy.append(("VIX > 30 (panic)", 3))
    if spx_ma200_pct is not None and spx_ma200_pct < -15:
        triggers_buy.append(("SPX < MA200 -15%", 3))
    if spx_5d is not None and spx_5d < -5:
        triggers_buy.append(("SPX 5d < -5%", 3))
    
    if vix is not None and 25 <= vix <= 30:
        triggers_buy.append(("VIX 25-30", 2))
    if spx_ma200_pct is not None and -15 <= spx_ma200_pct < -10:
        triggers_buy.append(("SPX MA200 -10~-15%", 2))
    if vix3m_ratio is not None and vix3m_ratio > 1.05:
        triggers_buy.append(("VIX/VIX3M > 1.05 (deep BW)", 2))
    if spx_5d is not None and -5 <= spx_5d < -3:
        triggers_buy.append(("SPX 5d -3~-5%", 2))
    
    if vix3m_ratio is not None and 1.00 < vix3m_ratio <= 1.05:
        triggers_buy.append(("VIX/VIX3M > 1.0 (BW)", 1))
    if hyg_5d is not None and hyg_5d > 1.5:
        triggers_buy.append(("HYG 5d > +1.5%", 1))
    if vvix is not None and vvix > 120:
        triggers_buy.append(("VVIX > 120", 1))
    
    # ── 매도 트리거 (4-Pillar 모멘텀 기반) ──
    pillar_A = 0  # Price Momentum
    if spx_20d is not None and spx_20d < -5:
        triggers_sell.append(("SPX 20d < -5%", 3, "A"))
        pillar_A = 3
    elif spx_20d is not None and spx_20d < -3:
        triggers_sell.append(("SPX 20d < -3%", 2, "A"))
        pillar_A = 2
    if spx_5d is not None and spx_5d < -4 and pillar_A < 3:
        triggers_sell.append(("SPX 5d < -4%", 3, "A"))
        pillar_A = max(pillar_A, 3)
    if spx_ma50_pct is not None and spx_ma50_pct < -3 and pillar_A < 2:
        triggers_sell.append(("SPX < MA50 -3%", 1, "A"))
        pillar_A = max(pillar_A, 1)
    
    pillar_B = 0  # Drawdown Depth
    if spx_ma200_pct is not None:
        if -10 < spx_ma200_pct < -5:
            triggers_sell.append(("SPX MA200 -5~-10% (downtrend)", 2, "B"))
            pillar_B = 2
        elif -5 <= spx_ma200_pct < -2:
            triggers_sell.append(("SPX MA200 -2~-5%", 1, "B"))
            pillar_B = 1
    
    pillar_C = 0  # Credit & Rotation
    if hyg_5d is not None and hyg_5d < -1.5:
        triggers_sell.append(("HYG 5d < -1.5% (credit stress)", 3, "C"))
        pillar_C = 3
    elif hyg_5d is not None and hyg_5d < -0.8:
        triggers_sell.append(("HYG 5d < -0.8%", 2, "C"))
        pillar_C = 2
    if xlp_xly_20d is not None and xlp_xly_20d > 4:
        triggers_sell.append(("XLP/XLY 20d > +4% (defensive rotation)", 3, "C"))
        pillar_C = max(pillar_C, 3)
    elif xlp_xly_20d is not None and xlp_xly_20d > 2:
        triggers_sell.append(("XLP/XLY 20d > +2%", 1, "C"))
        pillar_C = max(pillar_C, 1)
    
    pillar_D = 0  # Macro Stress
    if dxy_20d is not None and dxy_20d > 3:
        triggers_sell.append(("DXY 20d > +3% (USD strength)", 2, "D"))
        pillar_D = 2
    if vix is not None and 18 <= vix <= 25:
        triggers_sell.append(("VIX 18-25 (elevated)", 1, "D"))
        pillar_D = max(pillar_D, 1)
    # SKEW > 145 트리거 제거 (2026-10-28): SKEW 지수가 구조적으로 상승해 2024~26년 절반 이상 발동,
    # 제거해도 낙폭 적중률 동일(22.0→22.8%) — 정보 없이 경고만 늘림
        pillar_D = max(pillar_D, 1)
    
    # ── 신호 결합 ──
    buy_strong = sum(1 for _, w in triggers_buy if w >= 3)
    buy_medium = sum(1 for _, w in triggers_buy if w == 2)
    buy_weak = sum(1 for _, w in triggers_buy if w == 1)
    buy_score = sum(w for _, w in triggers_buy)
    
    sell_pillars_strong = sum(1 for p in [pillar_A, pillar_B, pillar_C, pillar_D] if p >= 2)
    sell_pillars_any = sum(1 for p in [pillar_A, pillar_B, pillar_C, pillar_D] if p >= 1)
    sell_score = -(pillar_A + pillar_B + pillar_C + pillar_D)
    
    if buy_strong >= 2:
        level = "PANIC_BUY"
        score = buy_score
    elif buy_strong >= 1:
        level = "SHIFT_UP"
        score = buy_score
    elif buy_medium >= 2:
        level = "SHIFT_UP"
        score = buy_score
    elif buy_medium >= 1:
        level = "CAUTION_UP"
        score = buy_score
    elif buy_weak >= 2:
        level = "CAUTION_UP"
        score = buy_score
    elif sell_pillars_strong >= 2:
        level = "SHIFT_DOWN"
        score = sell_score
    elif sell_pillars_strong >= 1 and sell_pillars_any >= 2:
        level = "CAUTION_DOWN"
        score = sell_score
    elif sell_pillars_any >= 2:
        level = "CAUTION_DOWN"
        score = sell_score
    else:
        level = "NEUTRAL"
        score = 0
    
    return {
        "level": level,
        "score": score,
        "pillar_A": pillar_A,
        "pillar_B": pillar_B,
        "pillar_C": pillar_C,
        "pillar_D": pillar_D,
        "buy_score": buy_score,
        "sell_score": sell_score,
        "triggers_buy": [{"name": t[0], "weight": t[1]} for t in triggers_buy],
        "triggers_sell": [{"name": t[0], "weight": t[1], "pillar": t[2]} for t in triggers_sell],
    }


# ──────────────────────────────────────────────────────────────
# 컨텍스트 알람 (KRE/SOXX/IWM)
# ──────────────────────────────────────────────────────────────

def compute_context_alerts(d):
    """위험 컨텍스트 알람 - 단독 알람용 (행동 권고 X, 정보 제공)"""
    alerts = []
    
    # KRE - 지방은행 스트레스
    kre_5d = d.get("KRE_5d_chg")
    kre_20d = d.get("KRE_20d_chg")
    if kre_20d is not None and kre_20d < -10:
        alerts.append({
            "id": "kre_20d",
            "level": "high",
            "title": "은행 스트레스",
            "desc": f"KRE 20일 {kre_20d:+.1f}% (지방은행 약세)",
            "backtest": "참고 정보 — 단독 효과 검증 안 됨",
        })
    elif kre_5d is not None and kre_5d < -5:
        alerts.append({
            "id": "kre_5d",
            "level": "medium",
            "title": "은행 단기 스트레스",
            "desc": f"KRE 5일 {kre_5d:+.1f}%",
            "backtest": "참고 정보 — 단독 효과 검증 안 됨",
        })
    
    # SOXX - 반도체
    soxx_20d = d.get("SOXX_20d_chg")
    if soxx_20d is not None and soxx_20d < -10:
        alerts.append({
            "id": "soxx_20d",
            "level": "high",
            "title": "반도체 약세",
            "desc": f"SOXX 20일 {soxx_20d:+.1f}% (위험자산 선행)",
            "backtest": "참고 정보 — 단독 효과 검증 안 됨",
        })
    
    # IWM/SPX - 시장 폭 약화
    iwm_spx_20d = d.get("IWM_SPX_20d_chg")
    if iwm_spx_20d is not None and iwm_spx_20d < -5:
        alerts.append({
            "id": "iwm_spx",
            "level": "high",
            "title": "시장 폭 약화",
            "desc": f"IWM/SPX 20일 {iwm_spx_20d:+.1f}% (소형주만 약세)",
            "backtest": "참고 정보 — 단독 효과 검증 안 됨",
        })
    
    # VIX9D/VIX 백워데이션 (참고 정보)
    vix9d_ratio = d.get("VIX9D_VIX_ratio")
    if vix9d_ratio is not None:
        if vix9d_ratio > 1.10:
            alerts.append({
                "id": "vix9d_bw",
                "level": "medium",
                "title": "단기 백워데이션",
                "desc": f"VIX9D/VIX = {vix9d_ratio:.2f} (단기 패닉 임박)",
                "backtest": "단독 효과 약함 (참고용)",
            })
    
    return alerts


# ──────────────────────────────────────────────────────────────
# 충돌 신호 — v14에서 운영 제외 (2026-11-03 코드 제거)
#   장기·단기 조합 신호는 Walk-Forward 검증 실패. 매도처럼 읽히는 문구("단기 매도" 등)가
#   앱·텔레그램에 남아 있던 문제를 막기 위해 계산 자체를 없앰. data_unified.conflict는
#   신호 미수신 안내(incomplete)일 때만 채우고 그 외엔 null.
# ──────────────────────────────────────────────────────────────

def compute_conflict(long_level, short_level):
    if not long_level or not short_level:
        return {"type": "incomplete", "title": "장기 또는 단기 신호 미수신", "desc": "", "level": "info"}
    return None


# ──────────────────────────────────────────────────────────────
# 장기 저장소 data.json fetch
# ──────────────────────────────────────────────────────────────

def fetch_long_term_data():
    """장기 저장소의 data.json fetch"""
    print(f"📡 장기 저장소 data.json fetch...")
    try:
        url = f"{LONG_TERM_DATA_URL}?t={int(datetime.now().timestamp())}"
        r = requests.get(url, timeout=30)
        if r.status_code != 200:
            print(f"   ❌ HTTP {r.status_code}")
            return None
        data = r.json()
        print(f"   ✓ 장기 신호: {data.get('level')} (score {data.get('score')}, {data.get('timestamp')})")
        return data
    except Exception as e:
        print(f"   ❌ {str(e)[:80]}")
        return None


# ──────────────────────────────────────────────────────────────
# 데이터 가공
# ──────────────────────────────────────────────────────────────

def _ts(x):
    try:
        t = datetime.fromisoformat(x["timestamp"])
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def pick_long_term(fetched):
    """받은 v8 data.json이 실패했거나 이미 반영된 값보다 오래됐으면(CDN 캐시 등) 이전 값을 유지 (2026-11-03)"""
    prev = None
    try:
        prev = json.loads(DATA_UNIFIED_FILE.read_text()).get("long_term")
    except Exception:
        pass
    if fetched is None:
        if prev:
            print("   ↩︎ 장기 fetch 실패 → 이전 값 유지 (health.long_term_ok=false)")
        return prev, False
    if prev and _ts(prev) and _ts(fetched) and _ts(fetched) < _ts(prev):
        print(f"   ↩︎ 받은 장기 데이터가 더 오래됨 ({fetched.get('timestamp')} < {prev.get('timestamp')}) → 이전 값 유지")
        return prev, True
    return fetched, True


def build_indicators(market_data):
    """fetched market data → v2가 필요한 형식으로 변환"""
    d = {}
    
    # SPX
    spx = market_data.get("SPX")
    if spx is not None and len(spx) > 0:
        d["SPX"] = safe_last(spx)
        d["SPX_5d_chg"] = safe_pct_change(spx, 5)
        d["SPX_20d_chg"] = safe_pct_change(spx, 20)
        # MA50/MA200
        if len(spx) >= 50:
            ma50 = spx.rolling(50).mean()
            cur = spx.iloc[-1]
            ma50_val = ma50.iloc[-1]
            if not pd.isna(ma50_val) and ma50_val > 0:
                d["SPX_pct_above_MA50"] = float((cur / ma50_val - 1) * 100)
        if len(spx) >= 200:
            ma200 = spx.rolling(200).mean()
            cur = spx.iloc[-1]
            ma200_val = ma200.iloc[-1]
            if not pd.isna(ma200_val) and ma200_val > 0:
                d["SPX_pct_above_MA200"] = float((cur / ma200_val - 1) * 100)
    
    # VIX
    vix = market_data.get("VIX")
    if vix is not None and len(vix) > 0:
        d["VIX"] = safe_last(vix)
        d["VIX_5d_chg"] = safe_pct_change(vix, 5)
    
    vix3m = market_data.get("VIX3M")
    if vix3m is not None and len(vix3m) > 0 and d.get("VIX") is not None:
        d["VIX3M"] = safe_last(vix3m)
        if d["VIX3M"] > 0:
            d["VIX_VIX3M_ratio"] = d["VIX"] / d["VIX3M"]
    
    vix9d = market_data.get("VIX9D")
    if vix9d is not None and len(vix9d) > 0 and d.get("VIX") is not None:
        d["VIX9D"] = safe_last(vix9d)
        if d["VIX"] > 0:
            d["VIX9D_VIX_ratio"] = d["VIX9D"] / d["VIX"]
    
    vvix = market_data.get("VVIX")
    if vvix is not None and len(vvix) > 0:
        d["VVIX"] = safe_last(vvix)
    
    skew = market_data.get("SKEW")
    if skew is not None and len(skew) > 0:
        d["SKEW"] = safe_last(skew)
    
    # HYG
    hyg = market_data.get("HYG")
    if hyg is not None and len(hyg) > 0:
        d["HYG"] = safe_last(hyg)
        d["HYG_5d_chg"] = safe_pct_change(hyg, 5)
    
    # XLP/XLY 비율
    xlp = market_data.get("XLP")
    xly = market_data.get("XLY")
    if xlp is not None and xly is not None and len(xlp) > 20 and len(xly) > 20:
        ratio = xlp / xly
        d["XLP_XLY_ratio"] = float(ratio.iloc[-1])
        d["XLP_XLY_20d_chg"] = safe_pct_change(ratio, 20)
    
    # DXY
    dxy = market_data.get("DXY")
    if dxy is not None and len(dxy) > 0:
        d["DXY"] = safe_last(dxy)
        d["DXY_20d_chg"] = safe_pct_change(dxy, 20)
    
    # TNX
    tnx = market_data.get("TNX")
    if tnx is not None and len(tnx) > 0:
        d["TNX"] = safe_last(tnx)
        d["TNX_5d_chg_bp"] = safe_bp_change(tnx, 5)
    
    # KRE
    kre = market_data.get("KRE")
    if kre is not None and len(kre) > 0:
        d["KRE"] = safe_last(kre)
        d["KRE_5d_chg"] = safe_pct_change(kre, 5)
        d["KRE_20d_chg"] = safe_pct_change(kre, 20)
    
    # IWM/SPX 비율
    iwm = market_data.get("IWM")
    if iwm is not None and spx is not None and len(iwm) > 20 and len(spx) > 20:
        # 동일 인덱스로 정렬
        common = iwm.index.intersection(spx.index)
        if len(common) > 20:
            iwm_aligned = iwm.loc[common]
            spx_aligned = spx.loc[common]
            ratio = iwm_aligned / spx_aligned
            d["IWM_SPX_ratio"] = float(ratio.iloc[-1])
            d["IWM_SPX_20d_chg"] = safe_pct_change(ratio, 20)
    
    # SOXX
    soxx = market_data.get("SOXX")
    if soxx is not None and len(soxx) > 20:
        d["SOXX"] = safe_last(soxx)
        d["SOXX_20d_chg"] = safe_pct_change(soxx, 20)
    
    # NDX, RUT (참고)
    ndx = market_data.get("NDX")
    if ndx is not None and len(ndx) > 0:
        d["NDX"] = safe_last(ndx)
    rut = market_data.get("RUT")
    if rut is not None and len(rut) > 0:
        d["RUT"] = safe_last(rut)
    
    return d


# ──────────────────────────────────────────────────────────────
# ★★ NDX -10% 첫 진입 (나스닥 보조 매수 신호, 2026-10-28 Walk-Forward 검증)
#   규칙: NDX 종가가 52주(252거래일) 고점 대비 -10% 이하로 들어간 날,
#         직전 20거래일 동안 -10% 이하인 날이 없었으면 "사건".
#   2011-2026: 21회, 60일 후 평균 +11.1% (기준선 +4.3%), 상승 90%,
#              12M +15% 79% (기준선 64%), WF 6/6 구간 기준선 초과.
#   실패: 2022-01-20 (60일 -6.3%, 진입 후 최대 -28%) — 약세장 초입 구분 못 함.
# ──────────────────────────────────────────────────────────────

NDX_DD_THRESHOLD = -10.0
NDX_DD_GAP = 20          # 같은 하락 안 재알림 방지 (거래일)
NDX_DD_ACTIVE_DAYS = 5   # 발동 후 PWA 배너 유지 기간 (거래일)


def compute_ndx_dd_signal():
    """NDX 52주 고점 대비 낙폭 + -10% 첫 진입 사건 탐지 (실패 시 None)"""
    try:
        hist = yf.Ticker("^NDX").history(period="2y", auto_adjust=False)
        close = drop_intraday_bar(hist["Close"].dropna())
        close.index = close.index.tz_localize(None)
    except Exception as e:
        print(f"   ❌ NDX 2y fetch 실패: {str(e)[:60]}")
        return None
    if len(close) < 260:
        print(f"   ⚠️ NDX 데이터 부족 ({len(close)}일)")
        return None

    high = close.rolling(252, min_periods=200).max()
    dd = (close / high - 1) * 100
    below = (dd <= NDX_DD_THRESHOLD).fillna(False).values

    events = []
    last_below = None
    for i, b in enumerate(below):
        if not b:
            continue
        if last_below is None or i - last_below > NDX_DD_GAP:
            events.append(i)
        last_below = i

    n = len(close)
    last_ev = events[-1] if events else None
    days_since = (n - 1 - last_ev) if last_ev is not None else None
    h52 = float(high.iloc[-1])
    h52_date = close.iloc[-252:].idxmax()

    return {
        "grade": "★★",
        "ndx": round(float(close.iloc[-1]), 2),
        "ndx_date": str(close.index[-1].date()),
        "dd_pct": round(float(dd.iloc[-1]), 2),
        "high_52w": round(h52, 2),
        "high_52w_date": str(h52_date.date()),
        "trigger_level": round(h52 * (1 + NDX_DD_THRESHOLD / 100), 0),
        "triggered_today": days_since == 0,
        "active": days_since is not None and days_since <= NDX_DD_ACTIVE_DAYS,
        "last_event_date": str(close.index[last_ev].date()) if last_ev is not None else None,
        "days_since_event": days_since,
        "backtest": {
            "period": "2011-2026", "events": 21,
            "f60_mean": 11.1, "f60_base": 4.3, "pos60": 90,
            "up15_12m": 79, "up15_12m_base": 64, "wf_periods_beat": "6/6",
            "worst": "2022-01-20: 60일 -6.3%, 진입 후 최대 -28%",
            # 장기 검증 (2026-10-29, 1986-2026 나스닥100, 같은 정의) — claude/ndx_signal_long_2026-10-29.md
            "long": "1986-2026 51회: 60일 +7.0% (기준선 +3.9%), 5년 구간 8개 중 5개 우위. 1986-1999는 우위 없음",
            "long_fail": "큰 약세장 초입에 발동 — 2000-04 12개월 -66%, 2007-11 -38%, 2008-01 -36%, 2022-01 -20% (모두 추세 방어 '정상' 모드에서 발생)",
        },
    }


def format_ndx_dd_message(sig):
    bt = sig["backtest"]
    lines = [
        "🟦 <b>★★ 나스닥 -10% 첫 진입</b>",
        f"NDX {sig['ndx']:,.0f} ({sig['ndx_date']}) · 52주 고점 {sig['high_52w']:,.0f} ({sig['high_52w_date']}) 대비 <b>{sig['dd_pct']:+.1f}%</b>",
        "",
        f"📊 과거 {bt['events']}회 ({bt['period']}): 60일 후 평균 <b>+{bt['f60_mean']}%</b> (기준선 +{bt['f60_base']}%), 상승 {bt['pos60']}%",
        f"12개월 +15% 이상 {bt['up15_12m']}% (기준선 {bt['up15_12m_base']}%) · WF {bt['wf_periods_beat']} (2011~ 구간)",
        "",
        f"장기(1986~): {bt.get('long', '-')}",
        "",
        f"⚠️ {bt.get('long_fail', bt['worst'])}",
        "→ 할 일: 팔지 않고 보유 유지. 새로 넣을 돈이 있을 때만 3~4회 분할 매수. 이후 월말에 방어 모드로 바뀌면 50%로 줄인다",
    ]
    return "\n".join(lines)


# ──────────────────────────────────────────────────────────────
# 추세 방어 모드 (v14, 2026-10-28 장기 검증)
#   규칙: 매월 마지막 거래일 종가가 최근 10개월 월말 종가 평균(10개월선) 아래 → 방어 모드(주식 50%)
#         위 → 정상(주식 100%). 각 지수는 자기 10개월선으로 판정. 월말에만 확정.
#   S&P 500 1950-2026: 연 11.50% / MDD -32.8% (보유 11.66% / -55.3%), 연 1.5회 전환
#   나스닥100 1986-2026: 연 14.64% / MDD -62.4% (보유 15.35% / -82.5%)
#   2011-2026 강세장에서는 S&P 연 -2.6%p, 나스닥 -2.3%p 손해 (보험료)
# ──────────────────────────────────────────────────────────────

def _nyse_month_end_holidays(year):
    """월 마지막 평일이 될 수 있는 NYSE 휴장일: 성금요일(3월 말 가능), 메모리얼데이(5월 마지막 월요일)"""
    from dateutil.easter import easter
    gf = easter(year) - pd.Timedelta(days=2).to_pytimedelta()
    may31 = pd.Timestamp(year=year, month=5, day=31)
    memorial = (may31 - pd.Timedelta(days=may31.weekday())).date()
    return {gf, memorial}


def last_trading_day(period):
    """그 달 마지막 NYSE 거래일. 월말 평일이 휴장이면 하루씩 앞당김 (2026-11-03: 휴장 달에 판정이 하루 늦던 문제)
    임시 휴장은 모름 → 그 경우 다음 달 첫 종가가 들어올 때 확정(기존 동작)"""
    d = (period.to_timestamp(how="start") + pd.offsets.BMonthEnd(0)).date()
    hol = _nyse_month_end_holidays(d.year)
    while d in hol:
        d = (pd.Timestamp(d) - pd.offsets.BDay(1)).date()
    return d


TREND_INDEXES = {"SPX": ("^GSPC", "S&P 500"), "NDX": ("^NDX", "나스닥100")}
TREND_MONTHS = 10
TREND_DEFENSE_EQUITY = 50   # 방어 모드 주식 비중 (%)


def _ny_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York")).replace(tzinfo=None)
    except Exception:
        return datetime.utcnow() - pd.Timedelta(hours=5)


def _us_today():
    return _ny_now().date()


MARKET_FINAL_HHMM = (16, 15)  # 뉴욕 16:15 이후에만 오늘 종가를 확정값으로 인정


def compute_trend_defense():
    """지수별 월말 10개월선 판정 (실패한 지수는 제외, 전부 실패 시 None)"""
    now_ny = _ny_now()
    today = now_ny.date()
    cur_month = pd.Period(today, freq="M")
    out = {}
    for key, (tk, name) in TREND_INDEXES.items():
        try:
            hist = yf.Ticker(tk).history(period="2y", auto_adjust=False)
            close = hist["Close"].dropna()
            close.index = close.index.tz_localize(None)
        except Exception as e:
            print(f"   ❌ {key} 2y fetch 실패: {str(e)[:60]}")
            continue
        if len(close) < 250:
            continue
        # 장중 실행(KST 22:30/23:00 = 뉴욕 개장 직후)이면 오늘 봉은 장중 가격 → 판정에서 제외 (2026-10-28 감사 지적)
        intraday = close.index[-1].date() == today and (now_ny.hour, now_ny.minute) < MARKET_FINAL_HHMM
        final = close.iloc[:-1] if intraday else close
        me = final.groupby(final.index.to_period("M")).last()
        last_obs = final.groupby(final.index.to_period("M")).apply(lambda s: s.index[-1].date())
        # 확정 월: 다음 달 데이터가 이미 있거나, 그 달 마지막 영업일 종가(장 마감 후)가 들어온 달
        def _closed(p):
            if p < final.index[-1].to_period("M"):
                return True
            return last_obs[p] >= last_trading_day(p)
        done = me[[_closed(p) for p in me.index]]
        month_closed = len(done) > 0 and done.index[-1] == cur_month
        if len(done) < TREND_MONTHS + 1:
            continue
        sma = done.rolling(TREND_MONTHS).mean()
        last_m = done.index[-1]
        mode = "DEFENSE" if done.iloc[-1] < sma.iloc[-1] else "NORMAL"
        prev_mode = "DEFENSE" if done.iloc[-2] < sma.iloc[-2] else "NORMAL"
        # 이번 달 진행 중 미리보기: 오늘 종가를 이번 달 월말로 가정
        # 미리보기도 장중 봉 제외한 종가(final)로 (2026-11-03)
        if month_closed or final.index[-1].to_period("M") <= done.index[-1]:
            live_sma = sma.iloc[-1]  # 이번 달이 이미 확정됨 → 미리보기 = 확정값
        else:
            live_sma = pd.concat([done.iloc[-(TREND_MONTHS - 1):], final.iloc[-1:]]).mean()
        live_gap = (float(final.iloc[-1]) / float(live_sma) - 1) * 100
        live_mode = "DEFENSE" if live_gap < 0 else "NORMAL"
        out[key] = {
            "name": name,
            "mode": mode,
            "equity_pct": TREND_DEFENSE_EQUITY if mode == "DEFENSE" else 100,
            "decided_month": str(last_m),
            "month_close": round(float(done.iloc[-1]), 2),
            "sma10": round(float(sma.iloc[-1]), 2),
            "gap_pct": round((float(done.iloc[-1]) / float(sma.iloc[-1]) - 1) * 100, 2),
            "changed_this_month": mode != prev_mode,
            "live_price": round(float(final.iloc[-1]), 2),
            "live_date": str(final.index[-1].date()),
            "live_sma10": round(float(live_sma), 2),
            "live_gap_pct": round(live_gap, 2),
            "live_mode": live_mode,
            "flip_risk": live_mode != mode,
        }
    if not out:
        return None
    return {
        "rule": "월말 종가 < 10개월선 → 방어 모드(주식 50%), 위 → 정상(100%). 월말에만 확정.",
        "next_decision": f"{max(pd.Period(x['decided_month'], freq='M') for x in out.values()) + 1} 월말",
        "indexes": out,
        "backtest": {
            "SPX": "1950-2026 연 11.50% / MDD -32.8% (보유 11.66% / -55.3%), 연 1.5회 전환",
            "NDX": "1986-2026 연 14.64% / MDD -62.4% (보유 15.35% / -82.5%)",
            "cost": "강세장(2011-2026)에선 연 2~3%p 손해 — 큰 하락 대비 보험료",
            "limit": "급락(1987, 2020)은 월말 판정 전에 대부분 진행 → 막지 못함",
        },
    }


# ── 시장 시계: 4국면 (v14.7, 2026-12-01) — 표시 전용, 매매 신호 아님 ───────────
# x = 40주선 괴리(4주 지수평활), y = x의 13주 변화. 각각 과거 표준편차(확장 창)로 표준화.
# 회복(x<0,y>0) → 강세(x>0,y>0) → 둔화(x>0,y<0) → 약세(x<0,y<0) → 회복. 축 부호가 바뀌려면 경계를 0.3σ 넘어야 함.
# 장기 결과(S&P 1950~2026): 연 2.8회 전환, 정방향 72%·역방향 28%·건너뛰기 0%, 국면 중간 길이 15주.
CYCLE_INDEXES = {"SPX": ("^GSPC", "S&P 500"), "NDX": ("^NDX", "나스닥100")}
CYCLE_PHASES = ["회복", "강세", "둔화", "약세"]
CYCLE_DESC = {"회복": "추세선 아래지만 반등 중", "강세": "추세선 위 + 상승 가속",
              "둔화": "추세선 위지만 힘 빠지는 중", "약세": "추세선 아래 + 하락 진행"}
CYCLE_MA, CYCLE_MOM, CYCLE_SMOOTH, CYCLE_HYST, CYCLE_TRAIL = 40, 13, 4, 0.3, 12


def cycle_from_close(close, today):
    """일별 종가 → 완료된 주(금요일 기준) 4국면 경로. today: 뉴욕 날짜"""
    w = close.resample("W-FRI").last().dropna()
    # 진행 중인 주 제외: 그 주 금요일이 아직 안 지났고 금요일 종가도 없으면 미완료
    if len(w) and w.index[-1].date() > close.index[-1].date() and today <= w.index[-1].date():
        w = w.iloc[:-1]
    x = (w / w.rolling(CYCLE_MA).mean() - 1).ewm(span=CYCLE_SMOOTH).mean()
    y = x - x.shift(CYCLE_MOM)
    xz = x / x.expanding(104).std()
    yz = y / y.expanding(104).std()
    df = pd.DataFrame({"gap": x * 100, "xz": xz, "yz": yz}).dropna()
    sx = sy = None
    q = []
    for a, b in zip(df.xz, df.yz):
        sx = (a > 0) if sx is None else (True if a > CYCLE_HYST else False if a < -CYCLE_HYST else sx)
        sy = (b > 0) if sy is None else (True if b > CYCLE_HYST else False if b < -CYCLE_HYST else sy)
        q.append({(False, True): 0, (True, True): 1, (True, False): 2, (False, False): 3}[(sx, sy)])
    df["q"] = q
    return df


def compute_market_cycle():
    today = _us_today()
    out = {}
    for key, (tk, name) in CYCLE_INDEXES.items():
        try:
            hist = yf.Ticker(tk).history(period="max", auto_adjust=False)
            close = hist["Close"].dropna()
            close.index = close.index.tz_localize(None)
        except Exception as e:
            print(f"   ❌ {key} max fetch 실패: {str(e)[:60]}")
            continue
        if len(close) < 260 * 4:
            continue
        df = cycle_from_close(close, today)
        if len(df) < CYCLE_MOM + 2:
            continue
        runs = df.q.ne(df.q.shift()).cumsum()
        cur = df.iloc[-1]
        since = df.index[runs == runs.iloc[-1]][0]
        prev_q = df.q[runs == runs.iloc[-1] - 1]
        changes = df.q[df.q.ne(df.q.shift())].iloc[1:]
        hist_ch = [{"date": str(d.date()), "phase": CYCLE_PHASES[int(v)],
                    "dir": {1: "정방향", 3: "역방향", 2: "건너뜀"}.get(int((v - df.q.shift().loc[d]) % 4), "")}
                   for d, v in changes.iloc[-4:].items()]
        phase = CYCLE_PHASES[int(cur.q)]
        out[key] = {
            "name": name,
            "phase": phase,
            "desc": CYCLE_DESC[phase],
            "week": str(df.index[-1].date()),
            "since": str(since.date()),
            "weeks_in_phase": int((runs == runs.iloc[-1]).sum()),
            "prev_phase": CYCLE_PHASES[int(prev_q.iloc[0])] if len(prev_q) else None,
            "gap_pct": round(float(cur.gap), 2),
            "xz": round(float(cur.xz), 2),
            "yz": round(float(cur.yz), 2),
            "near_boundary": bool(abs(cur.xz) < CYCLE_HYST or abs(cur.yz) < CYCLE_HYST),
            "trail": [{"d": str(d.date()), "x": round(float(r.xz), 2), "y": round(float(r.yz), 2), "q": int(r.q)}
                      for d, r in df.iloc[-CYCLE_TRAIL:].iterrows()],
            "recent_changes": hist_ch,
        }
    if not out:
        return None
    return {
        "method": "주간 종가 · x = 40주선 괴리(표준화), y = 그 13주 변화(표준화) · 경계 0.3σ 이력",
        "order": CYCLE_PHASES,
        "note": "표시 전용 — 매매 신호 아님. 시장은 원형으로만 돌지 않음(장기 전환의 28%가 역방향).",
        "backtest": "S&P 1950~2026: 연 2.8회 전환, 정방향 72%·역방향 28%, 국면 중간 길이 15주",
        "indexes": out,
    }


def format_trend_message(key, x):
    if x["mode"] == "DEFENSE":
        head = f"🛡️ <b>{html.escape(x['name'])} 방어 모드 전환</b> → 주식 {TREND_DEFENSE_EQUITY}%"
    else:
        head = f"✅ <b>{html.escape(x['name'])} 정상 모드 복귀</b> → 주식 100%"
    return "\n".join([
        head,
        f"{x['decided_month']} 월말 {x['month_close']:,.0f} · 10개월선 {x['sma10']:,.0f} ({x['gap_pct']:+.1f}%)",
        "",
        "규칙: 월말 종가가 10개월선 아래면 주식 50%, 위면 100%",
        "장기 검증: 큰 하락의 최대 낙폭을 약 20%p 줄임, 강세장에선 연 2~3%p 비용",
        "세금이 이연되는 계좌(연금·ISA)에서 실행 권장",
    ])


# ──────────────────────────────────────────────────────────────
# Telegram
# ──────────────────────────────────────────────────────────────

def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("   ⚠️  Telegram 자격증명 없음, 알림 생략")
        return False
    
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(url, json=payload, timeout=15)
        if r.status_code != 200:
            print(f"   ❌ Telegram {r.status_code}: {r.text[:200]}")
        return r.status_code == 200
    except Exception as e:
        print(f"   ❌ Telegram 실패: {e}")
        return False


LEVEL_EMOJI = {
    "PANIC_BUY": "🚀",
    "SHIFT_UP": "📈",
    "CAUTION_UP": "🟢",
    "NEUTRAL": "⚪",
    "CAUTION_DOWN": "🟡",
    "SHIFT_DOWN": "🔴",
}


def _f(v, fmt, dflt="-"):
    try:
        return format(float(v), fmt)
    except (TypeError, ValueError):
        return dflt


def format_telegram_message(short_sig, long_data, alerts, indicators):
    """Telegram 알림 메시지 생성 (충돌 신호 제거, v14)"""
    short_emoji = LEVEL_EMOJI.get(short_sig["level"], "⚪")
    
    lines = []
    lines.append(f"{short_emoji} <b>단기 {html.escape(short_sig['level'])}</b>")
    lines.append(f"점수: {short_sig['score']:+d}")
    if short_sig["level"] in ("CAUTION_DOWN", "SHIFT_DOWN"):
        lines.append("<i>낙폭 위험 경고 (참고) — 3개월 내 -10% 하락 경험 약 23~27% (평소 12%). "
                     "이후 수익은 평소와 같음 → 매도 권고 아님</i>")
    elif short_sig["level"] in ("SHIFT_UP", "CAUTION_UP"):
        lines.append("<i>참고 — 아무 날과 차이 작음 · 현 포지션 유지</i>")
    if short_sig["level"] == "PANIC_BUY":
        lines.append("2011~ 사건 12회 중 9회 12M+15% (아무 날 46%) · 1990~ 26회 중 14회 (기준선 39%)")
        lines.append("<i>2000~2010 약세장에선 11회 중 2회</i>")
        lines.append("→ 할 일: 팔지 않고 보유 유지. 새로 넣을 돈이 있을 때만 분할 매수. 방어 모드 중이면 주식 50% 유지(이 신호로 늘리지 않음)")
    lines.append("")
    
    # 장기 신호
    if long_data:
        lines.append(f"📊 장기: <b>{html.escape(str(long_data.get('level', '?')))}</b> (점수 {_f(long_data.get('score'), '+.1f')})")
    else:
        lines.append("📊 장기: 신호 없음")
    
    # 활성 트리거 (단기)
    if short_sig["triggers_buy"]:
        lines.append("")
        lines.append("📈 <b>매수 트리거:</b>")
        for t in short_sig["triggers_buy"][:5]:
            lines.append(f"  • {html.escape(t['name'])}")
    if short_sig["triggers_sell"]:
        lines.append("")
        lines.append("⚠️ <b>낙폭 위험 트리거 (매도 권고 아님):</b>")
        for t in short_sig["triggers_sell"][:5]:
            lines.append(f"  • [{html.escape(str(t['pillar']))}] {html.escape(t['name'])}")
    
    # 컨텍스트 알람
    if alerts:
        lines.append("")
        lines.append("⚠️ <b>위험 컨텍스트:</b>")
        for a in alerts:
            lines.append(f"  • {html.escape(a['title'])}: {html.escape(a['desc'])}")
    
    # 핵심 지표
    lines.append("")
    lines.append("📊 핵심 지표:")
    if indicators.get("SPX"):
        lines.append(f"  SPX: {indicators['SPX']:.0f} (5d {_f(indicators.get('SPX_5d_chg'), '+.1f')}%, 20d {_f(indicators.get('SPX_20d_chg'), '+.1f')}%)")
    if indicators.get("VIX"):
        vix_str = f"  VIX: {indicators['VIX']:.1f}"
        if indicators.get("VIX_VIX3M_ratio"):
            vix_str += f" (VIX/3M {indicators['VIX_VIX3M_ratio']:.2f})"
        lines.append(vix_str)
    if indicators.get("HYG_5d_chg") is not None:
        lines.append(f"  HYG 5d: {indicators['HYG_5d_chg']:+.1f}%")
    
    lines.append("")
    lines.append(f"📅 {kst_now_str()} KST")
    
    return "\n".join(lines)


# ──────────────────────────────────────────────────────────────
# State 관리
# ──────────────────────────────────────────────────────────────

# ──────────────────────────────────────────────────────────────
# 알림 정책 (2026-11-13): 즉시 알림은 행동 신호만 — v2 PANIC_BUY 진입·이탈, 나스닥 -10%, 추세 방어 전환, 장애.
#   참고 등급(v8 WATCH·BUY·매도 등급, v2 CAUTION_*·SHIFT_*, LATE_CYCLE) 변화는 종가일마다 한 번 요약.
#   근거: 11/2~11/10 알림 8건 중 7건이 참고 등급 변화 (claude/accuracy_review_2026-11-11.md)
# ──────────────────────────────────────────────────────────────
V2_ACTION_LEVELS = ("PANIC_BUY",)
V8_ACTION_LEVELS = ("STRONG_BUY", "CRASH_BUY")
LC_LABEL = {"NONE": "해당 없음", "NEAR": "임박", "ACTIVE": "진입", "UNKNOWN": "판정 보류"}


def v2_alert_level(level):
    return level if level in V2_ACTION_LEVELS else "BASE"


def digest_snapshot(short_sig, long_data, sig_missing):
    """요약 비교 대상. 값을 믿을 수 없으면 None (그 항목은 비교·갱신하지 않음)"""
    lc = ((long_data or {}).get("late_cycle") or {}).get("status")
    return {
        "v8": (long_data or {}).get("level"),
        "v2": None if sig_missing else short_sig["level"],
        "lc": None if lc in (None, "UNKNOWN") else lc,
    }


def format_digest(prev, cur, data_date, short_sig, long_data, ndx_dd, trend):
    E = html.escape
    names = {"v8": "장기 v8", "v2": "단기 v2", "lc": "LATE_CYCLE"}
    lines = [f"📋 <b>참고 요약</b> ({data_date} 종가 기준)", "<i>행동 신호 아님 — 현 포지션 유지</i>", ""]
    for k in ("v8", "v2", "lc"):
        a, b = prev.get(k), cur.get(k)
        if b is None or a == b or b in V8_ACTION_LEVELS + V2_ACTION_LEVELS or a in V8_ACTION_LEVELS + V2_ACTION_LEVELS:
            continue
        fa, fb = (LC_LABEL.get(a, a), LC_LABEL.get(b, b)) if k == "lc" else (a, b)
        extra = ""
        if k == "v8":
            extra = f" (점수 {_f((long_data or {}).get('score'), '+.1f')})"
        elif k == "v2":
            extra = f" (점수 {short_sig['score']:+d})"
        elif k == "lc":
            lcd = (long_data or {}).get("late_cycle") or {}
            extra = f" (HY {_f(lcd.get('hy'), '.0f')}bp · 2s10s {_f(lcd.get('yc'), '+.2f')}%)"
        lines.append(f"• {names[k]}: {E(str(fa or '-'))} → <b>{E(str(fb))}</b>{extra}")
    if cur.get("v2") in ("CAUTION_DOWN", "SHIFT_DOWN"):
        lines.append("  <i>낙폭 위험 경고 — 매도 권고 아님</i>")
    lines.append("")
    prox = (long_data or {}).get("proximity") or {}
    if prox.get("next_level") in V8_ACTION_LEVELS and prox.get("gap") is not None and prox["gap"] <= 1:
        lines.append(f"• {E(prox['next_level'])}까지 {_f(prox['gap'], '.1f')}점")
    if ndx_dd:
        lines.append(f"• 나스닥100 낙폭 {_f(ndx_dd.get('dd_pct'), '.1f')}% (발동선 -10%)")
    if trend:
        t = " · ".join(f"{E(x['name'])} {_f(x.get('live_gap_pct'), '+.1f')}%{' ⚠️전환 가능' if x.get('flip_risk') else ''}"
                       for x in trend["indexes"].values())
        lines.append(f"• 추세 방어 이번 달 진행: {t}")
    if (long_data or {}).get("fg_provisional"):
        lines.append("<i>v8은 F&amp;G 잠정값 기준 — 확정값으로 달라지면 다음 요약에 반영</i>")
    lines.append(f"📅 {kst_now_str()} KST")
    return "\n".join(lines)


def rejudge_skipped(market_data, last_close, data_date):
    """직전에 처리한 종가일(last_close)과 이번 종가일 사이에 판정 없이 지나간 종가일을 다시 판정 (2026-12-21).
    12/16 아침 실행이 12/15 종가를 건너뛴 사례 → 투매 구간의 하루짜리 PANIC_BUY를 놓치지 않기 위함.
    반환: [(종가일, v2 신호)] (최근 5일까지)"""
    spx = market_data.get("SPX")
    if spx is None or not last_close:
        return []
    days = [str(i.date()) for i in spx.index]
    skipped = [x for x in days if last_close < x < data_date][-5:]
    out = []
    for day in skipped:
        try:
            cut = {k: v[[str(i.date()) <= day for i in v.index]] for k, v in market_data.items() if v is not None}
            cut = {k: v for k, v in cut.items() if len(v)}
            out.append((day, compute_v2_signal(build_indicators(cut))))
        except Exception as e:
            print(f"   ⚠️ 건너뛴 종가 {day} 재판정 실패(무시): {type(e).__name__}: {e}")
    return out


def format_skipped_message(hits, data_date, cur_level):
    lines = ["🟢 <b>건너뛴 종가 재판정: 단기 PANIC_BUY였음</b>"]
    for day, sig in hits:
        lines.append(f"📅 {html.escape(day)} 종가 기준 <b>{html.escape(sig['level'])}</b> (점수 {sig['score']:+d}) — 그날 실행이 이 종가를 건너뛰어 알림이 없었음")
    lines.append(f"현재({html.escape(data_date)} 종가): {html.escape(cur_level)} (PANIC_BUY 아님)")
    lines.append("")
    lines.append("2011~ 사건 12회 중 9회 12M+15% (아무 날 46%) · 1990~ 26회 중 14회 (기준선 39%)")
    lines.append("→ 할 일: 팔지 않고 보유 유지. 새로 넣을 돈이 있을 때만 분할 매수. 방어 모드 중이면 주식 50% 유지")
    lines.append(f"📅 {kst_now_str()} KST")
    return "\n".join(lines)


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {"last_level": None, "last_run": None}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, default=str))


# ──────────────────────────────────────────────────────────────
# JSON 출력
# ──────────────────────────────────────────────────────────────

def export_data_short(short_sig, indicators, alerts):
    """단기 신호 JSON 출력"""
    return {
        "timestamp": utc_now_iso(),
        "level": short_sig["level"],
        "score": short_sig["score"],
        "buy_score": short_sig["buy_score"],
        "sell_score": short_sig["sell_score"],
        "pillars": {
            "A_price_momentum": short_sig["pillar_A"],
            "B_drawdown": short_sig["pillar_B"],
            "C_credit_rotation": short_sig["pillar_C"],
            "D_macro_stress": short_sig["pillar_D"],
        },
        "triggers_buy": short_sig["triggers_buy"],
        "triggers_sell": short_sig["triggers_sell"],
        "context_alerts": alerts,
        "indicators": indicators,
        "backtest": {
            # 사건 단위 (2011-2026, 12M +15% 도달, 기준선 46%) — 2026-10-28 재검증. 일 단위 수치(n=293 등)는 사용 금지
            "PANIC_BUY": {"events": 12, "hit_12m_up15": 9, "rate": 75, "base": 46,
                          "long": "1990-2026 26회 중 14회 (기준선 39%), 2000-2010은 11회 중 2회. 신호 당시 깊은 방어 모드 7회 중 2회"},
            "SHIFT_UP": {"events": 18, "rate": 59, "base": 46, "note": "참고 (우위 작음)"},
            "CAUTION_UP": {"events": 30, "rate": 46, "base": 46, "note": "정보 없음"},
            # 낙폭 경고: 일 단위 표본 수(n)는 같은 위기를 반복 집계하므로 표시하지 않음 (2026-11-03)
            "CAUTION_DOWN": {"hit_rate_3m_dn10": 22.8, "base": 12.1, "def": "2011-2026, 63일 내 SPX -10% 하락 경험 (발생일 기준 비율)"},
            "SHIFT_DOWN": {"hit_rate_3m_dn10": 26.5, "base": 12.1, "def": "2011-2026, 63일 내 SPX -10% 하락 경험 (발생일 기준 비율)"},
        },
    }


def export_data_unified(short_data, long_data, conflict):
    """통합 JSON 출력"""
    return {
        "timestamp": utc_now_iso(),
        "short_term": short_data,
        "long_term": long_data,
        "conflict": conflict,
        "version": "v14",
    }


# ──────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────

def main():
    print("=" * 70)
    print("auto_signal_short.py — v14 단기 + 추세 방어 + 통합")
    print(f"실행 시각: {datetime.now().isoformat()}")
    print("=" * 70)
    
    # 1. yfinance fetch (1년치 — MA200 계산 위해)
    market_data = fetch_yfinance(period="1y")
    ahead = trim_to_spx(market_data)
    if ahead:
        print(f"   ✂️ SPX 마지막 거래일 이후 행 제거(휴장일 값): {ahead}")
    spx = market_data.get("SPX")
    vix = market_data.get("VIX")
    if spx is None or len(spx) == 0 or vix is None or len(vix) == 0:
        print("\n❌ 필수 데이터 (SPX, VIX) 없음 — 종료")
        send_telegram(f"⚠️ <b>단기 신호 실행 실패</b>\nSPX 또는 VIX 수집 실패 (Yahoo 장애 가능). 앱은 마지막 성공 값입니다.\n📅 {kst_now_str()} KST")
        sys.exit(1)
    
    # 2. 지표 계산
    print("\n🧮 지표 계산...")
    indicators = build_indicators(market_data)
    print(f"   계산된 지표 {len(indicators)}개")
    for k in ["SPX", "VIX", "SPX_5d_chg", "SPX_20d_chg", "VIX_VIX3M_ratio",
              "HYG_5d_chg", "KRE_20d_chg", "SOXX_20d_chg", "IWM_SPX_20d_chg"]:
        v = indicators.get(k)
        if v is not None:
            print(f"   {k}: {v:.2f}")
    
    # 3. v2 신호 계산
    print("\n🚦 v2 단기 신호 계산...")
    short_sig = compute_v2_signal(indicators)
    print(f"   ⇒ 신호: {short_sig['level']} (score {short_sig['score']:+d})")
    print(f"   Pillars: A={short_sig['pillar_A']} B={short_sig['pillar_B']} C={short_sig['pillar_C']} D={short_sig['pillar_D']}")
    
    # 4. 컨텍스트 알람
    alerts = compute_context_alerts(indicators)
    if alerts:
        print(f"\n⚠️  활성 컨텍스트 알람 {len(alerts)}개:")
        for a in alerts:
            print(f"   • [{a['level']}] {a['title']}: {a['desc']}")
    
    # 5. 장기 저장소 data.json fetch
    long_fetched = fetch_long_term_data()
    long_data, long_ok = pick_long_term(long_fetched)
    
    # 5-1. 시스템 건강 (v8 묵음·결측, 장중 여부) — 2026-10-29
    lt_age = long_term_age_hours(long_data) if long_data else None
    health = {
        "long_term_ok": long_ok,
        "long_term_age_h": round(lt_age, 1) if lt_age is not None else None,
        "long_term_stale": (long_data is None) or (lt_age is not None and lt_age > stale_limit_hours()),
        "long_term_missing": (long_data or {}).get("missing", []),
        "missing_tickers": sorted(set(TICKERS.values()) - set(market_data.keys())),
        "lagging_tickers": lagging_tickers(market_data),
        "intraday_excluded": is_intraday_now(),
    }
    print(f"   v8 경과 {health['long_term_age_h']}h · 묵음 {health['long_term_stale']} · 장중 제외 {health['intraday_excluded']}")
    health.update(stale_close_check(market_data, long_data))
    print(f"   종가일: 있어야 할 {health['expected_close']} · SPX {health['spx_last_close']} · v8 {health['v8_asof']}"
          f" · 원본 마지막 봉 {health['spx_bar']}")
    if health["stale_close"]:
        print(f"   ⚠️ 종가 누락 의심: {health['stale_close']} (있어야 할 {health['expected_close']})")

    # 6. 충돌 신호 — 운영 제외 (미수신 안내만)
    long_level = long_data.get("level") if long_data else None
    conflict = compute_conflict(long_level, short_sig["level"])
    
    # 6-1. ★★ NDX -10% 첫 진입 (보조 신호)
    print("\n🟦 NDX 52주 고점 대비 낙폭...")
    ndx_dd = compute_ndx_dd_signal()
    if ndx_dd:
        print(f"   NDX {ndx_dd['ndx']:.0f} DD {ndx_dd['dd_pct']:+.1f}% · 발동선 {ndx_dd['trigger_level']:.0f} · 최근 사건 {ndx_dd['last_event_date']} ({ndx_dd['days_since_event']}일 전)")

    # 6-2. 추세 방어 모드 (v14)
    print("\n🛡️ 추세 방어 모드 (월말 10개월선)...")
    trend = compute_trend_defense()
    if trend:
        for k, x in trend["indexes"].items():
            print(f"   {k}: {x['mode']} (확정 {x['decided_month']}, {x['gap_pct']:+.1f}%) · 이번 달 진행 {x['live_gap_pct']:+.1f}% → {x['live_mode']}")

    # 6-3. 시장 시계 (4국면, 표시 전용)
    print("\n🧭 시장 시계 (주간 4국면)...")
    try:
        cycle = compute_market_cycle()
    except Exception as e:
        print(f"   ❌ 시장 시계 계산 실패(무시): {type(e).__name__}: {e}")
        cycle = None
    if cycle:
        for k, x in cycle["indexes"].items():
            print(f"   {k}: {x['phase']} ({x['since']}~, {x['weeks_in_phase']}주) x={x['xz']:+.2f} y={x['yz']:+.2f}{' 경계' if x['near_boundary'] else ''}")

    # 7. JSON 출력
    print("\n💾 JSON 저장...")
    data_short = export_data_short(short_sig, indicators, alerts)
    data_short["ndx_dd"] = ndx_dd
    data_short["trend_defense"] = trend
    data_short["market_cycle"] = cycle
    DATA_SHORT_FILE.write_text(json.dumps(data_short, indent=2, default=str))
    print(f"   ✓ {DATA_SHORT_FILE}")
    
    data_unified = export_data_unified(data_short, long_data, conflict)
    health["trend_missing"] = sorted(set(TREND_INDEXES) - set((trend or {}).get("indexes", {})))
    data_unified["health"] = health
    DATA_UNIFIED_FILE.write_text(json.dumps(data_unified, indent=2, default=str))
    print(f"   ✓ {DATA_UNIFIED_FILE}")
    
    # 8. Telegram 알림 (단기 레벨 변경 시) — 전송 성공 시에만 기록 → 실패하면 다음 실행에 재시도 (2026-11-03)
    state = load_state()
    # last_level에는 '즉시 알림 기준 등급'(PANIC_BUY 또는 BASE)을 기록. 옛 상태값(NEUTRAL 등)은 BASE로 읽음
    last_level = v2_alert_level(state.get("last_level")) if state.get("last_level") else "BASE"
    cur_alert = v2_alert_level(short_sig["level"])
    state_level_before = last_level   # 이번 실행 전 알림 기준 등급 (건너뛴 종가 알림 판단용)
    sig_missing = sorted(SIGNAL_INPUTS - set(market_data.keys()))
    
    if last_level != cur_alert:
        if sig_missing:
            # 입력 일부가 빠져 점수가 흔들린 것일 수 있음 → 레벨 알림 보류, 결측 알림으로 안내
            print(f"\n⏸ 행동 등급 변경 {last_level} → {cur_alert} 알림 보류: 신호 입력 결측 {sig_missing}")
        else:
            print(f"\n📨 Telegram 알림 발송: 행동 등급 변경 {last_level} → {cur_alert} (원 등급 {short_sig['level']})")
            ok = send_telegram(format_telegram_message(short_sig, long_data, alerts, indicators))
            print(f"   {'✓ 발송 성공' if ok else '❌ 발송 실패 — 다음 실행에 재시도'}")
            if ok:
                last_level = cur_alert
    else:
        print(f"\n🔕 즉시 알림 없음 (행동 등급 변화 없음, 현재 {short_sig['level']} — 참고 등급은 하루 요약으로)")

    # 8-0. 단기 신호 입력 결측 알림 (구성이 바뀔 때 1회)
    missing_notified = state.get("missing_notified", [])
    if sig_missing != missing_notified:
        txt = (f"⚠️ <b>단기 신호 입력 결측</b>: {html.escape(', '.join(sig_missing))}\n"
               f"해당 항목 점수 빠진 채 계산 — 레벨 변경 알림 보류 중"
               if sig_missing else "✅ <b>단기 신호 입력 결측 해소</b>")
        if send_telegram(txt + f"\n📅 {kst_now_str()} KST"):
            missing_notified = sig_missing

    # 8-1. NDX -10% 첫 진입 알림 (사건 날짜가 바뀌었고 아직 유효 기간일 때 1회)
    #      cron 누락에도 놓치지 않도록 '오늘 발동'이 아니라 '새 사건 + active' 기준
    last_ndx_event = state.get("last_ndx_event")
    if ndx_dd and ndx_dd["active"] and ndx_dd["last_event_date"] != last_ndx_event:
        print(f"\n📨 NDX -10% 첫 진입 알림: {ndx_dd['last_event_date']}")
        ok = send_telegram(format_ndx_dd_message(ndx_dd))
        print(f"   {'✓ 발송 성공' if ok else '❌ 발송 실패'}")
        if ok:
            last_ndx_event = ndx_dd["last_event_date"]
    elif ndx_dd and last_ndx_event is None:
        # 첫 배포 시 과거 사건으로 알림이 나가지 않도록 기준만 기록
        last_ndx_event = ndx_dd["last_event_date"]

    # 8-2. 추세 방어 모드 전환 알림 (확정 모드가 바뀌었을 때 1회, 전송 성공 시에만 기록)
    trend_state = dict(state.get("trend_modes") or {})
    if trend:
        for k, x in trend["indexes"].items():
            prev = trend_state.get(k)
            if prev is None:
                trend_state[k] = x["mode"]  # 첫 배포: 기준만 기록
            elif prev != x["mode"]:
                print(f"\n📨 추세 방어 알림: {k} {prev} → {x['mode']}")
                ok = send_telegram(format_trend_message(k, x))
                print(f"   {'✓ 발송 성공' if ok else '❌ 발송 실패'}")
                if ok:
                    trend_state[k] = x["mode"]

    # 8-3. v8 묵음 알림 (상태가 바뀔 때 1회)
    stale_notified = state.get("long_term_stale_notified", False)
    if health["long_term_stale"] != stale_notified:
        txt = (f"⚠️ <b>장기 v8 데이터 묵음</b>\n마지막 갱신 {health['long_term_age_h']}시간 전 (기준 {stale_limit_hours()}h). "
               f"v8 Actions 실패 여부 확인 필요."
               if health["long_term_stale"] else "✅ <b>장기 v8 데이터 갱신 재개</b>")
        if send_telegram(txt + f"\n📅 {kst_now_str()} KST"):
            stale_notified = health["long_term_stale"]

    # 8-3a. 종가 누락 알림 (2026-12-21): 같은 '있어야 할 종가일'에 대해 2회 연속 누락이면 1회
    #        (장 마감 직후 Yahoo 지연, 단기가 장기보다 먼저 돈 경우의 헛알림 방지)
    sc = dict(state.get("stale_close") or {})
    if health.get("stale_close") and health.get("expected_close"):
        if sc.get("exp") == health["expected_close"]:
            sc["n"] = int(sc.get("n", 0)) + 1
        else:
            sc = {"exp": health["expected_close"], "n": 1, "notified": False}
        sc["who"] = health["stale_close"]
        if sc["n"] >= 2 and not sc.get("notified"):
            bar = health.get("spx_bar") or {}
            txt = (f"⚠️ <b>종가 누락 의심</b>: {html.escape(', '.join(health['stale_close']))}\n"
                   f"있어야 할 종가일 {html.escape(str(health['expected_close']))} · "
                   f"단기(SPX) {html.escape(str(health.get('spx_last_close')))} · 장기(v8) {html.escape(str(health.get('v8_asof')))}\n"
                   f"Yahoo 원본 마지막 봉 {html.escape(str(bar.get('raw_last')))}"
                   f"{' (장중 봉으로 제외됨)' if bar.get('dropped_as_intraday') else ''}\n"
                   f"이 종가는 아직 판정되지 않았습니다. 다음 실행에서 건너뛴 종가를 다시 판정합니다.\n📅 {kst_now_str()} KST")
            print(f"\n📨 종가 누락 알림: {health['stale_close']} ({health['expected_close']})")
            if send_telegram(txt):
                sc["notified"] = True
    else:
        sc = {}

    # 8-3b. 건너뛴 종가 재판정 (2026-12-21): 하루짜리 PANIC_BUY를 놓쳤으면 1회 알림 (전송 성공 시에만 기록)
    last_close = state.get("last_close") or (state.get("digest") or {}).get("date")
    try:
        data_date0 = str(market_data["SPX"].index[-1].date())
        if last_close and data_date0 > last_close:
            rej = rejudge_skipped(market_data, last_close, data_date0)
            for day, sg in rej:
                print(f"\n🔁 건너뛴 종가 재판정: {day} ⇒ {sg['level']} ({sg['score']:+d})")
            hits = [(day, sg) for day, sg in rej if v2_alert_level(sg["level"]) != "BASE"]
            # 직전·현재가 PANIC_BUY면 진입·이탈 즉시 알림이 같은 내용을 전하므로 생략
            if hits and state_level_before == "BASE" and cur_alert == "BASE" and not sig_missing:
                print(f"\n📨 건너뛴 종가 알림: {[h[0] for h in hits]}")
                if send_telegram(format_skipped_message(hits, data_date0, short_sig["level"])):
                    last_close = data_date0
                else:
                    print("   ❌ 발송 실패 — 다음 실행에 재시도")
            else:
                last_close = data_date0
        elif not last_close:
            last_close = data_date0   # 첫 배포: 기준만 기록
    except Exception as e:
        print(f"⚠️ 건너뛴 종가 재판정 오류(무시하고 계속): {type(e).__name__}: {e}")

    # 8-4. 참고 요약: 종가일마다 한 번, 참고 항목이 직전 요약과 달라졌을 때만 (전송 성공 시에만 기록)
    digest = state.get("digest")
    try:
        data_date = str(market_data["SPX"].index[-1].date())
        cur = digest_snapshot(short_sig, long_data, sig_missing)
        if not digest:
            digest = {"date": data_date, **cur}   # 첫 배포: 알림 없이 기준만 기록
            print(f"\n📋 참고 요약 기준 기록: {digest}")
        elif data_date > digest.get("date", ""):
            # 행동 등급 진입·이탈은 즉시 알림이 이미 나가므로 요약 사유에서 제외 (같은 내용 중복 방지)
            act = {"v8": V8_ACTION_LEVELS, "v2": V2_ACTION_LEVELS, "lc": ()}
            changed = [k for k in ("v8", "v2", "lc") if cur[k] is not None and cur[k] != digest.get(k)
                       and cur[k] not in act[k] and digest.get(k) not in act[k]]
            merged = {k: (cur[k] if cur[k] is not None else digest.get(k)) for k in ("v8", "v2", "lc")}
            if changed:
                print(f"\n📨 참고 요약 발송 ({data_date}): 변경 {changed}")
                ok = send_telegram(format_digest(digest, cur, data_date, short_sig, long_data, ndx_dd, trend))
                print(f"   {'✓ 발송 성공' if ok else '❌ 발송 실패 — 다음 실행에 재시도'}")
                if ok:
                    digest = {"date": data_date, **merged}
            else:
                digest = {"date": data_date, **merged}
                print(f"\n📋 참고 요약 없음 ({data_date}): 참고 등급 변화 없음")
        else:
            print(f"\n📋 참고 요약: {digest.get('date')} 종가분 이미 처리")
    except Exception as e:
        print(f"⚠️ 참고 요약 오류(무시하고 계속): {type(e).__name__}: {e}")

    # 9. State 저장
    save_state({
        "digest": digest,
        "last_level": last_level,
        "last_run": utc_now_iso(),
        "missing_notified": missing_notified,
        "last_ndx_event": last_ndx_event,
        "trend_modes": trend_state,
        "long_term_stale_notified": stale_notified,
        "stale_close": sc,
        "last_close": last_close,
    })
    
    print("\n✅ 완료")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        # 실패를 조용히 넘기지 않음 (2026-11-03)
        import traceback
        traceback.print_exc()
        try:
            send_telegram(f"⚠️ <b>단기 신호 실행 실패</b>\n{html.escape(type(e).__name__ + ': ' + str(e))[:300]}\n"
                          f"앱은 마지막 성공 값입니다.\n📅 {kst_now_str()} KST")
        except Exception:
            pass
        sys.exit(1)

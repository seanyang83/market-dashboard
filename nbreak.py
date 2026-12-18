"""N형 돌파 판정 (3분봉, KRX 정규장).

사용자 정의(2026-12-18):
- 오전 고점 = 09:30~10:00 사이 3분봉 고가 중 최고값.
- 오전 고점은 당일 시가보다 높아야 하고, 09:00~09:30 고가보다도 높아야 한다
  (즉 10:00 시점에 그날의 고가여야 N자 모양 — 하락 → 반등 고점 → 재하락 → 돌파).
- 돌파 = 10:00 이후 마감된 3분봉 종가가 오전 고점보다 높을 때. 하루 한 번(첫 돌파 봉).
- 15:20 이후(종가 단일가)는 보지 않는다.

입력 rows는 1분봉 [[HHMM, 시, 고, 저, 종, 거래량], ...], HHMM은 그 분의 시작 시각.
"""

PEAK_FROM, PEAK_TO = "0930", "1000"   # 오전 고점 구간 [from, to)
LAST_BAR_START = "1517"               # 이 시각에 시작하는 3분봉(15:17~15:20)까지만 본다


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _mins(hhmm):
    return int(hhmm[:2]) * 60 + int(hhmm[2:4])


def _hhmm(m):
    return f"{m // 60:02d}{m % 60:02d}"


def build_3min(rows):
    """1분봉 -> 3분봉 [{start, open, high, low, close}] (09:00 기준으로 3분씩)."""
    bars = {}
    for r in rows:
        if not r or not r[0] or r[0] < "0900" or r[0] >= "1530":
            continue
        o, h, l, c = _f(r[1]), _f(r[2]), _f(r[3]), _f(r[4])
        if c is None or h is None or l is None:
            continue
        m = _mins(r[0])
        start = _hhmm(540 + (m - 540) // 3 * 3)
        b = bars.get(start)
        if b is None:
            bars[start] = {"start": start, "open": o if o is not None else c, "high": h, "low": l, "close": c}
        else:
            b["high"] = max(b["high"], h)
            b["low"] = min(b["low"], l)
            b["close"] = c          # rows는 시간순
    return [bars[k] for k in sorted(bars)]


def evaluate(rows, now_hhmm=None):
    """하루치 1분봉으로 N형 돌파를 판정한다.
    now_hhmm(현재 시각 HHMM)을 주면 그 시각까지 마감된 3분봉만 본다(진행 중인 봉 제외).
    -> {"ok": 조건 충족 여부, "reason", "open", "peak", "peakAt", "earlyHigh", "breakout": {start, close} | None}"""
    rows = sorted((r for r in rows if r and r[0]), key=lambda r: r[0])
    bars = build_3min(rows)
    if now_hhmm:
        bars = [b for b in bars if _mins(b["start"]) + 3 <= _mins(now_hhmm)]
    out = {"ok": False, "reason": "", "open": None, "peak": None, "peakAt": None, "earlyHigh": None, "breakout": None}
    if not bars or bars[0]["start"] != "0900":
        out["reason"] = "09:00 봉 없음"
        return out
    open_ = bars[0]["open"]
    out["open"] = open_
    early = [b for b in bars if b["start"] < PEAK_FROM]
    window = [b for b in bars if PEAK_FROM <= b["start"] < PEAK_TO]
    if not window or window[-1]["start"] != "0957":
        out["reason"] = "09:30~10:00 봉이 아직 다 마감되지 않음"
        return out
    peak_bar = max(window, key=lambda b: b["high"])
    peak = peak_bar["high"]
    early_high = max(b["high"] for b in early) if early else open_
    out.update(peak=peak, peakAt=peak_bar["start"], earlyHigh=early_high)
    if peak <= open_:
        out["reason"] = "오전 고점이 시가 이하"
        return out
    if peak < early_high:
        out["reason"] = "09:00~09:30에 더 높은 고가가 있음"
        return out
    out["ok"] = True
    for b in bars:
        if b["start"] < PEAK_TO or b["start"] > LAST_BAR_START:
            continue
        if b["close"] > peak:
            out["breakout"] = {"start": b["start"], "close": b["close"]}
            break
    out["reason"] = "돌파" if out["breakout"] else "아직 돌파 안 함"
    return out


def format_message(name, code, res, date_label):
    b = res["breakout"]
    end = _hhmm(_mins(b["start"]) + 3)
    up = (b["close"] / res["peak"] - 1) * 100
    return "\n".join([
        f"📈 N형 돌파 · {name}({code}) · {date_label} {end[:2]}:{end[2:]}",
        "",
        f"3분봉 종가 {b['close']:,.0f}이 오전 고점 {res['peak']:,.0f}(09:30~10:00, {res['peakAt'][:2]}:{res['peakAt'][2:]}봉)을 넘었습니다 (+{up:.2f}%).",
        f"시가 {res['open']:,.0f}",
    ])
